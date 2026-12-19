"""订阅分集纠错。仅在已有播种轮次检查首次单集上传最终失败的记录。"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
import stat
import time
from types import SimpleNamespace

from .catalog import episode_range, show_id, tmdb_id
from .constants import LIBRARY_EPISODE_EXTS, VIDEO_EXTS

_CONFIG = Path("/config")
_REMOTE = Path("/最近接收")
_MEDIA = LIBRARY_EPISODE_EXTS + VIDEO_EXTS
_MAX_REPAIRS = 3

# SQLite 的 CROSS JOIN 固定先查少量终态失败任务，再按主键查整理记录。
# 只使用 V3 中已有终态回执的物化失败。重试中、已人工处理或未实际提交的任务不参与。
_FAILURES = """
SELECT t.id AS tid, t.src, t.date AS failed_at, t.media_id, t.title, t.year,
       t.seasons, t.episodes, t.download_hash, t.downloader, d.id AS did, d.note,
       p.updated_at, p.planning_input, p.checkpoint_payload, s.id AS sid, s.season
FROM transferpending p
CROSS JOIN transferhistory t ON t.id=p.terminal_history_id AND t.transfer_task_id=p.task_id
JOIN downloadhistory d ON d.download_hash=t.download_hash AND d.downloader=t.downloader
JOIN subscribe s ON s.media_source=d.media_source AND s.media_id=d.media_id AND s.owner_identity=d.owner_identity
WHERE EXISTS (SELECT 1 FROM downloadtask q WHERE q.downloader=d.downloader
              AND q.history_id=d.id AND q.download_hash=d.download_hash)
  AND p.execution_state='failed' AND p.retry_count>=3 AND p.retry_due_at IS NULL
  AND p.review_decision IS NULL AND p.lease_owner IS NULL AND p.src_path=t.src
  AND t.status=0 AND t.failure_stage='transfer' AND t.src_storage='local' AND t.dest IS NULL
  AND t.media_source='themoviedb' AND t.type='电视剧' AND t.media_id=d.media_id
  AND t.media_source=d.media_source AND t.type=d.type AND t.seasons=d.seasons AND t.episodes=d.episodes
  AND t.year=d.year AND d.year=s.year AND t.title=d.title AND d.title=s.name
  AND s.type=t.type AND s.state='R' AND s.best_version=1 AND COALESCE(s.best_version_full,0)=0
  AND s.date<=d.date AND d.date<=t.date AND t.date<=p.updated_at
  AND NOT COALESCE(t.auto_paused,0) AND COALESCE(s.episode_group,'')=''
  AND COALESCE(t.episode_group,'')='' AND COALESCE(d.episode_group,'')=''
  AND EXISTS (SELECT 1 FROM transferexecutionstep step WHERE step.task_id=p.task_id
              AND step.kind='materialize_target' AND step.state='failed' AND step.attempt_count>=4)
  AND NOT EXISTS (SELECT 1 FROM downloadpending u WHERE u.media_id=t.media_id
                  AND u.media_source=t.media_source)
