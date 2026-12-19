"""mp-stage 暂存残留扫描与修复引擎。

移植自实证脚本（2026-10-25 首例，2026-11-06 光阴之外 E32/E33/E35 复证）：
MoviePilot 持久化整理经 CloudDrive2 写 115 时，上传期对象为暂存名
`某某.mkv**.mp-stage-<hex>`；上传完成后 CD2 promote 改名到正式名。promote 失败时
对象永久残留（115 对象级隐藏尾巴属性会拼回 `**`，三条改名通道均不可修复），
且 MP 整理记录记为成功。暂存名被 strm 插件按非媒体跳过 → Emby 缺集。

115网盘Plus（P115Disk）通道偶发变体：`<stem>.mp-stage-<hex>`，无 `**`、扩展名丢失，
正式名从 transfer.history dest 匹配兜底。

唯一有效修复：SHA1 秒传重建全新干净对象 + 删除旧对象（进回收站可恢复）。
"""

from __future__ import annotations

import glob
import json
import os
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

import requests
from p115client import P115Client

from app.sdk.logging import logger

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) MPStageFixer/1.0"
USER_DB = "/config/user.db"
LOG_GLOB = "/config/logs/plugins/p115strmhelper.log*"
ORPHAN_MEDIA_ROOT = "/media"
ORPHAN_MIN_AGE = 24 * 3600  # 换版进行中的新鲜边车不足 24 小时不清理
VIDEO_STEM_EXTS = (".mkv", ".mp4", ".ts", ".iso", ".rmvb", ".avi", ".wmv", ".flv", ".m2ts", ".mov")
DIR_ASSET_RE = re.compile(
    r"^(movie(\.nfo|4kbackground\.jpg)?|landscape\.jpg|thumb\.jpg|backdrop\..*|banner\..*|clearart\..*|"
    r"disc\..*|fanart\..*|logo\..*|poster\..*|tvshow\.nfo|season[a-z0-9_-]*\.(jpg|png|nfo))$", re.I
)
SIDECAR_RE = re.compile(r"(-mediainfo\.json|\.nfo|\.jpg|\.png)$", re.I)
MEDIA_EXT = re.compile(
    r"\.(mkv|mp4|ts|iso|wmv|avi|rmvb|flv|mov|m2ts|mpg|mpeg|webm)$", re.I
)
SHA_RE = re.compile(r"[0-9A-Fa-f]{40}")
# 日志事件字段提取（纯正则，绝不对日志文本求值：文件名来自种子，属外部可控输入）
LOG_EVENT_RE = re.compile(r"\{'id'.*?\}")
LOG_FILE_ID_RE = re.compile(r"'file_id':\s*'?(\d+)'?")
LOG_SHA1_RE = re.compile(r"'sha1':\s*'([0-9A-Fa-f]{40})'")
# 暂存对象最小年龄：上传刚完成、CD2 尚未 promote 改名的正常对象不触碰
STAGE_MIN_AGE = 5 * 60
# 边车文件名的「-后缀」形式（如 S01E01-thumb.jpg），剥离后再与 strm/视频 stem 比对
SIDECAR_SUFFIX_RE = re.compile(
    r"-(thumb|fanart|poster|landscape|banner|clearart|clearlogo|logo|backdrop|disc)$", re.I
)
# 孤儿边车单轮删除上限：超过视为异常（strm 临时缺失/挂载抖动），本轮只统计不删除
ORPHAN_MAX_DELETE = 50


def load_cookie() -> str:
    """从 P115Disk 插件配置读取 115 cookie（不打印内容）。"""
    con = sqlite3.connect(f"file:{USER_DB}?mode=ro", uri=True)
    try:
        row = con.execute(
            "select config_data from plugininstance where instance_id='P115Disk'"
        ).fetchone()
    finally:
        con.close()
    cookie = (json.loads(row[0]) if row else {}).get("cookie")
    if not cookie:
        raise RuntimeError("P115Disk 插件配置中没有 cookie")
    return cookie


def make_client() -> P115Client:
    """创建 115 客户端。"""
    return P115Client(load_cookie())


