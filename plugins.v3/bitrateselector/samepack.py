"""整季平均码率高于单集实测时，核对同一订阅是否已经入库了这份资源。"""

from contextlib import closing
import json
import math
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit

from .catalog import episode_range, show_id, tmdb_id
from .constants import TITLE_EP_TOTAL_RE, TRANSFER_MIN_VIDEO_BYTES, VIDEO_EXTS
from .recovery import _overlap, _season_overlap, readonly

_CONFIG = Path("/config")
_REMOTE = Path("/最近接收")
_DETAIL = re.compile(r"https?://[a-z0-9.-]+(?::[0-9]{1,5})?/details\.php\?id=[1-9][0-9]{0,17}$", re.I)
_SIZE = re.compile(r"(?<![\d.])([0-9]{1,5}\.[0-9]{2})\s*Gi?B\b", re.I)


def _candidate(sub, ctx):
    """只处理带固定站点详情编号、整季集数和体积的 RSS 条目。"""
    torrent = ctx.torrent_info
    title = getattr(torrent, "title", "") or ""
    desc = getattr(torrent, "description", "") or ""
    site = getattr(torrent, "site_name", "") or ""
    if (not site or not title or not desc.startswith(title) or len(desc) > 4096
            or not isinstance(sub.id, int) or sub.id <= 0):
        return None
    link = _DETAIL.search(desc)
    sizes = _SIZE.findall(title)
    totals = TITLE_EP_TOTAL_RE.findall(title)
    if not link or len(sizes) != 1 or len(totals) != 1 or int(totals[0]) < 2:
        return None
    size = float(torrent.size) / 1024 ** 3
    if not math.isfinite(size) or size <= 0 or abs(size - float(sizes[0])) > 0.01:
        return None
    page = getattr(torrent, "page_url", None)
    detail = urlsplit(link.group())
    if page and page != link.group():
        return None
    download = urlsplit(getattr(torrent, "enclosure", "") or "")
    ids = parse_qs(download.query, keep_blank_values=True, max_num_fields=64).get("id")
    if ids is not None and ids != [detail.query[3:]]:
        return None
    mid = tmdb_id(sub)
    season = int(sub.season)
    if (not mid or tmdb_id(ctx.media_info) != mid or season < 1
            or getattr(sub, "episode_group", None) or getattr(sub, "best_version_full", False)
            or int(ctx.meta_info.begin_season) != season
            or int(getattr(ctx.meta_info, "end_season", None) or season) != season):
        return None
    return mid, season, site, title, desc, detail, getattr(torrent, "site", None), getattr(torrent, "info_hash", None)


def _history(db, sub, identity):
    mid, season, site, title, desc, detail, sid, info_hash = identity
    stations = list(db.execute("SELECT id, url FROM site WHERE name=? AND is_active=1 LIMIT 2", (site,)))
    if len(stations) != 1 or (sid is not None and str(sid) != str(stations[0]["id"])):
        return None
    origin = urlsplit(stations[0]["url"])
    if (origin.scheme, origin.netloc) != (detail.scheme, detail.netloc):
        return None
    rows = db.execute("""
        SELECT d.download_hash, d.downloader, d.note
        FROM downloadhistory d
        WHERE d.media_source='themoviedb' AND d.media_id=? AND d.type='电视剧'
          AND d.seasons=? AND d.torrent_site=? AND d.torrent_name=? AND d.torrent_description=?
          AND COALESCE(d.episode_group,'')=''
        ORDER BY d.id DESC LIMIT 65
    """, (mid, f"S{season:02d}", site, title, desc)).fetchall()
    if not rows or len(rows) > 64 or len({(r[0], r[1]) for r in rows}) != 1:
        return None
    digest, downloader, note = rows[0]
    if not downloader or not re.fullmatch("[0-9a-fA-F]{40}", digest or ""):
        return None
    if info_hash and str(info_hash).lower() != digest.lower():
        return None
    recorded = json.loads(note)["subscription_download"]
    if recorded.get("subscription_id") != sub.id or recorded.get("best_version_full"):
        return None
    return digest, downloader


def _present(index, root, row, mid, season, ep):
    target = Path(row["dest"])
    if (".." in target.parts or target.suffix.lower() not in VIDEO_EXTS
            or episode_range(target.name, season) != range(ep, ep + 1)):
        return False
    link = (root / target.relative_to(_REMOTE)).with_suffix(".strm")
    if (link.resolve(strict=True) != link or not link.is_file() or not 0 < link.stat().st_size <= 4096
            or show_id(link.parent.parent) != mid):
        return False
    src, dest = json.loads(row["src_fileitem"]), json.loads(row["dest_fileitem"])
    if (dest["path"] != str(target) or dest["storage"] != row["dest_storage"]
            or src["size"] != dest["size"] or dest["size"] < TRANSFER_MIN_VIDEO_BYTES):
        return False
    files = index.execute("SELECT id, size, pickcode FROM files WHERE path=? LIMIT 2",
                          (str(target),)).fetchall()
    if len(files) != 1:
        return False
    fid, size, code = files[0]
    if (str(fid) != str(dest["fileid"]) or size != dest["size"] or not str(fid).isdigit()
            or not re.fullmatch("[a-zA-Z0-9]{17}", code or "") or code != dest["pickcode"]):
        return False
    url = urlsplit(link.read_text("utf-8").strip())
    return (url.scheme in ("http", "https") and bool(url.hostname) and not url.fragment
            and url.path == "/api/v1/plugin/P115StrmHelper/redirect_url" and url.query == "pickcode=" + code)


def already_imported(sub, context, episodes, library_root):
    """只从可洗集移除有同源入库凭据的集。无网络调用，无持久化写入。"""
    if not episodes:
        return set()
    try:
        identity = _candidate(sub, context)
        if not identity:
            return set()
        mid, season = identity[:2]
        root = Path(library_root)
        if not root.is_absolute():
            return set()
        with closing(readonly(_CONFIG / "user.db")) as db:
            db.execute("PRAGMA busy_timeout=80")
            original = _history(db, sub, identity)
            if not original:
                return set()
            rows = db.execute("""
                SELECT seasons, episodes, download_hash, downloader, episode_group, dest,
                       dest_storage, src_fileitem, dest_fileitem
                FROM transferhistory
                WHERE media_source='themoviedb' AND media_id=? AND type='电视剧' AND status=1
                ORDER BY id DESC LIMIT 256
            """, (mid,)).fetchall()
        with closing(readonly(_CONFIG / "plugins/P115StrmHelper/plugin.db")) as index:
            index.execute("PRAGMA busy_timeout=80")
            found = set()
            for ep in episodes:
                # 同集后续换过版，或新记录的范围不明确，不能拿旧版记录判断当前文件。
                row = next((r for r in rows if _season_overlap(r["seasons"], season)
                            and _overlap(r["episodes"], ep)), None)
                if (not row or row["episode_group"] or row["seasons"] != f"S{season:02d}"
                        or row["episodes"] != f"E{ep:02d}"
                        or (row["download_hash"], row["downloader"]) != original):
                    continue
                try:
                    if _present(index, root, row, mid, season, ep):
                        found.add(ep)
                except (OSError, KeyError, TypeError, ValueError, AttributeError, RuntimeError):
                    # 单集换版或文件不可读，不影响同包的其他集。
                    continue
            return found
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, AttributeError, OverflowError, RuntimeError):
        return set()
