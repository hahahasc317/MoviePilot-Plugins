"""对账的数据来源。只向管理员已有配置指定的服务发请求，不跟随跳转。"""
from __future__ import annotations

from contextlib import suppress
from http.client import HTTPException
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import stat
import urllib.parse as urls
import urllib.request as request
import xml.etree.ElementTree as ET

from . import completion, linkreview

LIMIT = 8 * 1024 * 1024


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _service(db, key, kind):
    row = db.execute("SELECT value FROM systemconfig WHERE key=?", (key,)).fetchone()
    choices = [r for r in json.loads(row[0]) if r.get("enabled") and r["type"] == kind] if row else []
    if len(choices) != 1:
        raise ValueError("服务配置不唯一")
    return choices[0]


def _origin(conf):
    host = conf["host"].strip().rstrip("/")
    if "://" not in host:
        host = ("https://" if conf.get("ssl") else "http://") + host
    u = urls.urlsplit(host)
    if (not u.hostname or u.scheme not in ("http", "https") or u.path or u.query or u.fragment
            or u.username is not None or u.password is not None or "\\" in host or any(c.isspace() for c in host)):
        raise ValueError("不支持的服务地址")
    if u.scheme == "http" and u.hostname != "localhost":
        # 明文只支持已有的本地地址，避免将无协议的外部主机默认为 HTTP。
        if not ip_address(u.hostname).is_private:
            raise ValueError("外部地址须启用 HTTPS")
    return host


class _Client:
    def __init__(self, conf, prefix):
        self.base = _origin(conf)
        self.prefix = prefix
        self.headers = {"Origin": self.base, "Referer": self.base + "/"}
        self.client = request.build_opener(request.ProxyHandler({}), _NoRedirect())

    def call(self, endpoint, **values):
        url = self.base + self.prefix + endpoint
        if values:
            url += "?" + urls.urlencode(values)
        req = request.Request(url, headers=self.headers)
        with self.client.open(req, timeout=6) as response:
            raw = response.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise ValueError("响应过大")
            return json.loads(raw)


class Downloader:
    def __init__(self, db):
        import qbittorrentapi
        item = _service(db, "Downloaders", "qbittorrent")
        self.name = item["name"]
        conf = item["config"]
        self.client = qbittorrentapi.Client(
            host=_origin(conf), username=conf["username"], password=conf["password"],
            FORCE_SCHEME_FROM_HOST=True, VERIFY_WEBUI_CERTIFICATE=True,
            REQUESTS_ARGS={"timeout": 8, "allow_redirects": False},
        )

    def __enter__(self):
        self.client.auth_log_in()
        return self

    def __exit__(self, *args):
        with suppress(Exception):
            self.client.auth_log_out()

    def completed(self):
        return list(self.client.torrents_info(status_filter="completed", sort="completion_on",
                                              reverse=True, limit=completion.MAX_COMPLETED))

    def files(self, digest):
        try:
            return list(self.client.torrents_files(torrent_hash=digest))
        except Exception as exc:
            # 列表快照和文件查询之间任务可能已被撤销，只跳过该任务。
            raise RuntimeError("下载任务文件清单不可用") from exc

    def errored(self):
        return list(self.client.torrents_info(status_filter="errored", limit=101))