def library_root_cid(client: P115Client) -> int:
    """媒体库根目录 /最近接收 的 cid。"""
    root = client.fs_files({"cid": 0, "limit": 100, "show_dir": 1})
    for item in root.get("data") or []:
        if item.get("n") == "最近接收":
            return int(item["cid"])
    raise RuntimeError("115 根目录下未找到「最近接收」")


class StageRateLimited(RuntimeError):
    """115 接口被限流，本轮扫描熔断。"""


# 115 限流特征（小写匹配）
RATE_LIMIT_MARKERS = ("770004", "限流", "rate limit", "too many request", "访问频繁", "请求频繁")
# 列目录分页大小与连续失败熔断阈值
LIST_PAGE_SIZE = 1000
MAX_CONSECUTIVE_FAILURES = 3


def _is_rate_limited(text: str) -> bool:
    """判断错误信息是否为限流。"""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in RATE_LIMIT_MARKERS)


def list_dir(client: P115Client, cid: int) -> List[dict]:
    """分页列出目录全部直接子项；限流抛 StageRateLimited，其他失败抛 RuntimeError。

    超过 1000 项的目录也能完整列出，避免漏扫残留或误判同名正式对象不存在。
    """
    items: List[dict] = []
    offset = 0
    while True:
        try:
            resp = client.fs_files(
                {"cid": cid, "limit": LIST_PAGE_SIZE, "offset": offset, "show_dir": 1}
            )
        except Exception as err:
            if _is_rate_limited(str(err)):
                raise StageRateLimited(str(err)) from err
            raise RuntimeError(f"列目录失败: {err}") from err
        time.sleep(0.4)  # webapi 限速保护
        if isinstance(resp, dict) and resp.get("state") is False:
            message = json.dumps(resp, ensure_ascii=False)[:200]
            if _is_rate_limited(message):
                raise StageRateLimited(message)
            raise RuntimeError(f"列目录失败: {message}")
        data = resp.get("data") or []
        items.extend(data)
        offset += len(data)
        try:
            total = int(resp.get("count") or 0)
        except (TypeError, ValueError):
            total = 0
        if not data or len(data) < LIST_PAGE_SIZE or offset >= total:
            break
    return items


def walk(client: P115Client, root_cid: int,
         max_dirs: int = 3000) -> Tuple[List[dict], int, Optional[str]]:
    """广度优先遍历媒体库。

    :return: (残留清单, 已扫描目录数, 中止原因)；被限流或连续失败时中止本轮，原因非空
    """
    queue: List[Tuple[str, int]] = [("/", root_cid)]
    findings: List[dict] = []
    visited = 0
    failures = 0
    while queue and visited < max_dirs:
        path, cid = queue.pop(0)
        visited += 1
        try:
            items = list_dir(client, cid)
        except StageRateLimited as err:
            logger.warning(f"MPStageFixer：115 限流，全量扫描中止于 {path}: {err}")
            return findings, visited, "115 限流"
        except Exception as err:
            failures += 1
            logger.warning(f"MPStageFixer：列目录失败 {path}: {err}")
            if failures >= MAX_CONSECUTIVE_FAILURES:
                return findings, visited, f"连续 {failures} 次列目录失败：{err}"
            time.sleep(3)
            continue
        failures = 0
        for item in items:
            name = item.get("n") or ""
            if item.get("fid") is None:  # 目录
                queue.append((f"{path}/{name}", int(item["cid"])))
                continue
            if "mp-stage" in name or "**" in name:
                findings.append(_finding_from_item(f"{path}/{name}", cid, item))
    return findings, visited, None


def resolve_dir_cid(client: P115Client, root_cid: int, dir_path: str) -> Optional[int]:
    """把 /最近接收/... 的网盘路径解析为目录 cid。"""
    rel = dir_path[len("/最近接收") :].strip("/") if dir_path.startswith("/最近接收") else dir_path.strip("/")
    cid = root_cid
    if not rel:
        return cid
    for part in rel.split("/"):
        if not part:
            continue
        found = None
        for item in list_dir(client, cid):
            if item.get("fid") is None and item.get("n") == part:
                found = int(item["cid"])
                break
        if found is None:
            return None
        cid = found
    return cid


def scan_one_dir(client: P115Client, cid: int) -> List[dict]:
    """扫描单个目录，返回残留清单。"""
    findings: List[dict] = []
    for item in list_dir(client, cid):
        name = item.get("n") or ""
        if item.get("fid") is None:
            continue
        if "mp-stage" in name or "**" in name:
            findings.append(_finding_from_item(name, cid, item))
    return findings


