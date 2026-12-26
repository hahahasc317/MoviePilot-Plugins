"""下载完成对账。只读核验，状态留在插件数据中，不触碰文件、任务和播放记录。"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

from . import linkreview

HASH = re.compile(r"[a-f0-9]{40}", re.I)
EXTRA = re.compile(r"(?:^|[ ./_-])(?:extras?|samples?|trailers?|previews?|花絮|预告片?)(?:$|[ ./_-])", re.I)
HOUR = 3600
WINDOW = 7 * 86400
MAX_TASKS = 24
MAX_FILES = 250
MAX_COMPLETED = 500


class ChangedReceipt(ValueError):
    """原版本的索引已变化，需要独立核实当前版本。"""


class ReviewLimit(ValueError):
    """本轮只读查询已达上限，留到下轮，不记作任务失败。"""


class Findings(Counter):
    """区分原任务入库、另有在库版本和仍有问题的文件。"""

    def __init__(self):
        super().__init__()
        self.covered = Counter()
        self.covered_name = ""
        self.affected = []

    def add(self, name, issue):
        self[issue] += 1
        self.affected.append(name)


def metadata_only(detail):
    parts = (detail or "").split("、")
    return all(s.startswith("资料") for s in parts)


def registered(raw):
    """手动补集仅接受明确登记的任务，禁止通配、部分前缀和模糊匹配。"""
    tokens = str(raw or "").lower().replace("，", ",").replace(",", " ").split()
    if len(tokens) > 20 or any(not HASH.fullmatch(k) for k in tokens):
        raise ValueError("请填写不超过 20 个完整的任务哈希")
    return set(tokens)


def selected(files):
    """只处理 qB 明确选择且已经完成的正片。选中文件进度不明时等待。"""
    videos = []
    if not isinstance(files, list) or len(files) > 5000:
        raise ValueError("文件清单无效")
    for item in files:
        name = item["name"]
        if not linkreview._VIDEO.search(name) or EXTRA.search(name) or item["priority"] == 0:
            continue
        path = Path(name)
        if (path.is_absolute() or ".." in path.parts or "\\" in name or "\0" in name
                or not 0 < item["priority"] or item["size"] <= 0 or item["progress"] != 1):
            return []
        videos.append((name, int(item["size"])))
    if len(videos) > MAX_FILES or len(set(videos)) != len(videos):
        raise ValueError("文件数量异常")
    return videos


def _subscription(db, downloader, digest):
    rows = db.execute("""
        SELECT d.note FROM downloadtask q
        JOIN downloadhistory d ON d.id=q.history_id AND d.download_hash=q.download_hash
             AND d.downloader=q.downloader
        WHERE q.downloader=? AND q.download_hash=? COLLATE NOCASE LIMIT 2
    """, (downloader, digest)).fetchall()
    if len(rows) != 1:
        return False
    try:
        note = json.loads(rows[0][0])
        sid = note["subscription_download"]["subscription_id"]
        return (type(sid) is int and sid > 0 and note["source"].startswith("Subscribe|")
                and json.loads(note["source"].split("|", 1)[1]).get("id") == sid)
    except (AttributeError, KeyError, ValueError, TypeError):
        return False


def _matches(src, name):
    return src == name or (src or "").endswith("/" + name)


def reconcile(db, torrent, downloader, files, verify, manual=False):
    """先核对源文件，再交由 verify 查目标。待处理任务或目录覆盖该文件时不报漏。"""
    digest = torrent["hash"]
    active = [r[0] for r in db.execute("""
        SELECT src_path FROM transferpending WHERE COALESCE(execution_state,'')!='failed'
        OR retry_due_at IS NOT NULL OR lease_owner IS NOT NULL
    """)]
    args = [digest.lower(), digest.upper(), downloader]
    query = """
        SELECT id,src,dest,src_fileitem,dest_fileitem,status,media_id,seasons,episodes,
               media_source,type,download_hash,downloader
        FROM transferhistory WHERE
            (download_hash IN (?,?) AND downloader=?)
    """
    if manual:
        # 手工整理可能没有种子标识，仅对明确登记的任务按时间和源文件回查。
        query += """
            OR (COALESCE(download_hash,'')='' AND src_storage='local'
                AND date>=datetime(?, 'unixepoch','localtime'))
        """
        args.append(torrent["added_on"])
    records = db.execute(query + " ORDER BY date DESC,id DESC LIMIT 1001", args).fetchall()
    if len(records) > 1000:
        raise ValueError("整理回执超限")
    issues = Findings()
    alternative = None if manual else getattr(type(verify), "alternative", None)
    for name, size in files:
        # 文件夹整理会以目录作为 src_path。
        prefixes = [str(p) for p in Path(name).parents if str(p) != "."]
        if any(_matches(src, name) or any(_matches(src, p) for p in prefixes) for src in active):
            return None
        matches = [r for r in records if _matches(r["src"], name)]
        row = matches[0] if matches else None
        changed = False
        if not row:
            issue = "缺少整理回执"
        elif len({v["src"] for v in matches}) > 1:
            issues.add(name, "来源待核")
            continue
        elif not row["status"]:
            issue = "整理失败"
        elif (json.loads(row["src_fileitem"] or "{}") or {}).get("size") != size:
            issues.add(name, "来源待核")
            continue
        else:
            try:
                issue = verify(row, size)
            except ChangedReceipt:
                changed, issue = True, "原版索引变化"
        if issue in ("缺少整理回执", "整理失败", "缺少 STRM", "原版索引变化", "115 索引待核") and alternative:
            result = alternative(verify, torrent, downloader, name, row)
            if result is not None:
                issues.covered[issue] += 1
                if not issues.covered_name:
                    issues.covered_name = name
                issue, changed = result, False
        if changed:
            raise ChangedReceipt("原版已变更，当前版本待核")
        if issue:
            issues.add(name, issue)
    return issues


def advance(old, now, completed, issues):
    """首查与复查至少间隔一轮，且最早在完成满一小时后提醒一次。"""
    state = {"seen": now, "first": old.get("first", now), "alert": bool(old.get("alert"))}
    if issues is None:
        # 排队或重试期间不升级告警，也不误报已恢复。
        state["first"] = now
        if state["alert"]:
            state["detail"] = old["detail"]
        return state, False
    if not issues:
        return dict(seen=now, done=True), False
    state["detail"] = "、".join(f"{k} {n}" for k, n in sorted(issues.items()))
    if old.get("detail") != state["detail"]:
        # 从“待整理”转为“资料未齐”说明流程正在推进，再等一轮确认。
        state["first"] = now
        if metadata_only(old.get("detail")) and not metadata_only(state["detail"]):
            state["alert"] = False
    notify = not state["alert"] and now - completed >= HOUR and now - state["first"] >= HOUR // 4
    state["alert"] |= notify
    return state, notify


def _key(task):
    raw = f"{task['hash'].lower()}:{task['added_on']}:{task['completion_on']}:{task['size']}"
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def collect(db, qb, verify, previous, manual, now, started=0):
    """每轮最多核对 24 个任务。轮换处理，保留已处理签名以减少重复查询。"""
    state = {k: dict(v) for k, v in previous.items() if now - v.get("completed", v["seen"]) < WINDOW}
    report = dict(checked=0, files=0, cleared=0, incomplete=0, metadata=0, pending=0,
                  historical=0, historical_issues=0, retired=0, reclassified=0)
    notices = []
    tasks = []
    snapshot = qb.completed()
    present = set()
    for task in snapshot:
        digest = str(task.get("hash") or "").lower()
        complete = task.get("completion_on") or 0
        if (not HASH.fullmatch(digest) or not 0 < task.get("added_on", 0) <= complete
                or task.get("progress") != 1 or not HOUR // 2 <= now - complete <= WINDOW):
            continue
        key = _key(task)
        present.add(key)
        old = state.get(key, {})
        old.pop("absent_since", None)
        legacy_alert = bool(old.get("alert") and "completed" not in old)
        if old and not legacy_alert:
            old["completed"] = complete
        if digest in manual and (old.get("historical") or old.get("before_activation")):
            state.pop(key)
            old = {}
        if old.get("done") or (old and now - old["seen"] < 14 * 60):
            continue
        if digest in manual or _subscription(db, qb.name, digest):
            if (not legacy_alert and old.get("retry_after", 0) > now
                    and (digest in manual) == bool(old.get("explicit"))):
                continue
            tasks.append((key, task, digest in manual))
        else:
            # 取消手动登记、下载器归属改变后，撤下旧提示，不计为补齐。
            state.pop(key, None)
    # 空响应和截断清单都不能证明任务已撤出。完整清单连续两轮缺席才退出提醒，
    # 不计为成功入库，也不更改下载器和整理历史。
    if present and len(snapshot) < MAX_COMPLETED:
        for key in set(state) - present:
            old = state[key]
            if not old.get("done") and now - old.setdefault("absent_since", now) >= 14 * 60:
                report["retired"] += int(bool(old.get("alert")))
                state.pop(key)
    tasks.sort(key=lambda t: (not t[2] and t[1]["completion_on"] < started,
                              state.get(t[0], {}).get("seen", 0)))
    report["pending"] = max(0, len(tasks) - MAX_TASKS)
    for pos, (key, task, explicit) in enumerate(tasks[:MAX_TASKS]):
        old = state.get(key, {})
        try:
            files = selected(qb.files(task["hash"]))
            if not files:
                # 排到队首的非视频任务不能反复占用本轮额度。
                state[key] = dict(old, seen=now, retry_after=now + 6 * HOUR, explicit=explicit,
                                  completed=task["completion_on"], incomplete=True,
                                  before_activation=not explicit and task["completion_on"] < started)
                continue
            issues = reconcile(db, task, qb.name, files, verify, explicit)
            new, notify = advance(old, now, task["completion_on"], issues)
            report["checked"] += 1
            report["files"] += len(files)
            report["metadata"] += sum(v for k, v in (issues or {}).items() if k.startswith("资料"))
            if not explicit and task["completion_on"] < started:
                # 旧任务只统计一次，避免升级或首次启用后推送历史积压。
                state[key] = dict(seen=now, done=True, historical=True, completed=task["completion_on"],
                                  issues=sum((issues or {}).values()))
                continue
            new["completed"] = task["completion_on"]
            new["explicit"] = explicit
            if issues is not None and issues.covered:
                new["covered"] = dict(issues.covered)
                new["coverage_label"] = linkreview._display(Path(issues.covered_name))
            if old.get("alert") and new.get("done"):
                report["reclassified" if new.get("covered") else "cleared"] += 1
            if not new.get("done"):
                names = issues.affected if issues else []
                new["label"] = linkreview._display(Path(names[0] if names else files[0][0]))
                if len(names) > 1:
                    new["label"] += f" 等 {len(names)} 个文件"
                if new.get("alert") and issues and metadata_only(new.get("detail")):
                    new["retry_after"] = now + 2 * HOUR
            if notify:
                kind = "资料" if metadata_only(new["detail"]) else "入库"
                notices.append(f"【{kind}】{new['label']} · {new['detail']}")
            state[key] = new
        except ReviewLimit:
            # 已核过的任务会因 seen 排在后面。未轮到的任务保留原状态与原优先级。
            if not pos:
                # 单个跨剧合集就耗尽预算时，也要让下一项有机会排到队首。
                state[key] = dict(old, seen=now, completed=task["completion_on"])
            report["pending"] = len(tasks) - pos
            report["budget_deferred"] = min(len(tasks), MAX_TASKS) - pos
            break
        except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, RuntimeError):
            # 接口不支持、文件被更换或证据缺失，不宣称成功、失效或已恢复。
            report["incomplete"] += 1
            failures = min(old.get("failures", 0) + 1, 6)
            historical = not explicit and task["completion_on"] < started
            delay = 6 * HOUR if historical else min(3 * HOUR, 900 * 2**(failures-1))
            state[key] = dict(old, seen=now, incomplete=True, failures=failures,
                              retry_after=now + delay, explicit=explicit, before_activation=historical,
                              completed=task["completion_on"])
    alerts = [v for v in state.values() if v.get("alert")]
    report["historical"] = sum(bool(v.get("historical")) for v in state.values())
    report["historical_issues"] = sum(v.get("issues", 0) for v in state.values())
    report["alerts"] = len(alerts)
    report["waiting"] = sum("first" in v and not v.get("alert") for v in state.values())
    alerts.sort(key=lambda v: (bool(v.get("incomplete")), metadata_only(v["detail"]), v["seen"]))
    report["metadata_alerts"] = sum(not v.get("incomplete") and metadata_only(v["detail"]) for v in alerts)
    report["unconfirmed"] = sum(bool(v.get("incomplete")) for v in alerts)
    report["video_alerts"] = len(alerts) - report["unconfirmed"] - report["metadata_alerts"]
    covered = [v for v in state.values() if v.get("covered") and not v.get("incomplete")]
    report["other_versions"] = sum(sum(v["covered"].values()) for v in covered)
    report["version_details"] = [
        v["coverage_label"] + " · " + "、".join(f"{k} {n}" for k, n in v["covered"].items())
        for v in sorted(covered, key=lambda row: -row["seen"])[:10]]
    report["details"] = [
        ("上次记录，待重核 · " if v.get("incomplete") else "") + f"{v['label']} · {v['detail']}"
        for v in alerts[:20]]
    return state, report, notices


def readonly(path):
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("数据库路径无效")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return db


def run(previous, manual_text, started=None):
    from . import receipts
    from .stagefix import USER_DB, ORPHAN_MEDIA_ROOT
    manual = registered(manual_text)
    path = Path(USER_DB)
    with closing(readonly(path)) as db:
        with receipts.Downloader(db) as qb:
            with receipts.Verifier(db, path, Path(ORPHAN_MEDIA_ROOT)) as verify:
                now = int(time.time())
                return collect(db, qb, verify, previous, manual, now, started or now)