ORDER BY t.id DESC LIMIT 40
"""


@dataclass(frozen=True)
class Failure:
    sid: int
    did: int
    tid: int
    mid: str
    season: int
    episode: int
    downloader: str
    download_hash: str
    source: Path
    target: Path


def _candidate(row, now):
    season = row["season"]
    ep = re.fullmatch(r"E([0-9]{1,5})", row["episodes"] or "")
    if not ep or not season or season < 1 or row["seasons"] != f"S{season:02d}":
        return None
    episode = int(ep[1])
    age = now - datetime.strptime(row["updated_at"], "%Y-%m-%d %H:%M:%S").timestamp()
    if not 86400 <= age <= 30 * 86400 or not episode:
        return None
    note = json.loads(row["note"])
    details = note["subscription_download"]
    if (not note["source"].startswith("Subscribe|") or details.get("submission_type") != "initial"
            or details.get("best_version_full") is not False or details.get("initial_episodes") != [episode]
            or details.get("upgrade_episodes") != [] or details.get("subscription_id") != row["sid"]):
        return None
    stamp = json.loads(note["source"].split("|", 1)[1])
    plan = json.loads(row["planning_input"])
    opts = plan["options"]
    checkpoint = json.loads(row["checkpoint_payload"])
    remote = checkpoint["target_storage"]
    if (stamp.get("id") != row["sid"] or stamp.get("season") != season
            or stamp.get("media_source") != "themoviedb" or stamp.get("media_id") != row["media_id"]
            or plan.get("media_source") != "themoviedb" or plan.get("media_id") != row["media_id"]
            or plan.get("media_type") != "电视剧" or opts.get("manual") is not False
            or not row["downloader"] or not row["download_hash"] or opts.get("download_hash") != row["download_hash"]
            or opts["_storage_identity"]["types"].get(remote) != "115网盘Plus"
            or checkpoint.get("resolved_transfer_type") != "copy" or len(checkpoint["items"]) != 1
            or checkpoint["items"][0].get("target_path") != checkpoint["final_target_path"]):
        return None
    src, dest = Path(row["src"]), Path(checkpoint["final_target_path"])
    if (not src.is_absolute() or not dest.is_relative_to(_REMOTE) or len(dest.parts) < 5
            or ".." in src.parts + dest.parts
            or not src.name.lower().endswith(VIDEO_EXTS) or not dest.name.lower().endswith(VIDEO_EXTS)
            or list(episode_range(src.name, season)) != [episode]
            or list(episode_range(dest.name, season)) != [episode]):
        return None
    return Failure(row["sid"], row["did"], row["tid"], row["media_id"], season, episode,
                   row["downloader"], row["download_hash"], src, dest)


def _season_overlap(code, season):
    match = re.fullmatch(r"S([0-9]{1,3})", str(code or ""))
    return not match or int(match[1]) == season


def _overlap(code, episode):
    return any(_part_overlap(part.strip(), episode) for part in re.split("[、,，]", code or ""))


def _part_overlap(code, episode):
    match = re.fullmatch(r"E([0-9]{1,5})(?:-E([0-9]{1,5}))?", code or "")
    if not match:
        return True
    lo, hi = int(match[1]), int(match[2] or match[1])
    return lo < 1 or hi < lo or lo <= episode <= hi


def failures(db, now=None):
    """有同集其他下载或整理、整包范围未知，均不下结论。"""
    result = []
    for row in db.execute(_FAILURES):
        try:
            failed = _candidate(row, time.time() if now is None else now)
        except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError):
            continue
        if not failed:
            continue
        histories = db.execute("""
            SELECT seasons, episodes FROM downloadhistory WHERE media_source='themoviedb' AND media_id=?
            AND id!=? AND type='电视剧'
            UNION ALL
            SELECT seasons, episodes FROM transferhistory WHERE media_source='themoviedb' AND media_id=?
            AND id!=? AND type='电视剧'
        """, (failed.mid, failed.did, failed.mid, failed.tid))
        if not any(_season_overlap(r[0], failed.season) and _overlap(r[1], failed.episode) for r in histories):
            result.append(failed)
    return result


def plan_repair(current, failed, priority):
    """按核心规则重算，仅接受缺集恰好多 1 集且其他集保持不变的结果。"""
    if (not current or current.id != failed.sid or tmdb_id(current) != failed.mid
            or current.season != failed.season or current.state != "R" or not current.best_version
            or current.best_version_full or current.episode_group
            or not (current.start_episode or 1) <= failed.episode <= (current.total_episode or 0)
            or not isinstance(current.note, list) or not isinstance(current.episode_priority, dict)
            or current.note.count(failed.episode) != 1 or any(type(v) is not int for v in current.note)):
        return None
    key = str(failed.episode)
    ranks = dict(current.episode_priority)
    if type(ranks.get(key)) is not int or ranks[key] <= 0:
        return None
    note = [v for v in current.note if v != failed.episode]
    del ranks[key]
    updated = SimpleNamespace(**{k: v for k, v in vars(current).items() if not k.startswith("_")})
    updated.note, updated.episode_priority = note, ranks
    lack = priority.compute_lack_episode(updated)
    if not 0 <= current.lack_episode < current.total_episode or lack != current.lack_episode + 1:
        return None
    return dict(note=note, episode_priority=ranks, lack_episode=lack,
                current_priority=priority.get_best_version_current_priority(updated, ranks))


def readonly(path):
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("数据源不可用")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def _source_absent(src):
    """只在原下载挂载点正常、文件与临时下载均已消失时放行。"""
    base = Path("/downloads")
    if not src.is_relative_to(base) or src.resolve() != src or src == base:
        return False
    if not base.is_mount() or not base.is_dir() or not any(base.iterdir()):
        return False
    if src.parent.exists() and not src.parent.is_dir():
        return False
    for name in (src, Path(str(src) + ".!qB"), Path(str(src) + ".part")):
        try:
            name.lstat()
        except FileNotFoundError:
            continue
        return False
    return True


def _downloader_absent(chain, failed):
    """空列表也可能来自断线，要求同下载器另有可识别的活动或暂停任务作为正面证据。"""
    opts = dict(downloader=failed.downloader, include_all_tags=True)
    if chain.list_torrents(hashs=[failed.download_hash], **opts) != []:
        return False
    tasks = chain.list_torrents(**opts)
    if not isinstance(tasks, list) or not tasks:
        return False
    for task in tasks:
        key = str(getattr(task, "hash", "") or "").strip()
        if (getattr(task, "downloader", None) != failed.downloader or not key
                or key.casefold() == failed.download_hash.casefold()):
            return False
    return True


def _media_episodes(names, failed):
    episodes = set()
    for name in names:
        if not name.lower().endswith(_MEDIA):
            continue
        coverage = episode_range(name, failed.season)
        if not coverage or len(re.findall(r"S\d+E\d+", name, re.I)) != 1:
            return None
        episodes.update(coverage)
    return episodes


def local_directory(root, failed):
    """只允许唯一的剧集与季路径。别名、空挂载、无法识别的视频一律留待确认。"""
    show = root / failed.target.parent.parent.relative_to(_REMOTE)
    folder = root / failed.target.parent.relative_to(_REMOTE)
    if (folder.resolve(strict=True) != folder or not folder.is_dir() or show_id(show) != failed.mid
            or not re.fullmatch(rf"Season\s+0*{failed.season}", folder.name, re.I)):
        return None
    if sum(bool(re.fullmatch(rf"Season\s+0*{failed.season}", p.name, re.I)) for p in show.iterdir()) != 1:
        return None
    files = []
    for p in folder.iterdir():
        if not p.name.lower().endswith(_MEDIA):
            continue
        entry = p.lstat()
        if not stat.S_ISREG(entry.st_mode) or entry.st_size < 1:
            return None
        files.append(p.name)
    episodes = _media_episodes(files, failed)
    if not episodes or failed.episode in episodes:
        return None
    return episodes


def remote_absent(client, index, failed, local):
    """核对 115 助手的路径和父编号，再向网盘查完整目录。每个目标最多查一页。"""
    path = str(failed.target.parent)
    folder = index.execute("SELECT id FROM folders WHERE path=?", (path,)).fetchall()
    if len(folder) != 1 or int(folder[0][0]) <= 0:
        return False
    cid = int(folder[0][0])
    cached = [row[0] for row in index.execute("SELECT name FROM files WHERE parent_id=?", (cid,))]
    if _media_episodes(cached, failed) != local:
        return False
    response = client.fs_files({"cid": cid, "limit": 1000, "offset": 0, "show_dir": 1}, timeout=15)
    if not response or response.get("state") is not True:
        return False
    rows = response["data"]
    if (not isinstance(rows, list) or not 0 < len(rows) <= 1000
            or int(response["cid"]) != cid or int(response["offset"]) or int(response["count"]) != len(rows)
            or int(response["path"][-1]["cid"]) != cid
            or [a["name"] for a in response["path"][1:]] != list(failed.target.parent.parts[1:])
            or any(int(r.get("fid") or 0) <= 0 or int(r["cid"]) != cid or not r.get("n") for r in rows)
            or len({int(r["fid"]) for r in rows}) != len(rows)):
        return False
    remote = _media_episodes([r["n"] for r in rows], failed)
    return bool(remote and remote == local and failed.episode not in remote)


def _account(db, root):
    def settings(plugin):
        row = db.execute("SELECT config_data FROM plugininstance WHERE instance_id=? AND is_enabled=1",
                         (plugin,)).fetchone()
        return json.loads(row[0]) if row else {}

    disk, helper = settings("P115Disk"), settings("P115StrmHelper")
    cookie = disk.get("cookie") or ""
    owner = re.search(r"(?i)\bUID\s*=\s*(\d+)", cookie)
    other = re.search(r"(?i)\bUID\s*=\s*(\d+)", helper.get("cookies") or "")
    if (disk.get("enabled") and helper.get("enabled") and owner and other and owner[1] == other[1]
            and helper.get("transfer_monitor_paths") == f"{root}#{_REMOTE}#"):
        return cookie
    return None


def _revision(current):
    """保留核验前的原值，避免误删核验期间恰好改写的目标集分数。"""
    return (tuple(current.note), dict(current.episode_priority), current.lack_episode,
            getattr(current, "current_priority", None), current.start_episode, current.total_episode)


def _apply(failed, expected, before, priority, db, factory, oper):
    """SQLite 事务内重验订阅及下载历史，只写四项计算结果；网络和文件检查在事务外。"""
    with factory() as tx:
        connection = tx.connection()
        if (connection.dialect.name != "sqlite"
                or Path(connection.engine.url.database).resolve() != (_CONFIG / "user.db").resolve()):
            return False
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        service = oper(tx)
        current = service.get(failed.sid)
        if (plan_repair(current, failed, priority) != expected or _revision(current) != before
                or failed not in failures(db)):
            return False
        service.update(failed.sid, expected)
        tx.flush()
        tx.expire_all()
        updated = service.get(failed.sid)
        if not all(getattr(updated, k) == v for k, v in expected.items()):
            return False
        tx.commit()
        return True


def recover(plugin):
    """启用后随原库内播种执行，不启动下载、不触发搜索、不改变做种任务。"""
    from app.application.subscription import priority
    from app.chain.download import DownloadChain
    from app.db.oper.subscribe import SubscribeOper
    from app.db.session import SessionFactory
    from app.sdk.logging import logger

    root = Path(plugin._library_root)
    repaired = []
    with closing(readonly(_CONFIG / "user.db")) as db:
        queue = failures(db)
        if not queue:
            return repaired
        cookie = _account(db, root)
        if not cookie or root.resolve(strict=True) != root or not root.is_mount():
            return repaired
        from p115client import P115Client

        client = P115Client(cookie)
        catalog = plugin._show_index(root, refresh=True)
        with closing(readonly(_CONFIG / "plugins/P115StrmHelper/plugin.db")) as index:
            for number, failed in enumerate(queue[:_MAX_REPAIRS]):
                try:
                    current = SubscribeOper().get(failed.sid)
                    expected = plan_repair(current, failed, priority)
                    if not expected or not _source_absent(failed.source):
                        continue
                    before = _revision(current)
                    target = root / failed.target.parent.parent.relative_to(_REMOTE)
                    if catalog.aliases.get(failed.mid) != (target,):
                        continue
                    local = local_directory(root, failed)
                    if not local or failed.episode in local:
                        continue
                    if number:
                        time.sleep(1.5)
                    if not remote_absent(client, index, failed, local):
                        continue
                    if (not _downloader_absent(DownloadChain(), failed) or not _source_absent(failed.source)
                            or local_directory(root, failed) != local):
                        continue
                    if _apply(failed, expected, before, priority, db, SessionFactory, SubscribeOper):
                        label = f"订阅 {failed.sid} S{failed.season:02d}E{failed.episode:02d}"
                        repaired.append(label)
                        logger.info(f"码率优选：{label} 首次上传已终止，双端核实缺失，已恢复缺集")
                except Exception as err:
                    logger.warning(f"码率优选：失败任务 {failed.tid} 暂不处理（{type(err).__name__}）")
                    break
    return repaired