def _finding_from_item(path: str, cid: int, item: dict) -> dict:
    """把 webapi 文件条目整理为残留清单条目。"""
    return {
        "path": path,
        "dir_cid": cid,
        "fid": int(item.get("fid") or 0),
        "name": item.get("n") or "",
        "size": int(item.get("s") or 0),
        "pickcode": item.get("pc") or "",
        "sha": (item.get("sha") or "").strip(),
        "mtime": _item_mtime(item),
    }


def _item_mtime(item: dict) -> Optional[int]:
    """取 webapi 条目最近的时间戳（秒）；字段缺失或无法解析时返回 None。"""
    stamps = []
    for key in ("tu", "te", "tp", "t"):
        value = item.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text.isdigit():
            stamps.append(int(text))
    return max(stamps) if stamps else None


def is_fresh(finding: dict, now: Optional[float] = None) -> bool:
    """暂存对象是否过于新鲜（可能仍在正常 promote 流程中）。时间未知时按非新鲜处理。"""
    mtime = finding.get("mtime")
    if not mtime:
        return False
    return (now or time.time()) - mtime < STAGE_MIN_AGE


def infer_clean_name(name: str) -> Optional[str]:
    """按去尾巴 stem 直接推断正式文件名。"""
    base = name.split("**", 1)[0]
    base = re.sub(r"\.mp-stage-[0-9a-fA-F]+$", "", base)
    if base and MEDIA_EXT.search(base) and base != name:
        return base
    return None


def clean_name_from_history(stem: str) -> Optional[str]:
    """丢扩展名变体兜底：按去尾巴后的 stem 匹配 MP 整理历史 dest 正式名。

    连接 MoviePilot 数据库只读查询 transferhistory，取最新一条 basename
    去扩展名后与 stem 精确相等且扩展名为媒体扩展名的记录。任何异常都
    返回 None，不影响主流程。
    """
    if not stem or MEDIA_EXT.search(stem):
        return None
    try:
        import sys as _sys

        from sqlalchemy import create_engine, text

        if "/app" not in _sys.path:
            _sys.path.insert(0, "/app")
        from app.runtime.config import settings  # pylint: disable=import-outside-toplevel

        if str(settings.DB_TYPE).lower() == "postgresql":
            engine = create_engine(settings.DB_POSTGRESQL_URL())
        else:
            engine = create_engine(f"sqlite:///{settings.CONFIG_PATH}/user.db")
        try:
            with engine.connect() as conn:
                rows = conn.execute(
                    text(
                        "select dest from transferhistory "
                        "where dest like :pat order by id desc limit 50"
                    ),
                    {"pat": f"%/{stem}.%"},
                ).fetchall()
        finally:
            engine.dispose()
        for (dest,) in rows:
            basename = os.path.basename(str(dest or ""))
            if not basename or "." not in basename:
                continue
            candidate_stem, ext = basename.rsplit(".", 1)
            if candidate_stem == stem and MEDIA_EXT.search(f".{ext}"):
                return basename
    except Exception:
        return None
    return None


def parse_log_sha1(line: str, fid: int) -> Optional[str]:
    """从单行生活事件日志中解析指定 file_id 的 SHA1（纯正则，不求值）。"""
    for match in LOG_EVENT_RE.finditer(line):
        snippet = match.group(0)
        id_match = LOG_FILE_ID_RE.search(snippet)
        sha_match = LOG_SHA1_RE.search(snippet)
        if id_match and sha_match and id_match.group(1) == str(fid):
            return sha_match.group(1).upper()
    return None


