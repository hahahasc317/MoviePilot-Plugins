"""按订阅、任务和真实选集核对重复候选。任何查询或绑定不明确时沿用原规则。"""

from collections import defaultdict, deque
from contextlib import closing
import json
import math
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from . import samepack
from .catalog import episode_range, tmdb_id
from .constants import VIDEO_EXTS, TRANSFER_MIN_VIDEO_BYTES
from .recovery import readonly, _season_overlap, _overlap


class ProbeBudget:
    """只在本地任务表已有匹配时才访问下载器。限频同时避免多轮并发排队。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._queries = deque()

    def fetch(self, downloader, digest):
        if not self._lock.acquire(blocking=False):
            return None
        try:
            now = time.monotonic()
            while self._queries and now - self._queries[0] >= 60:
                self._queries.popleft()
            if len(self._queries) >= 12:
                return None
            self._queries.append(now)
            from app.chain.download import DownloadChain

            chain = DownloadChain()
            # 沿用宿主的标签范围，不用手动添加的同哈希任务阻断订阅。
            tasks = chain.list_torrents(status=None, hashs=[digest], downloader=downloader, include_all_tags=False)
            if (not tasks or len(tasks) != 1 or tasks[0].downloader != downloader
                    or tasks[0].hash.lower() != digest):
                return None
            files = chain.torrent_files(tid=digest, downloader=downloader)
            if not files or len(files) > 2000:
                return None
            return tasks[0], files
        finally:
            self._lock.release()


def _candidate_hash(torrent):
    """只认明确的 v1 信息哈希，忽略名称、站点编号等弱信号。冲突时不回退猜测。"""
    raw = getattr(torrent, "info_hash", None)
    hashes = {str(raw).lower()} if raw else set()
    uri = urlsplit(getattr(torrent, "enclosure", None) or "")
    if uri.scheme == "magnet":
        tokens = parse_qs(uri.query, max_num_fields=64, keep_blank_values=True).get("xt", [])
        if not tokens or any(not re.fullmatch(r"urn:btih:[a-f0-9]{40}", t, re.I) for t in tokens):
            raise ValueError("磁力链接标识不明确")
        hashes.update(t[-40:].lower() for t in tokens)
    if len(hashes) > 1 or any(not re.fullmatch("[0-9a-f]{40}", v) for v in hashes):
        raise ValueError("候选哈希冲突")
    return next(iter(hashes), None)


def _episodes(code):
    """未知、混合或异常范围均不能作为已选集证据。"""
    result = set()
    if not code or len(code) > 2048:
        return set()
    for part in re.split(r"[、,，]", code):
        match = re.fullmatch(r"E([0-9]{1,5})(?:-E([0-9]{1,5}))?", part.strip())
        if not match:
            return set()
        lo, hi = int(match[1]), int(match[2] or match[1])
        if lo < 1 or not lo <= hi < lo + 1000:
            return set()
        result.update(range(lo, hi + 1))
        if len(result) > 1000:
            return set()
    return result


def _history(db, sub, context, mid, season, resolved=None):
    """只采信 downloadtask 当前关联的那一条订阅记录。历史重复登记本身不证明下载成功。"""
    torrent = context.torrent_info
    digest = _candidate_hash(torrent)
    if resolved:
        if digest and digest != resolved:
            return None
        digest = resolved
    rss = None
    if not digest:
        candidate = samepack._candidate(sub, context)
        if candidate:
            rss = samepack._history(db, sub, candidate)
            if rss:
                digest = rss[0].lower()
    site = getattr(torrent, "site_name", None)
    title = getattr(torrent, "title", None)
    if not digest and not (site and title):
        return None
    rows = db.execute("""
        SELECT d.download_hash, d.downloader, d.note, d.episodes
        FROM downloadtask q
        JOIN downloadhistory d ON d.id=q.history_id AND q.download_hash=d.download_hash
            AND q.downloader=d.downloader AND q.owner_identity=d.owner_identity
        JOIN subscribe s ON s.id=? AND s.media_source=d.media_source AND s.media_id=d.media_id
            AND s.owner_identity=d.owner_identity AND s.season=? AND length(s.owner_identity)>0
        WHERE d.media_id=? AND d.media_source='themoviedb' AND d.type='电视剧'
            AND d.seasons=? AND COALESCE(d.episode_group,'')=''
            AND s.state='R' AND s.best_version=1 AND COALESCE(s.best_version_full,0)=0
            AND COALESCE(s.episode_group,'')='' AND d.date>=s.date
            AND ((? IS NOT NULL AND lower(d.download_hash)=?) OR
                 (? IS NULL AND d.torrent_site=? AND d.torrent_name=?))
        LIMIT 2
    """, (sub.id, season, mid, f"S{season:02d}", digest, digest, digest, site, title)).fetchall()
    if len(rows) != 1:
        return None
    key, downloader, raw, episodes = rows[0]
    if not downloader or not re.fullmatch(r"[A-Fa-f0-9]{40}", key or ""):
        return None
    note = json.loads(raw)
    recorded = note["subscription_download"]
    if (recorded.get("subscription_id") != sub.id or recorded.get("best_version_full")
            or not note.get("source", "").startswith("Subscribe|")
            or (rss and rss[1] != downloader)):
        return None
    if resolved and json.loads(note["source"].split("|", 1)[1]).get("id") != sub.id:
        return None
    requested = getattr(sub, "downloader", None)
    if requested and requested != downloader:
        return None
    # 未指定下载器时仅接受实际只启用了这一台 qB 的环境。
    enabled = db.execute("""
        SELECT json_extract(j.value,'$.name'), json_extract(j.value,'$.type')
        FROM systemconfig c, json_each(c.value) j
        WHERE c.key='Downloaders' AND json_extract(j.value,'$.enabled')=1
    """).fetchall()
    if [(n, t) for n, t in enabled if not requested or n == requested] != [(downloader, "qbittorrent")]:
        return None
    source = "站点详情" if rss else ("哈希" if digest else "仅同站同标题")
    return key.lower(), downloader, _episodes(episodes), source


def _moving(speed):
    """任务是否有实时下载速度。区分零速与没有可信速度信息。"""
    # MoviePilot V3 的 DownloaderTorrent.dlspeed 是紧凑的容量文本，
    # 旧接口可能直接给出数字。只需判断是否大于零，无需猜测单位或换算。
    if type(speed) is str:
        if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,2})?[BKMGT]", speed):
            return None
        speed = float(speed[:-1])
    if type(speed) not in (int, float) or speed < 0 or (type(speed) is float and not math.isfinite(speed)):
        return None
    return speed > 0


def _selected(files, episodes, season):
    """同一集出现多个版本、未选、仅附带花絮或覆盖范围不明确时均保留。"""
    matches = defaultdict(list)
    for item in files:
        name = Path(item.name).name
        if not name.lower().endswith(VIDEO_EXTS):
            continue
        span = episode_range(name, season)
        if not span:
            continue
        for ep in episodes.intersection(span):
            matches[ep].append(item if len(span) == 1 else None)
    result = {}
    for ep, choices in matches.items():
        if len(choices) != 1 or choices[0] is None:
            continue
        item = choices[0]
        if (type(item.priority) is int and item.priority in (1, 4, 6, 7) and type(item.size) is int
                and item.size >= TRANSFER_MIN_VIDEO_BYTES
                and len(re.findall(r"(?i)E\d{1,5}(?!\d)", Path(item.name).name)) == 1
                and not re.search(r"(?i)(?<![a-z0-9])(?:extras?|bonus|trailer|sample)(?![a-z0-9])"
                                  r"|[预預]告|花絮|加更|加[码碼]版", item.name)):
            result[ep] = item
    return result


def _imported(files, root, mid, season, digest, downloader, *, strict=False):
    """只对入库来源文件、最新整理回执、115 索引和当前 STRM 同时匹配的单集作结论。"""
    if not files or not root.is_absolute():
        return set()
    with closing(readonly(samepack._CONFIG / "user.db")) as db:
        db.execute("PRAGMA busy_timeout=80")
        rows = db.execute("""
            SELECT seasons, episodes, download_hash, downloader, episode_group, src, dest,
                   dest_storage, src_fileitem, dest_fileitem, status
            FROM transferhistory
            WHERE media_source='themoviedb' AND media_id=? AND type='电视剧' AND (status=1 OR ?)
            ORDER BY id DESC LIMIT 256
        """, (mid, strict)).fetchall()
    found = set()
    with closing(readonly(samepack._CONFIG / "plugins/P115StrmHelper/plugin.db")) as index:
        index.execute("PRAGMA busy_timeout=80")
        for ep, item in files.items():
            row = next((r for r in rows if _season_overlap(r["seasons"], season)
                        and _overlap(r["episodes"], ep)), None)
            if (not row or row["status"] != 1 or row["episode_group"] or row["seasons"] != f"S{season:02d}"
                    or row["episodes"] != f"E{ep:02d}" or row["downloader"] != downloader
                    or (row["download_hash"] or "").lower() != digest
                    or Path(row["src"]).name != Path(item.name).name):
                continue
            try:
                if (json.loads(row["src_fileitem"])["size"] == item.size
                        and samepack._present(index, root, row, mid, season, ep)):
                    found.add(ep)
            except (OSError, KeyError, TypeError, ValueError, AttributeError, RuntimeError):
                continue
    return found


def check(probe, sub, context, episodes, root, *, resolved=None, imported_only=False):
    """返回可跳过的分集集合以及可公开展示的判断依据。"""
    if not episodes:
        return set(), ""
    try:
        mid, season = tmdb_id(sub), sub.season
        if (type(sub.id) is not int or sub.id < 1 or not mid or tmdb_id(context.media_info) != mid
                or type(season) is not int or season < 1 or context.meta_info.begin_season != season
                or getattr(context.meta_info, "end_season", None) not in (None, season)
                or getattr(sub, "episode_group", None) or getattr(sub, "best_version_full", False)
                or not getattr(sub, "best_version", False)):
            return set(), "媒体或季号证据不足"
        with closing(readonly(samepack._CONFIG / "user.db")) as db:
            db.execute("PRAGMA busy_timeout=80")
            history = _history(db, sub, context, mid, season, resolved)
        if not history:
            return set(), "无唯一匹配任务"
        digest, downloader, recorded, source = history
        targets = recorded.intersection(episodes)
        if not targets:
            return set(), "任务未登记本次选集"
        live = probe.fetch(downloader, digest)
        if not live:
            return set(), "下载器未核实或已达查询上限"
        task, files = live
        if source == "站点详情":
            # 详情页可能被换种。除既有入库核验外，仅在候选总字节数与整包逐文件合计完全相同时，
            # 才考虑把同任务仍在下载的分集标记为重复。
            if (any(type(f.size) is not int or f.size < 0 for f in files)
                    or sum(f.size for f in files) != context.torrent_info.size):
                return set(), "同详情页，但整包大小未经核实"
        selected = _selected(files, targets, season)
        if not selected:
            return set(), "选集未匹配"
        active = set()
        complete = {}
        stopped = 0
        state = getattr(task.state, "value", task.state)
        moving = _moving(getattr(task, "dlspeed", None)) if state == "downloading" else None
        for ep, item in selected.items():
            if type(item.progress) not in (float, int):
                continue
            if item.progress == 1 and state in ("completed", "downloading"):
                complete[ep] = item
            elif 0 < item.progress < 1 and state == "downloading":
                if moving:
                    active.add(ep)
                elif moving is False:
                    stopped += 1
        imported = _imported(complete, Path(root), mid, season, digest, downloader, strict=imported_only)
        message = (f"{source}，下载中 {len(active)} 集，已入库 {len(imported)} 集，"
                   f"完成但当前入库版本未核实 {len(complete) - len(imported)} 集，"
                   f"任务当前零速且未完成 {stopped} 集，"
                   f"暂停或状态未核实 {len(selected) - len(complete) - len(active) - stopped} 集")
        if imported_only:
            # 提交事件只能整次取消。既有任务还在下载或状态不明确时，不影响原有选集。
            if not resolved or digest != resolved or state != "completed":
                return set(), message
            return imported, message
        return (set() if source == "仅同站同标题" else active | imported), message
    except Exception:
        # 插件接口、下载器和 SQLite 任一不可用时，绝不能连带影响原有洗版与补集判定。
        return set(), "核验条件不足"


def submitted(probe, data, root, *, skip_imported=False):
    """默认只记录。明确启用时，仅跳过同任务全组选集已完成且仍在库的本次提交。"""
    if (not probe or getattr(data, "cancel", False) or getattr(data, "user_specified", True)
            or not isinstance(data.origin, str) or not data.origin.startswith("Subscribe|")
            or len(data.origin) > 16384):
        return None
    origin = data.origin
    sid = json.loads(origin.split("|", 1)[1]).get("id")
    if type(sid) is not int or sid < 1:
        return None
    hashes = data.hashes
    if (not isinstance(hashes, (tuple, list)) or len(hashes) != 1
            or not re.fullmatch("[0-9a-fA-F]{40}", hashes[0])):
        return None
    original_hash = hashes[0]
    digest = original_hash.lower()
    ctx = data.context
    season = getattr(ctx.meta_info, "begin_season", None)
    mid = tmdb_id(ctx.media_info)
    requested = data.episodes
    if (not mid or type(season) is not int or season <= 0
            or getattr(ctx.meta_info, "end_season", None) not in (None, season)
            or getattr(ctx, "episode_group", None) or getattr(ctx.media_info, "episode_group", None)
            or not isinstance(requested, (set, frozenset)) or not 1 <= len(requested) <= 1000
            or any(type(n) is not int or not 1 <= n <= 99999 for n in requested)):
        return None
    if _candidate_hash(ctx.torrent_info) not in (None, digest):
        return None
    # 只核对有同任务历史的分集订阅。_history 再查当前归属、下载器及订阅状态。
    with closing(readonly(samepack._CONFIG / "user.db")) as db:
        db.execute("PRAGMA busy_timeout=80")
        if not db.execute("SELECT 1 FROM downloadtask WHERE download_hash IN (?,?) LIMIT 1",
                          (digest, digest.upper())).fetchone():
            return None
    sub = SimpleNamespace(id=sid, season=season, media_id=mid, media_source="themoviedb",
                          best_version=True, downloader=getattr(data, "downloader", None))
    enforce = (skip_imported is True and getattr(data, "user_specified", None) is False
               and getattr(data, "cancel", None) is False)
    requested = frozenset(requested)
    verified, reason = check(probe, sub, ctx, requested, root, resolved=digest, imported_only=enforce)
    if verified == requested:
        outcome = "全部目标集已有证据"
        if (enforce and data.cancel is False and data.user_specified is False
                and data.episodes == requested and data.context is ctx and data.origin == origin
                and list(data.hashes) == [original_hash] and getattr(data, "downloader", None) == sub.downloader):
            data.source = "码率优选"
            data.reason = f"同一订阅任务所选 {len(requested)} 集全部已入库，跳过重复提交"
            data.cancel = True
            return sub, f"提交复核 {outcome}。{reason}。已跳过重复提交"
    elif verified:
        outcome = f"部分重合 {len(verified)}/{len(requested)} 集"
    else:
        outcome = "不能确认重复"
    return sub, f"提交复核 {outcome}。{reason}。只记录，未取消提交"