def source_problems(path):
    """随日报查询一次下载器异常。仅标出仍关联的订阅源，不将其视为库内缺集。"""
    from contextlib import closing

    report = {"missing": 0, "error": 0, "details": [], "limited": False}
    with closing(completion.readonly(path)) as db, Downloader(db) as qb:
        tasks = qb.errored()
        report["limited"] = len(tasks) > 100
        seen = set()
        for task in tasks[:100]:
            status = task.get("state")
            digest = str(task.get("hash") or "").lower()
            if (status not in ("missingFiles", "error") or not completion.HASH.fullmatch(digest)
                    or digest in seen or not completion._subscription(db, qb.name, digest)):
                continue
            seen.add(digest)
            row = db.execute("""
                SELECT h.note,h.seasons,h.episodes FROM downloadtask q
                JOIN downloadhistory h ON h.id=q.history_id AND h.downloader=q.downloader
                AND q.download_hash=h.download_hash WHERE q.downloader=? AND q.download_hash=? COLLATE NOCASE
            """, (qb.name, digest)).fetchone()
            if not row:
                continue
            sid = json.loads(row[0])["subscription_download"]["subscription_id"]
            if type(sid) is not int or sid <= 0:
                continue
            missing = status == "missingFiles"
            report["missing" if missing else "error"] += 1
            code = str(row[1] or "") + str(row[2] or "")
            if not re.fullmatch(r"S[0-9]{1,3}E[0-9]{1,4}(?:-E[0-9]{1,4})?", code):
                code = ""
            if len(report["details"]) < 10:
                reason = "下载源文件缺失" if missing else "下载器报错"
                report["details"].append(f"订阅 {sid} {code} · {reason}")
    return report


class _Emby(_Client):
    def __init__(self, db):
        conf = _service(db, "MediaServers", "emby")["config"]
        super().__init__(conf, "/emby/")
        self.headers["X-Emby-Token"] = conf["apikey"]
        self.cache = {}

    def items(self, parent=None):
        if parent not in self.cache:
            if len(self.cache) >= 12:
                raise completion.ReviewLimit("本轮媒体服务查询已达上限")
            params = {"ParentId": parent, "IncludeItemTypes": "Episode"} if parent else {
                "IncludeItemTypes": "Series,Movie"}
            result = self.call("Items", **params, Recursive="true", Fields="Path,ProviderIds",
                               EnableUserData="false", Limit=3000)
            entries = result["Items"]
            if result.get("TotalRecordCount", len(entries)) != len(entries):
                raise ValueError("媒体服务结果不完整")
            self.cache[parent] = entries
        return self.cache[parent]

    def find(self, row, link):
        entries = self.items()
        if row["type"] == "电视剧":
            foreign = row["media_source"] in ("mangguo", "tencentvideo")
            if foreign and row["media_id"]:
                # 平台编号不能与 TMDB 直接比较。仅对已通过来源、文件编号、链接核验的
                # 当前路径，用剧集 NFO 的唯一编号和唯一父目录定位 Emby。
                mid = _nfo(link.parent.parent / "tvshow.nfo", series=True).get("tmdbid")
            elif row["media_source"] == "themoviedb":
                mid = str(row["media_id"])
            else:
                mid = None
            if not re.fullmatch("[1-9][0-9]{0,11}", mid or ""):
                raise ValueError("不支持的媒体标识")
            series = [v for v in entries if v["Type"] == "Series"
                      and str((v.get("ProviderIds") or {}).get("Tmdb")) == mid]
            if foreign or len(series) > 1:
                # 同一剧集分成多个目录时只接受与目标文件严格对应的唯一父目录。
                series = [v for v in series if v.get("Path") == str(link.parent.parent)]
                if len(series) != 1:
                    raise ValueError("多个剧集目录")
            if not series:
                return None
            entries = self.items(series[0]["Id"])
        found = [v for v in entries if v.get("Path") == str(link)]
        if len(found) > 1:
            raise ValueError("多个同路径条目")
        return found[0] if found else None


def _nfo(path, series=False):
    if not path.exists():
        return {}
    if path.resolve(strict=True) != path:
        raise ValueError("NFO 路径异常")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 2 * 1024**2:
            raise ValueError("NFO 文件异常")
        raw = f.read(info.st_size)
    if re.search(br"<!DOCTYPE|<!ENTITY|\x00", raw, re.I):
        raise ValueError("NFO 类型不支持")
    try:
        doc = ET.fromstring(raw.decode("utf8"))
    except ET.ParseError as exc:
        raise ValueError("NFO 格式异常") from exc
    if series:
        ids = {(v.text or "").strip() for v in doc if v.tag == "tmdbid" or
               (v.tag == "uniqueid" and v.get("type", "").lower() == "tmdb")}
        if doc.tag != "tvshow" or len(ids) != 1:
            raise ValueError("剧集 NFO 编号不唯一")
        return {"tmdbid": ids.pop()}
    return {v.tag: (v.text or "").strip() for v in doc
            if v.tag in ("title", "season", "episode", "tmdbid", "plot", "aired")}


