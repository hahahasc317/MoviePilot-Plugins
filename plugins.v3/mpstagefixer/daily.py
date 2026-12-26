"""每日汇总。仅读业务库和受限的日志窗口，不保存地址、令牌、路径或原始报错。"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from urllib.parse import urlsplit

STAMP = "%Y-%m-%d %H:%M:%S"
_EVENT = re.compile(rb"^(?:\xef\xbb\xbf)?(?:\xe3\x80\x90|\[)(?:ERROR|CRITICAL|FATAL)(?:\xe3\x80\x91|\])\s*(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)")
_URL = re.compile(r"https?://[^/\s?#]+", re.I)
LIMIT = 48 * 1024 * 1024
_SCRAPE_LIMIT = 32768
_SCRAPE = re.compile(
    r"^\ufeff?(?:【INFO】|\[INFO\])\s*(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)"
    r"(?:[,.][0-9]{1,6})?(?:\s+\[[^\]\r\n]{0,128}\])?\s+(?:-\s+)?scraping\.py\s+-\s+"
    r"(开始刮削|已保存文件|已(?:通过硬链接)?保存图片)[:：]\s*"
    r"(/(?!/)[^\r\n\x00]+\.(strm|nfo|jpe?g|png|webp))(?: \.\.\.)?\s*$", re.I
)


def _host(value):
    try:
        return urlsplit(value or "").hostname
    except (ValueError, TypeError):
        return None


def _scrape_event(line, start, end):
    """只接受宿主刮削模块明确记录的本地文件事件，路径摘要只用于本轮内存统计。"""
    try:
        match = _SCRAPE.fullmatch(line.decode("utf-8"))
        if not match:
            return None
        stamp = match[1].replace("T", " ")
        if not start <= stamp < end:
            return None
        when = datetime.fromisoformat(stamp)
    except (UnicodeError, ValueError):
        return None
    verb, path, ext = match[2], match[3], match[4].lower()
    if verb == "开始刮削" and ext == "strm":
        kind = "scan"
    elif verb == "已保存文件" and ext == "nfo":
        kind = "nfo"
    elif verb.endswith("保存图片") and ext in ("jpg", "jpeg", "png", "webp"):
        kind = "image"
    else:
        return None
    return kind, hashlib.sha256(path.encode("utf-8")).digest(), when


def _scrape_summary(events, limited):
    if not events:
        return None
    # 先按类型、路径和时间排序，兼容日志轮转、交错写入及同秒重复检查。
    counts = dict(scan=0, paths=0, near=0, nfo=0, image=0, repeat_saves=0, limited=limited)
    previous = None
    for event in sorted(events):
        kind, _, stamp = event
        counts[kind] += 1
        if previous is not None and event[:2] == previous[:2]:
            if kind == "scan":
                counts["near"] += int((stamp - previous[2]).total_seconds() <= 120)
            else:
                counts["repeat_saves"] += 1
        elif kind == "scan":
            counts["paths"] += 1
        previous = event
    return counts


def logs(folder, start, end, hosts):
    """最多读取 48 MiB。一个 RSS 请求常记录两条错误，仅计请求端一条。"""
    totals = Counter()
    rss = Counter()
    events = []
    limited = False
    oldest = None
    remaining = LIMIT
    if folder.resolve() != folder:
        return {}, {}, False, None
    for i in range(12):
        file = folder / ("moviepilot.log" + (f".{i}" if i else ""))
        try:
            fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            break
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                break
            f.seek(max(0, info.st_size - remaining))
            need_stamp = True
            while remaining:
                line = f.readline(min(65536, remaining))
                if not line:
                    break
                remaining -= len(line)
                if need_stamp:
                    hit = re.search(rb"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d", line[:60])
                    if hit:
                        need_stamp = False
                        stamp = hit[0].decode().replace("T", " ")
                        oldest = min(oldest or stamp, stamp)
                if len(line) <= 8192 and b"scraping.py" in line[:256]:
                    event = _scrape_event(line, start, end)
                    if event:
                        if len(events) < _SCRAPE_LIMIT:
                            events.append(event)
                        else:
                            limited = True
                match = _EVENT.match(line)
                if not match or not start <= match[1].decode().replace("T", " ") < end:
                    continue
                body = line[match.end():match.end()+4096].decode("utf-8", "ignore")
                if "rss.py" in body and "RSS" in body and "失败" in body:
                    totals["rss"] += 1
                    url = _URL.search(body)
                    number = hosts.get(_host(url[0])) if url else None
                    if number:
                        rss[int(number)] += 1
                elif "submission.py" in body and "限流" in body:
                    totals["limited"] += 1
                elif "qbittorrent.py" in body and "添加种子出错" in body:
                    totals["add_error"] += 1
                    # 仅单列客户端明确返回的 Conflict，保留所有添加报错的总数。
                    # 不能根据标题、同秒事件或 HTTP 状态猜测是否已经重下。
                    reason = body.split("添加种子出错", 1)[1]
                    if len(line) <= match.end() + 4096 and re.fullmatch(
                            r"\s*[:：]\s*Conflict\s*", reason, re.I):
                        totals["add_conflict"] += 1
        if not remaining or (oldest and oldest <= start):
            break
    return dict(totals), dict(rss), bool(oldest and oldest <= start), _scrape_summary(events, limited)


_GENERATION = re.compile(r"【(监控生活事件|监控整理STRM生成)】生成\s*STRM\s*文件成功[:：]\s*(/.*\.strm)\s*$", re.I)


def paired_events(folder, start, end):
    """按同路径两种事件在 120 秒内的成对次数统计，不推断内容相同或重复刮削。"""
    if folder.resolve() != folder:
        return None
    last, pairs, total, remaining = {}, 0, 0, 16 * 1024 * 1024
    for suffix in ("", ".1", ".2", ".3"):
        try:
            fd = os.open(folder/("p115strmhelper.log"+suffix), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            break
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                break
            size = min(remaining, info.st_size)
            f.seek(info.st_size - size)
            remaining -= size
            # 倒序读取，保留跨轮转边界的相邻事件。
            for raw in reversed(f.read(size).splitlines()):
                if b".strm" not in raw or b"STRM" not in raw:
                    continue
                stamp = re.search(rb"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", raw[:52])
                if not stamp or not start <= stamp[0].decode() < end:
                    continue
                event = _GENERATION.search(raw[:8192].decode("utf-8", "replace"))
                if not event:
                    continue
                try:
                    when = datetime.strptime(stamp[0].decode(), STAMP)
                except ValueError:
                    continue
                key = hashlib.sha256(event[2].encode()).digest()
                total += 1
                if key in last and last[key][0] != event[1] and 0 <= (last[key][1]-when).total_seconds() <= 120:
                    pairs += 1
                    del last[key]
                else:
                    last[key] = event[1], when
            if not remaining:
                break
    return dict(events=total, pairs=pairs) if total else None


def _cooldown(until, now):
    if not isinstance(until, str) or len(until) > 48:
        return ""
    try:
        moment = datetime.fromisoformat(until[:-1] + "+00:00" if until.endswith("Z") else until)
        if moment.timestamp() > now.timestamp():
            return moment.astimezone().strftime("%m-%d %H:%M:%S")
    except (OSError, TypeError, ValueError, OverflowError):
        pass
    return ""


def _deferred(db, now):
    """只读 MP 的明确暂缓记录。正常成功后的最小请求间隔不算流控。"""
    result = []
    try:
        rows = db.execute("""
            SELECT b.site_id,b.last_error,b.next_allowed_at
            FROM subscriptionsitebudget b JOIN site s ON s.id=b.site_id
            WHERE s.is_active=1 AND b.last_outcome='deferred'
              AND coalesce(b.consecutive_failures,0)<2
            ORDER BY b.site_id
        """)
        for number, err, until in rows:
            cooldown = _cooldown(until, now)
            if type(number) is not int or number <= 0 or not cooldown:
                continue
            label = "触发流控" if re.search(r"流控|频繁|限流|\b429\b", str(err or "")[:512]) else "暂缓访问"
            result.append([number, label, cooldown])
            if len(result) >= 10:
                break
    except sqlite3.Error:
        # 旧版宿主可能没有 last_outcome，保留原有连续失败统计。
        return []
    return result


def _budget(db, now):
    try:
        rows = db.execute("""
            SELECT b.site_id,b.consecutive_failures,b.last_error,b.next_allowed_at
            FROM subscriptionsitebudget b JOIN site s ON s.id=b.site_id
            WHERE s.is_active=1 AND b.consecutive_failures>=2
            ORDER BY b.consecutive_failures DESC,b.site_id LIMIT 10
        """)
        result = []
        for number, count, err, until in rows:
            detail = str(err or "").lower()
            hint = "搜索失败"
            for rule, label in [(r"登录|权限|认证|401|403", "登录或权限提示"),
                                (r"频繁|限流|流控|429", "限流"), (r"超时|timeout", "超时")]:
                if re.search(rule, detail):
                    hint = label
                    break
            result.append([int(number), int(count), hint, _cooldown(until, now)])
        return result
    except sqlite3.Error:
        return None


def _site_labels(db, numbers):
    """仅在本机详情页关联异常站点。不存网址、密钥、账号、长数字串或自由文本。"""
    result = {}
    try:
        for number, name in db.execute("SELECT id,name FROM site WHERE is_active=1"):
            if (number in numbers and isinstance(name, str)
                    and re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9 _-]{1,24}", name)
                    and not re.search(r"\d{6}|[a-zA-Z0-9]{16}", name)):
                result[str(number)] = name.strip()
    except sqlite3.Error:
        pass
    return result


def current_sites(path=Path("/config/user.db"), now=None):
    """详情页只查本地站点状态，不读日志、不连接站点、不改变重试时间。"""
    try:
        if not path.is_file() or path.resolve() != path:
            return []
        now = now or datetime.now()
        begin = time.monotonic()
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.1)) as db:
            db.set_progress_handler(lambda: int(time.monotonic()-begin > .2), 1000)
            db.execute("BEGIN")
            failures = _budget(db, now) or []
            deferred = _deferred(db, now)
            if not failures and not deferred:
                return []
            names = _site_labels(db, {r[0] for r in failures + deferred})
        lines = []
        for number, count, hint, until in failures:
            label = names.get(str(number)) or f"站点 {number}"
            lines.append(f"{label} · 连续失败 {count} 次，{hint}" + (f"，最早可重试 {until}" if until else ""))
        for number, hint, until in deferred:
            label = names.get(str(number)) or f"站点 {number}"
            lines.append(f"{label} · {hint}，最早可重试 {until}")
        return lines
    except (sqlite3.Error, OSError, ValueError, TypeError, RuntimeError, OverflowError):
        return []


def collect(path: Path, now=None):
    if not path.is_file() or path.resolve() != path:
        raise ValueError("未找到主库")
    end = (now or datetime.now()).replace(microsecond=0)
    start = end - timedelta(days=1)
    window = (start.strftime(STAMP), end.strftime(STAMP))
    begin = time.monotonic()
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1)) as db:
        db.set_progress_handler(lambda: int(time.monotonic() - begin > 4), 5000)
        downloads = db.execute("SELECT count(*) FROM downloadhistory WHERE date>=? AND date<?", window).fetchone()[0]
        transfers, success = db.execute("""
            SELECT count(*),coalesce(sum(CASE WHEN status=1 THEN 1 ELSE 0 END),0)
            FROM transferhistory WHERE date>=? AND date<?""", window).fetchone()
        subs = db.execute("SELECT count(*) FROM subscribe").fetchone()[0]
        # 同一订阅、同一下载器、同一哈希与相同集号仍可能是必要的重试。
        repeated, same_as_last, changed = db.execute("""
            WITH recent AS (
              SELECT downloader,lower(download_hash) AS digest,media_source,media_id,seasons,episodes,date,id,
                     CASE WHEN json_valid(note) THEN json_extract(note,'$.subscription_download.subscription_id') END sid
              FROM downloadhistory WHERE date>=? AND date<? AND length(download_hash)=40
                AND lower(download_hash) NOT GLOB '*[^a-f0-9]*' AND episodes<>''
            ), numbered AS (
              SELECT date,episodes,row_number() OVER (
                PARTITION BY sid,downloader,digest,media_source,media_id,seasons,episodes ORDER BY date,id
              ) AS seq, lag(episodes) OVER (
                PARTITION BY sid,downloader,digest,media_source,media_id,seasons ORDER BY date,id
              ) AS prior FROM recent WHERE typeof(sid)='integer' AND sid>0
            ) SELECT coalesce(sum(seq>1),0),coalesce(sum(episodes=prior),0),coalesce(sum(episodes!=prior),0)
              FROM numbered WHERE date>=?
        """, ((end-timedelta(days=7)).strftime(STAMP), window[1], window[0])).fetchone()
        budgets = _budget(db, end)
        deferred = _deferred(db, end)
        affected = {r[0] for r in (budgets or []) + deferred}
        hosts = {}
        for number, url in db.execute("SELECT id,rss FROM site WHERE is_active=1"):
            host = _host(url)
            if host:
                hosts[host] = None if host in hosts else number
        labels = _site_labels(db, affected | set(hosts.values()))
    latency = int((time.monotonic()-begin)*1000)
    errors, rss, covered, scraping = logs(path.parent/"logs", *window, hosts)
    return dict(time=window[1], downloads=downloads, subscriptions=subs, repeated=repeated,
                same_as_last=same_as_last, changed=changed, scraping=scraping,
                transfers=transfers, success=success, database=path.stat().st_size, query_ms=latency,
                budget=budgets, deferred_sites=deferred, generation=paired_events(path.parent/"logs"/"plugins", *window),
                site_names={str(k): labels[str(k)] for k in set(rss) | affected
                            if str(k) in labels}, errors=errors, rss=rss, covered=covered)


def summary(data, old, sweep, completion):
    lines = [
        f"{data['time']} 前 24 小时，订阅共 {data['subscriptions']} 条",
        f"下载登记 {data['downloads']}，其中近 7 天同任务同集再次登记 {data['repeated']}（含重试）",
        f"整理成功 {data['success']} / {data['transfers']} 次",
    ]
    if data.get("same_as_last") or data.get("changed"):
        lines.insert(2, f"与同一订阅任务上次登记相比，集号相同 {data['same_as_last']} 次，"
                     f"集号有变化 {data['changed']} 次。登记次数不代表重复下载次数。")
    if completion:
        lines.append(f"入库对账 {completion.get('time', '')}，待复查 {completion.get('waiting', 0)}，"
                     f"未解除提醒 {completion.get('alerts', 0)}，本轮证据不足 {completion.get('incomplete', 0)}")
        if "video_alerts" in completion:
            lines.append(f"其中入库链路待核 {completion['video_alerts']} 个任务，"
                         f"仅资料 {completion.get('metadata_alerts', 0)} 个，"
                         f"上次提醒待重核 {completion.get('unconfirmed', 0)} 个。"
                         f"另有 {completion.get('other_versions', 0)} 个文件已核到同集其他版本。")
    if sweep and sweep.get("source") != "quick":
        line = f"最近全量扫描 {sweep.get('time', '')}，暂存发现 {sweep.get('findings', 0)}"
        link = sweep.get("links") or {}
        if link:
            line += f"，链接匹配 {link.get('matched', 0)} / {link.get('scanned', 0)}"
        if sweep.get("aborted") or link.get("incomplete"):
            line += "（扫描不完整）"
        lines.append(line)
    if data.get("generation"):
        gen = data["generation"]
        lines.append(f"可见 STRM 生成事件 {gen['events']} 条，其中两种监控在两分钟内处理同一路径 {gen['pairs']} 对")
    if data.get("scraping"):
        s = data["scraping"]
        scope = "可见刮削日志（已达统计上限）" if s["limited"] else "可见刮削日志"
        lines.append(f"{scope}中，{s['paths']} 个 STRM 路径共检查 {s['scan']} 次，"
                     f"其中两分钟内同路径再次检查 {s['near']} 次。"
                     f"保存 NFO {s['nfo']} 次、图片 {s['image']} 次，同路径再次保存 {s['repeat_saves']} 次。")
    if "source_problems" in data:
        issues = data["source_problems"]
        if issues is None:
            lines.append("下载器异常任务查询未完成。")
        elif issues["missing"] or issues["error"] or issues["limited"]:
            scope = "前 100 个异常任务中" if issues["limited"] else ""
            lines.append(f"下载器{scope}订阅源文件缺失 {issues['missing']} 个任务，"
                         f"其他错误 {issues['error']} 个。源文件缺失不等于媒体库缺集。")
    errors = data["errors"]
    scope = "日志" if data["covered"] else "可见日志（覆盖不足 24 小时）"
    lines.append(f"{scope}中 RSS 请求异常 {errors.get('rss', 0)} 次，提交限流 {errors.get('limited', 0)} 次")
    conflicts = errors.get("add_conflict", 0)
    if conflicts:
        lines.append(f"qB 添加返回 Conflict {conflicts} 次，其他添加错误 {errors['add_error'] - conflicts} 次。"
                     "冲突可能来自已有任务或整包补选，需结合实际选集核对。")
    else:
        lines.append(f"qB 添加错误 {errors.get('add_error', 0)} 次")
    if data["rss"]:
        lines.append("RSS 异常分布 " + "、".join(f"站点 {int(i)} 有 {n} 次" for i,n in data["rss"].items()))
    if data["budget"] is None:
        lines.append("未读取到站点退避状态")
    for number, count, hint, until in data["budget"] or []:
        lines.append(f"站点 {number} 连续失败 {count} 次，{hint}" + (f"，等待至 {until}" if until else ""))
    for number, hint, until in data.get("deferred_sites") or []:
        lines.append(f"站点 {number} {hint}，最早可重试 {until}")
    growth = (f"，较上次 {(data['database']-old['database'])/1048576:+.1f} MiB"
              if old.get("database") else "")
    lines.append(f"主库 {data['database']/1048576:.1f} MiB{growth}，本次汇总查询 {data['query_ms']} ms")
    return "\n".join(lines)