def sha1_from_logs(fid: int) -> Optional[str]:
    """从 p115strmhelper 生活事件日志回溯文件 SHA1。"""
    for logfile in sorted(glob.glob(LOG_GLOB), reverse=True):
        try:
            with open(logfile, encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if str(fid) not in line or "'sha1'" not in line:
                        continue
                    sha1 = parse_log_sha1(line, fid)
                    if sha1:
                        return sha1
        except OSError:
            continue
    return None


def get_sha1(client: P115Client, finding: dict) -> Optional[str]:
    """获取残留对象 SHA1：条目自带 → 详情接口 → 生活事件日志。"""
    if SHA_RE.fullmatch(finding.get("sha") or ""):
        return finding["sha"].upper()
    try:
        detail = client.fs_file(f"https://115.com/?pickcode={finding['pickcode']}")
        data = detail.get("data") if isinstance(detail.get("data"), list) else []
        for item in data:
            if str(item.get("fid")) == str(finding["fid"]) and SHA_RE.fullmatch(
                str(item.get("sha") or "")
            ):
                return item["sha"].upper()
    except Exception:
        pass
    return sha1_from_logs(finding["fid"])


def _verify_pair(listing: List[dict], finding: dict, clean: str,
                 upload_sha: Optional[str] = None) -> Tuple[str, str]:
    """在同一次列目录结果中核验源和目标，防止把已改名的正片当暂存对象删除。

    missing 表示源有效、尚无正式对象，ready 表示两者独立且一致。
    其余结果直接返回给扫描报告。
    """
    fid, size = finding["fid"], finding["size"]
    if fid <= 0 or size <= 0:
        return "manual", f"暂存对象缺少有效文件 ID 或大小: {finding['name']}"
    sources = [i for i in listing if str(i.get("fid")) == str(fid)]
    if (len(sources) != 1 or sources[0].get("n") != finding["name"]
            or str(sources[0].get("s")) != str(size)):
        return "manual", f"暂存对象已变化或无法确认，跳过处理: {finding['name']}"
    source = sources[0]
    if is_fresh({"mtime": _item_mtime(source)}):
        return "fresh", f"暂存对象刚更新，等待下轮复查: {finding['name']}"
    targets = [i for i in listing if i.get("n") == clean]
    if len(targets) > 1:
        return "manual", f"同名正式对象不唯一: {clean}"
    target = targets[0] if targets else {}
    hashes = {
        str(value).upper()
        for value in (finding.get("sha"), source.get("sha"), upload_sha, target.get("sha"))
        if SHA_RE.fullmatch(str(value or ""))
    }
    if len(hashes) > 1:
        return "manual", f"对象 SHA1 不一致，保留暂存文件: {clean}"
    if not targets:
        return "missing", clean
    target_fid = str(target.get("fid") or "")
    if not target_fid.isdecimal() or int(target_fid) in (0, fid):
        return "manual", f"无法确认正式对象有独立文件 ID: {clean}"
    if str(target.get("s")) != str(size):
        return "manual", f"正式名已存在但大小不同，需人工核对: {clean}"
    return "ready", clean


def fix_one(client: P115Client, finding: dict) -> Tuple[str, str]:
    """修复单个残留对象，返回 (结果类别, 说明)。

    类别: fixed（秒传重建）/ dedup（正式对象已在，仅清理）/ fresh（过新跳过）/
    manual / failed。
    """
    name = finding["name"]
    if is_fresh(finding):
        return "fresh", f"对象不足 {STAGE_MIN_AGE // 60} 分钟，可能仍在正常改名，下轮再查: {name}"
    clean = infer_clean_name(name)
    if not clean:
        stem = re.sub(r"\.mp-stage-[0-9a-fA-F]+$", "", name.split("**", 1)[0])
        clean = clean_name_from_history(stem)
        if clean:
            logger.info(f"MPStageFixer：正式名取自 transfer.history: {clean}")
    if not clean:
        return "manual", f"无法推断正式名: {name}"

    try:
        listing = list_dir(client, finding["dir_cid"])
    except StageRateLimited:
        raise
    except Exception as err:
        return "failed", f"列目录失败: {err}"

    state, detail = _verify_pair(listing, finding, clean)
    if state not in ("ready", "missing"):
        return state, detail
    rebuilt = state == "missing"
    sha1 = None
    if rebuilt:
        sha1 = get_sha1(client, finding)
        if not sha1:
            return "manual", f"取不到 SHA1（日志可能已轮转）: {name}"
        try:
            url = client.download_url(finding["fid"], user_agent=UA)
            url = url["download_url"] if isinstance(url, dict) else str(url)
            sess = requests.Session()

            def read_range(spec: str, url=url, sess=sess):
                """按 Range 分片读取直链片段（UA 必须与取链一致）。"""
                r = sess.get(
                    url,
                    headers={"Range": f"bytes={spec}", "User-Agent": UA},
                    timeout=60,
                )
                r.raise_for_status()
                return r.content

            init = client.upload_file_init(
                clean, sha1, finding["size"], pid=finding["dir_cid"],
                read_range_bytes_or_hash=read_range,
            )
        except Exception as err:
            return "failed", f"秒传异常 {clean}: {type(err).__name__}: {err}"
        if init.get("status") != 2:
            return "failed", f"秒传未成功 status={init.get('status')}: {clean}"
    # 等待网盘落地后再核验，不在核验与删除之间额外等待。
    time.sleep(3 if rebuilt else 1)
    try:
        listing = list_dir(client, finding["dir_cid"])
    except StageRateLimited:
        raise
    except Exception as err:
        return "failed", f"复查列目录失败: {err}"
    state, detail = _verify_pair(listing, finding, clean, sha1)
    if state == "missing":
        return "failed", f"正式对象复核失败: {clean}"
    if state != "ready":
        return state, detail
    try:
        del_resp = client.fs_delete({"fid": finding["fid"]})
    except Exception as err:
        return "failed", f"删除旧对象异常 {name}: {err}"
    if not del_resp.get("state"):
        return "failed", f"删除旧对象失败: {name}"
    return ("fixed" if rebuilt else "dedup"), clean


def _sidecar_owner_stems(stem: str) -> Tuple[str, ...]:
    """边车可能归属的媒体 stem：原样，以及去掉 -thumb 等后缀的形式。"""
    stripped = SIDECAR_SUFFIX_RE.sub("", stem)
    return (stem, stripped) if stripped != stem else (stem,)


def find_orphan_sidecars(root: Optional[str] = None,
                         now: Optional[float] = None) -> Tuple[List[str], int]:
    """找出可清理的孤儿边车，返回 (候选路径列表, 防护拦截数)。

    判定：边车 stem（含去 -thumb 等后缀形式）不匹配同目录任何 strm/视频文件，
    且排除目录级资源（poster.jpg/season*.jpg 等）、不足 24 小时的新鲜文件。
    目录内一个 strm/视频都没有时整目录跳过：多半是 strm 正在重建或挂载异常，
    不能据此把整季边车当孤儿。
    """
    root = root or ORPHAN_MEDIA_ROOT
    now = now or time.time()
    candidates: List[str] = []
    guard = 0
    for dirpath, _dirs, files in os.walk(root):
        strm_stems = {f[:-5] for f in files if f.endswith(".strm")}
        video_stems = {
            os.path.splitext(f)[0] for f in files if f.lower().endswith(VIDEO_STEM_EXTS)
        }
        owners = strm_stems | video_stems
        for f in files:
            if DIR_ASSET_RE.match(f):
                continue
            m = SIDECAR_RE.search(f)
            if not m:
                continue
            if any(s in owners for s in _sidecar_owner_stems(f[: m.start()])):
                continue
            path = os.path.join(dirpath, f)
            if not owners:
                guard += 1
                continue
            try:
                if now - os.path.getmtime(path) < ORPHAN_MIN_AGE:
                    guard += 1
                    continue
            except OSError:
                guard += 1
                continue
            candidates.append(path)
    return candidates, guard


def clean_orphan_sidecars(apply: bool = True,
                          max_delete: int = ORPHAN_MAX_DELETE) -> Tuple[int, int, bool]:
    """清理换代残留的孤儿边车（本地 /media）。

    候选数超过 max_delete 时判定为异常（strm 大面积缺失），本轮一个都不删。
    返回 (删除数, 防护拦截数, 是否触发刹车)；apply=False 时仅统计。
    """
    candidates, guard = find_orphan_sidecars()
    if len(candidates) > max_delete:
        logger.warning(
            f"MPStageFixer：孤儿边车候选 {len(candidates)} 个，超过单轮上限 {max_delete}，"
            "疑似 strm 缺失或挂载异常，本轮不删除"
        )
        return 0, guard + len(candidates), True
    deleted = 0
    for path in candidates:
        if not apply:
            deleted += 1
            continue
        try:
            os.remove(path)
            deleted += 1
            logger.info(f"MPStageFixer：孤儿边车已删除: {path}")
        except OSError:
            guard += 1
    return deleted, guard, False