def _photo(path):
    for suffix in (".jpg", ".png", "-thumb.jpg", "-thumb.png"):
        photo = path.parent / (path.stem + suffix)
        if photo.is_file() and photo.resolve() == photo and photo.stat().st_size > 0:
            return True
    return False


def _matching_nfo(meta, match):
    return (meta.get("season") == str(int(match["season"]))
            and meta.get("episode") == str(int(match["episode"])))


def _old_hint(link, meta, missing_photo):
    """只提示同目录同集旧资料。旧版同名媒体仍在时不作可复用判断。"""
    from .stagefix import EPISODE_STEM_RE
    match = EPISODE_STEM_RE.fullmatch(link.stem)
    if (not match or int(match["episode"]) != int(match["number"])
            or not _matching_nfo(meta, match) or not meta.get("tmdbid", "").isdigit()):
        return ""
    for i, item in enumerate(link.parent.iterdir()):
        if i >= 800:
            break
        if item.suffix.lower() != ".nfo" or item.stem == link.stem:
            continue
        old = EPISODE_STEM_RE.fullmatch(item.stem)
        if (not old or match["label"] != old["label"]
                or any(item.with_suffix(ext).exists() for ext in (".strm", ".mp4", ".mkv", ".ts"))):
            continue
        other = _nfo(item)
        if not _matching_nfo(other, match) or other.get("tmdbid") != meta["tmdbid"]:
            continue
        if missing_photo and _photo(item):
            return "，同集旧版有候选剧照"
        if not meta.get("plot") and other.get("plot"):
            return "，同集旧版有候选简介"
    return ""


def metadata(link, item):
    if item["Type"] != "Episode":
        return ""
    meta = _nfo(link.with_suffix(".nfo"))
    if not meta:
        return "资料缺 NFO"
    if (meta.get("season") != str(item.get("ParentIndexNumber"))
            or meta.get("episode") != str(item.get("IndexNumber"))):
        return "资料季集待核"
    if meta.get("tmdbid") and meta["tmdbid"] != str((item.get("ProviderIds") or {}).get("Tmdb")):
        return "资料分集编号待核"
    if (not meta.get("title") or not item.get("Name") or
            (item["Name"].strip() in (link.stem, link.name) and meta["title"] != item["Name"])):
        return "资料标题待补"
    missing_photo = not (item.get("ImageTags") or {}).get("Primary") and not _photo(link)
    if missing_photo or not meta.get("plot"):
        hint = _old_hint(link, meta, missing_photo)
        if missing_photo:
            return "资料缺剧照" + hint
        if hint:
            return "资料缺简介" + hint
    return ""


_EP = re.compile(r"(?i)(?<![a-z0-9])S([0-9]{1,3})[ ._-]*E([0-9]{1,4})(?![0-9])")
_NOT_SINGLE = re.compile(
    r"(?i)^[ ._]*(?:(?:[~～+&、至-]|to)[ ._]*E?\d{1,4}(?![0-9p])|E\d|(?:上|中|下)(?:集|篇|部))")
_BONUS = re.compile(r"(?i)(?<![a-z0-9])(?:extras?|specials?|bonus|sample|trailer|part[ ._-]*\d+)"
                    r"(?![a-z0-9])|加[码碼]版|花絮|加更|番外|预告|特别篇|纯享|删减版|第\d+期[上中下]")


def _episode(name):
    """只认单个明确 SxxExx。合集目录里的独立正片用文件名判断。"""
    label = Path(name).name
    hits = list(_EP.finditer(label))
    if len(hits) != 1 or _BONUS.search(label):
        return None
    hit = hits[0]
    if _NOT_SINGLE.search(label[hit.end():]) or len(re.findall(r"(?i)E\d{1,4}(?!\d)", label)) != 1:
        return None
    season, ep = int(hit[1]), int(hit[2])
    return (f"S{season:02d}", f"E{ep:02d}") if season and ep else None


