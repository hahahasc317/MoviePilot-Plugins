"""只依据剧集级 NFO 的显式 TMDB 编号跨目录关联，同名和年份仅用于单目录回退。"""

from collections import defaultdict
from pathlib import Path
import re
import stat
from typing import Any, Dict, Iterable, Optional, Tuple
from xml.etree import ElementTree as ET


_ID = re.compile(r"[1-9][0-9]{0,11}")
_EPISODES = re.compile(r"S([0-9]{1,3})E([0-9]{1,5})(?:-?E([0-9]{1,5}))?(?![0-9])", re.I)
_NFO_LIMIT = 2 * 1024 * 1024


def catalog_id(item: Any) -> Optional[str]:
    """None 表示无 TMDB 编号，空字符串表示 TMDB 编号异常，不允许再按名称匹配。"""
    raw = getattr(item, "media_source", None)
    source = str(getattr(raw, "value", raw) or "").casefold()
    if source and source not in ("themoviedb", "tmdb"):
        return None
    values = [getattr(item, "tmdb_id", None)]
    if source:
        values.append(getattr(item, "media_id", None))
    ids = {str(v).strip() for v in values if v not in (None, "", 0, "0")}
    if len(ids) == 1:
        value = ids.pop()
        if _ID.fullmatch(value):
            return value
    return "" if ids else None


def tmdb_id(item: Any) -> Optional[str]:
    return catalog_id(item) or None


def show_id(folder: Path) -> Optional[str]:
    """None 表示无编号，空字符串表示冲突、无权读取或不可信的 NFO。"""
    path = folder / "tvshow.nfo"
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return ""
    if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= _NFO_LIMIT:
        return ""
    try:
        with path.open("rb") as f:
            data = f.read(_NFO_LIMIT + 1)
        if len(data) != st.st_size or b"\x00" in data or re.search(br"<!\s*(?:DOCTYPE|ENTITY)", data, re.I):
            return ""
        node = ET.fromstring(data)
    except (OSError, ET.ParseError, LookupError, ValueError):
        return ""
    if node.tag.lower() != "tvshow":
        return ""
    ids = {(child.text or "").strip() for child in node
           if child.tag.lower() == "tmdbid" or
           (child.tag.lower() == "uniqueid" and child.get("type", "").lower() == "tmdb")}
    if not ids:
        return None
    return next(iter(ids)) if len(ids) == 1 and all(_ID.fullmatch(i) for i in ids) else ""


def episode_range(name: str, season: int) -> range:
    """仅认同季的有限集号区间，不把错误季号或异常跨度记作已入库。"""
    matches = list(_EPISODES.finditer(name))
    if len(matches) != 1:
        return range(0)
    match = matches[0]
    if int(match[1]) != int(season) or re.match(r"(?i)(?:-?E[0-9]|-[0-9]{1,5}(?![0-9pP]))", name[match.end():]):
        return range(0)
    start, end = int(match[2]), int(match[3] or match[2])
    if start < 1 or not 0 <= end - start < 1000:
        return range(0)
    return range(start, end + 1)


class ShowIndex:
    def __init__(self, folders: Iterable[Path]):
        self.ids: Dict[Path, Optional[str]] = {}
        grouped = defaultdict(list)
        for folder in folders:
            if re.fullmatch(r"season\s*\d+", folder.name, re.I):
                continue
            value = show_id(folder)
            self.ids[folder] = value
            if value:
                grouped[value].append(folder)
        self.aliases: Dict[str, Tuple[Path, ...]] = {key: tuple(sorted(dirs)) for key, dirs in grouped.items()}

    def named(self, name: str, year: Any) -> Optional[Path]:
        """同名不同年、仅片名包含和多份无编号目录不作推断。"""
        if not name:
            return None
        wanted = re.sub(r"\s+", "", name)
        matches = []
        for folder, identity in self.ids.items():
            if identity == "":
                continue
            label = re.sub(r"\s+", "", folder.name)
            base = re.sub(r"\([0-9]{4}\)$", "", label)
            if (wanted == base and (not year or label == f"{wanted}({year})")) or (
                wanted == label and (not year or label.endswith(f"({year})"))
            ):
                matches.append(folder)
        return matches[0] if len(matches) == 1 else None
