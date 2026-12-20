"""复用暂存扫描的网盘目录，核对 STRM 与 115 文件编号。仅复核，绝不改写文件。"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from urllib.parse import urlsplit

_API = "/api/v1/plugin/P115StrmHelper/redirect_url"
_CODE = re.compile("[a-zA-Z0-9]{17}")
_VIDEO = re.compile(r"\.(mkv|mp4|iso|ts|m2ts|mov|m4v|mpg|avi|rmvb|wmv|flv|webm|vob|mpeg)$", re.I)
_MAX_CHECKS = 10
_GRACE = 86400


def configured_address(database, root):
    """只使用本机启用的同账号默认模板；不向 STRM 中指向的地址发请求。"""
    path = Path(database)
    if not path.is_file() or path.resolve() != path:
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        data = {name: json.loads(config) for name, config in db.execute(
            "SELECT instance_id,config_data FROM plugininstance WHERE is_enabled=1 "
            "AND instance_id IN ('P115Disk','P115StrmHelper')")}
    disk, conf = data.get("P115Disk", {}), data.get("P115StrmHelper", {})
    first = re.search(r"(?i)\bUID\s*=\s*(\d+)", disk.get("cookie") or "")
    second = re.search(r"(?i)\bUID\s*=\s*(\d+)", conf.get("cookies") or "")
    if not (disk.get("enabled") and conf.get("enabled") and first and second and first[1] == second[1]
            and conf.get("transfer_monitor_paths") == f"{root}#/最近接收#"
            and conf.get("link_redirect_mode") == "cookie" and not conf.get("strm_url_template_enabled")):
        return None
    address = str(conf.get("moviepilot_address") or "").rstrip("/")
    u = urlsplit(address)
    if (u.scheme in ("http", "https") and u.hostname and not u.username and not u.password
            and not u.query and not u.fragment and not u.path and address == f"{u.scheme}://{u.netloc}"):
        return address
    return None


def parse(data, address):
    text = data.decode("utf8").strip()
    prefix = f"{address}{_API}?pickcode="
    if not text.startswith(prefix) or not _CODE.fullmatch(text[len(prefix):]):
        raise ValueError("非默认格式")
    return text[len(prefix):]


def classify(status, location, body):
    """仅接受已知 115 跳转或明确的文件不存在响应。登录、限流、网络故障均不作失效判定。"""
    if status in (301, 302, 307, 308):
        u = urlsplit(location)
        if (u.scheme in ("http", "https") and not u.username and not u.password
                and (u.hostname or "").endswith((".115cdn.net", ".115cdn.com", ".115.com", ".anxia.com"))):
            return "ok"
    if (status == 500 and "获取 115 下载地址失败" in body and "不存在或已删除" in body
            and re.search(r"(?<!\d)50015(?!\d)", body)
            and not re.search(r"限流|频繁|770004|未登录|超时|timeout|429|凭证|登录失效", body, re.I)):
        return "missing"
    return "unknown"


def probe(code):
    if not _CODE.fullmatch(code):
        return "unknown"
    time.sleep(1.5)
    conn = http.client.HTTPConnection("127.0.0.1", 3000, timeout=12)
    try:
        conn.request("GET", _API + "?pickcode=" + code, headers={"Connection": "close"})
        res = conn.getresponse()
        return classify(res.status, res.getheader("Location") or "", res.read(4096).decode(errors="ignore"))
    finally:
        conn.close()


@dataclass(frozen=True)
class Video:
    fid: int
    code: str
    stable: bool


def _read(path, address):
    if path.resolve(strict=True) != path:
        raise ValueError("链接路径")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        start = os.fstat(handle.fileno())
        if not (stat.S_ISREG(start.st_mode) and start.st_nlink == 1 and 0 < start.st_size < 4096):
            raise ValueError("文件状态")
        raw = handle.read(4096)
        info = os.fstat(handle.fileno())
        if len(raw) != start.st_size or start.st_ctime_ns != info.st_ctime_ns:
            raise ValueError("文件已变更")
    return parse(raw, address), (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns)


def _display(path):
    return re.sub(r"(?i)(https?:|[A-Za-z0-9]{17,}|[?&=\x00-\x1f]).*", "…", path.name)[:100]


def _links(root):
    def failed(error):
        raise error

    for folder, dirs, files in os.walk(root, onerror=failed, followlinks=False):
        for name in files:
            if name.lower().endswith(".strm"):
                yield Path(folder, name)


class Reviewer:
    def __init__(self, root, address, to_id):
        self.root = Path(root)
        self.address = address
        self.to_id = to_id
        self.files = defaultdict(list)
        self.known = set()
        self.complete = True

    def observe(self, path, cid, items):
        """目录列表仅在本轮内存中保留核对所需字段。"""
        try:
            parts = path.strip("/").split("/") if path.strip("/") else []
            if any(s in ("", ".", "..") for s in parts):
                raise ValueError
            for row in items:
                name = row.get("n") or ""
                if name in ("", ".", "..") or "/" in name or "\\" in name:
                    raise ValueError
                if not row.get("fid") or not _VIDEO.search(name):
                    continue
                file_id = int(row["fid"])
                if file_id <= 0 or int(row["cid"]) != int(cid):
                    raise ValueError
                self.known.add(file_id)
                code = row.get("pc") or ""
                stable = (int(row.get("s") or 0) > 50000000 and bool(_CODE.fullmatch(code))
                          and all(0 < int(row.get(k) or 0) <= time.time() - _GRACE for k in ("tp", "tu")))
                if not _CODE.fullmatch(code) or int(self.to_id(code)) != file_id:
                    self.complete = False
                    continue
                video = Video(file_id, code, stable)
                rel = Path(*parts, name)
                self.files[rel.with_suffix(".strm")].append(video)
                if rel.suffix.lower() == ".iso":
                    self.files[Path(str(rel) + ".strm")].append(video)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            self.complete = False

    def finish(self, checker=probe):
        if not self.complete or not self.known or not self.root.is_dir() or self.root.resolve() != self.root:
            return {"incomplete": True}
        used, pending = Counter(), []
        seen_paths = set()
        result = dict(scanned=0, matched=0, aliases=0, unmatched=0, different=0,
                      checked=0, working=0, confirmed=0, held=0, samples=[])
        for file in _links(self.root):
            result["scanned"] += 1
            seen_paths.add(file.relative_to(self.root))
            try:
                old, stamp = _read(file, self.address)
                fid = int(self.to_id(old))
                if fid <= 0:
                    raise ValueError
                used[fid] += 1
                hits = self.files.get(file.relative_to(self.root), [])
                if len(hits) != 1:
                    result["unmatched"] += 1
                    continue
                video = hits[0]
                if fid == video.fid:
                    result["matched"] += 1
                    result["aliases"] += int(old != video.code)
                    continue
                result["different"] += 1
                if video.stable and fid not in self.known and stamp[-1] / 1e9 <= time.time() - _GRACE:
                    pending.append((file, fid, old, stamp, video))
            except (ValueError, TypeError, KeyError, IndexError, OSError, OverflowError):
                result["unmatched"] += 1
        result["duplicate"] = sum(n > 1 for n in used.values())
        # 反向盘点只列线索。同一路径格式不明、同编号异名、ISO 两种名称都避免重复计数。
        # 生成规则可能排除某些视频，不能因为没有 STRM 就认定链接失效。
        covered = {video.fid for p in seen_paths for video in self.files.get(p, ())}
        unlinked = {}
        if result["scanned"]:
            for rel, videos in self.files.items():
                if len(videos) != 1:
                    continue
                video = videos[0]
                if video.stable and not used[video.fid] and video.fid not in covered:
                    unlinked.setdefault(video.fid, rel)
        result["unlinked"] = len(unlinked)
        result["unlinked_samples"] = [_display(p) for p in list(unlinked.values())[:5]]
        if not result["scanned"] or result["different"] > _MAX_CHECKS:
            result["incomplete"] = True
        else:
            for file, fid, old, stamp, video in pending:
                if used[fid] != 1 or used[video.fid]:
                    continue
                try:
                    if _read(file, self.address) != (old, stamp):
                        continue
                    before = checker(old)
                    result["checked"] += 1
                    if before == "ok":
                        if _read(file, self.address) == (old, stamp):
                            result["working"] += 1
                        continue
                    if before != "missing" or checker(video.code) != "ok":
                        result["incomplete"] = True
                        break
                    again = checker(old)
                    if again not in ("missing", "ok"):
                        result["incomplete"] = True
                        break
                    if again == "missing" and _read(file, self.address) == (old, stamp):
                        result["confirmed"] += 1
                        result["samples"].append(_display(file))
                except (ValueError, OSError, http.client.HTTPException):
                    result["incomplete"] = True
                    break
        result["held"] = result["different"] - result["working"] - result["confirmed"]
        return result


def summary(data):
    if not data:
        return ""
    if "scanned" not in data:
        return "115 链接复核未完成，已保留全部链接。"
    message = (f"115 链接复核 {data['scanned']} 份，编号一致 {data['matched']} 份"
               f"（含不同写法 {data['aliases']} 份），仍可用 {data['working']} 份，"
               f"确认失效 {data['confirmed']} 份，待核 {data['held']} 份，"
               f"路径或格式不明 {data['unmatched']} 份，重复指向 {data['duplicate']} 组。")
    if data.get("incomplete"):
        message += "本轮复核不完整。"
    if data.get("unlinked"):
        message += f"另有 {data['unlinked']} 个稳定视频未见同路径或同编号链接，请核对生成范围。"
    return message + "未自动改写。"