def _plain(row):
    return not any(row[k] for k in ("episode_group", "episode_offset", "episode_part",
                                    "episode_detail", "episode_format"))


def _origin_id(db, torrent, downloader, name, original):
    """缺失回执时必须有当前订阅登记和明确的目标集。有回执时核对其原始身份。"""
    pair = _episode(name)
    if not pair or _BONUS.search(name):
        return None
    season, episode = pair
    if original:
        source = db.execute("""
            SELECT * FROM transferhistory WHERE id=? AND download_hash=? COLLATE NOCASE
              AND downloader=? AND type='电视剧' AND media_source='themoviedb'
              AND seasons=? AND episodes=?
        """, (original["id"], torrent["hash"], downloader, season, episode)).fetchone()
        if not source or not _plain(source) or not completion._matches(source["src"], name):
            return None
        mid = source["media_id"]
    else:
        rows = db.execute("""
            SELECT d.media_id,d.note FROM downloadtask q
              JOIN downloadhistory d ON d.id=q.history_id AND d.downloader=q.downloader
              AND d.download_hash=q.download_hash
            WHERE q.downloader=? AND q.download_hash=? COLLATE NOCASE
              AND d.type='电视剧' AND d.media_source='themoviedb'
              AND d.seasons=? AND coalesce(d.episode_group,'')='' LIMIT 2
        """, (downloader, torrent["hash"], season)).fetchall()
        if len(rows) != 1 or not completion._subscription(db, downloader, torrent["hash"]):
            return None
        mid, note = rows[0]
        selection = json.loads(note)["subscription_download"]
        requested = [selection.get(k) or [] for k in ("initial_episodes", "upgrade_episodes")]
        if not all(isinstance(x, list) and all(type(n) is int and n > 0 for n in x) for x in requested):
            return None
        if int(episode[1:]) not in requested[0] + requested[1]:
            return None
    if re.fullmatch("[1-9][0-9]{0,11}", str(mid)):
        return str(mid), season, episode
    return None


class Verifier:
    def __init__(self, db, path, root):
        self.db = db
        self.root = root
        self.path = path
        self.address = linkreview.configured_address(path, root)
        self.index = self.emby = self.to_id = None
        self.offline = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self.index is not None:
            self.index.close()

    def __call__(self, row, size):
        return self._verify(row, size, False)

    def alternative(self, torrent, downloader, name, original):
        """仅归类为同集另有在库版本，绝不替原任务补写成功，也不以资料文件推断视频存在。"""
        identity = _origin_id(self.db, torrent, downloader, name, original)
        if not identity:
            return None
        rows = self.db.execute("""
            SELECT * FROM transferhistory WHERE type='电视剧' AND media_source='themoviedb'
              AND media_id=? AND seasons=? AND episodes=? AND status=1
            ORDER BY date DESC, id DESC LIMIT 13
        """, identity).fetchall()
        if not rows or len(rows) > 12:
            return None
        row = rows[0]
        if (not _plain(row) or not completion.HASH.fullmatch(row["download_hash"] or "")
                or row["downloader"] != downloader or _BONUS.search(row["src"] or "")
                or row["download_hash"].lower() == torrent["hash"].lower()
                or _episode(row["src"] or "") != identity[1:] or _episode(row["dest"] or "") != identity[1:]):
            return None
        if original and original["status"]:
            prior = next((r for r in rows if r["id"] == original["id"]), None)
            if not prior or not prior["date"] or not row["date"] or row["date"] <= prior["date"]:
                return None
        # 多个不同的现用链接无法唯一归属。以当前索引和链接为准，不能只按行号选版本。
        for other in rows[1:]:
            if other["dest"] == row["dest"]:
                continue
            target = Path(other["dest"] or "")
            if ".." in target.parts or not target.is_relative_to("/最近接收"):
                return None
            old_link = (self.root / target.relative_to("/最近接收")).with_suffix(".strm")
            if old_link == (self.root / Path(row["dest"]).relative_to("/最近接收")).with_suffix(".strm"):
                # 容器格式变化时两个目标名可能共用一条 STRM。旧目标仍有索引则保留歧义。
                if self.index is None:
                    self.index = completion.readonly(self.path.parent / "plugins/P115StrmHelper/plugin.db")
                if not self.index.execute("SELECT 1 FROM files WHERE path=? LIMIT 1", (str(target),)).fetchone():
                    continue
            if old_link.exists():
                return None
        size = (json.loads(row["src_fileitem"] or "{}") or {}).get("size")
        dest = json.loads(row["dest_fileitem"] or "{}") or {}
        if (type(size) is not int or size <= 0 or dest.get("size") != size
                or not re.fullmatch("[1-9][0-9]*", str(dest.get("fileid") or ""))
                or not row["dest_storage"] or dest.get("storage") != row["dest_storage"]):
            return None
        try:
            issue = self._verify(row, size, True)
        except completion.ChangedReceipt:
            return None
        return issue if not issue or issue.startswith("资料") else None

    def _verify(self, row, size, alternate):
        if not self.address or self.offline:
            raise ValueError("无法核对媒体服务或 115 配置")
        target = Path(row["dest"])
        if ".." in target.parts or not linkreview._VIDEO.search(target.name):
            raise ValueError("目标路径异常")
        link = (self.root / target.relative_to("/最近接收")).with_suffix(".strm")
        if self.index is None:
            self.index = completion.readonly(self.path.parent / "plugins/P115StrmHelper/plugin.db")
        matches = self.index.execute("SELECT id,size,pickcode FROM files WHERE path=? LIMIT 2",
                                     (str(target),)).fetchall()
        if len(matches) != 1:
            if (row["media_id"] and row["episodes"] and self.db.execute("""
                SELECT 1 FROM transferhistory WHERE status=1 AND id>? AND media_source=?
                AND media_id=? AND type=? AND seasons=? AND episodes=? AND dest!=? LIMIT 1
            """, (row["id"], row["media_source"], row["media_id"], row["type"],
                  row["seasons"], row["episodes"], row["dest"])).fetchone()):
                raise completion.ChangedReceipt("同集已有其他版本")
            return "115 索引待核"
        fid, indexed_size, code = matches[0]
        receipt = json.loads(row["dest_fileitem"] or "{}")
        if (size != indexed_size or str(fid) != str(receipt.get("fileid"))
                or receipt.get("path") != str(target)):
            # 后续换版不能归咎于原任务，更不能因旧版不存在而建议重下。
            raise completion.ChangedReceipt("索引或回执已变化")
        if not link.is_file():
            return "缺少 STRM"
        token = linkreview._read(link, self.address)[0]
        if token != code:
            if self.to_id is None:
                from .stagefix import make_client
                self.to_id = make_client().to_id
            if int(self.to_id(token)) != int(fid):
                return "STRM 文件编号待核"
        try:
            if self.emby is None:
                self.emby = _Emby(self.db)
            item = self.emby.find(row, link)
        except (OSError, HTTPException):
            self.offline = True
            raise ValueError("Emby 查询不完整") from None
        if item is None:
            return "Emby 暂无对应路径"
        if row["type"] == "电视剧" and row["media_source"] in ("mangguo", "tencentvideo"):
            pair = _episode(target.name)
            if (not pair or pair != (row["seasons"], row["episodes"]) or item.get("Type") != "Episode"
                    or item.get("Path") != str(link) or item.get("ParentIndexNumber") != int(pair[0][1:])
                    or item.get("IndexNumber") != int(pair[1][1:])):
                raise ValueError("平台来源季集待核")
        if alternate and (item.get("Type") != "Episode" or item.get("Path") != str(link)
                          or item.get("ParentIndexNumber") != int(row["seasons"][1:])
                          or item.get("IndexNumber") != int(row["episodes"][1:])):
            return "Emby 季集不一致"
        return metadata(link, item)
