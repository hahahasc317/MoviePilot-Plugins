"""按 TMDB 剧集编号和季号补充非正片判定。分期对照始终只作提示。"""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from pathlib import Path
import re
import sqlite3
from typing import NamedTuple


_VARIANTS = {
    "extra": re.compile(r"(?<![A-Za-z0-9])extra(?![A-Za-z0-9])|加[码碼]版", re.I),
    "kids": re.compile(r"萌娃(?:版|[当當]家)"),
    "vip": re.compile(r"[会會][员員][专專]享版"),
}
_SEASON = re.compile(r"(?<![A-Z0-9])S(\d{1,3})(?!\d)", re.I)
_EPISODE = re.compile(r"(?:S\d{1,3}[. _-]*|(?<![A-Z0-9]))E(?:P)?(\d{1,4})(?!\d)", re.I)
_PACK = re.compile(
    r"合集|合[辑輯]|[打整]包|全[集季]|全\s*\d+\s*[集期]|\b(?:complete|pack)\b"
    r"|E\d{1,4}(?:[. _]*E|\s*[-~～至+、&]\s*E?)\d{1,4}(?![\dpP])"
    r"|S\d{1,3}\s*[-~～至+、&]\s*S?\d{1,3}(?!\d)"
    r"|第?\d{1,4}[-~～至、]\d{1,4}[集期]|上[中、和]?下|[上中下][+、&][中下]",
    re.I,
)
_MIXED = re.compile(
    r"(?:正片|完整版|[主正]集|\bmain(?:[._ -]feature)?)[\s.\[\]【】（）《》_-]*(?:[+＋&＆/、和与與含及]|附[赠贈带帶])|"
    r"(?:[+＋&＆/、和与與及])[\s.\[\]【】（）《》_-]*(?:正片|完整版|main\b)|"
    r"(?:不[含带帶]|不包含|没有|沒有|無|无|非|去除|\bwithout|\bno)[\s.:：_【（\[-]*"
    r"(?:extra|加[码碼]版|萌娃|[会會][员員])|"
    r"(?<![a-z0-9])extra[ ._-]+(?:sub(?:title)?s?|audio|字幕|音轨|音軌)(?![a-z0-9])",
    re.I,
)
_LINK = re.compile(r"https?://\S+|<[^<>]{1,512}>", re.I)
_PERIOD = re.compile(r"第\s*([0-9]{1,3})\s*期\s*[（(【\[]?\s*([上中下])(?![\u3400-\u9fff])")
_ID = re.compile(r"[1-9][0-9]{0,11}")


class Rule(NamedTuple):
    mode: str
    variants: tuple[str, ...]


def rules(raw):
    """忽略无效行。重复配置同一季时整季停用新规则，避免覆盖。"""
    result, invalid, seen = {}, [], {}
    for line, content in enumerate(str(raw or "").splitlines(), 1):
        if not content.strip():
            continue
        fields = content.lower().split()
        if (len(fields) != 4 or not _ID.fullmatch(fields[0])
                or not re.fullmatch(r"[1-9][0-9]{0,2}", fields[1])):
            invalid.append(line)
            continue
        key = fields[0], int(fields[1])
        if key in seen:
            invalid.extend([seen[key], line])
            result.pop(key, None)
            continue
        seen[key] = line
        variants = tuple(fields[3].replace("，", ",").split(","))
        if fields[2] not in ("audit", "filter") or not all(v in _VARIANTS for v in variants):
            invalid.append(line)
            continue
        result[key] = Rule(fields[2], variants)
    return result, sorted(set(invalid))


def _single(begin, end, numbers, listed):
    values = {int(v) for v in numbers}
    if listed and (not isinstance(listed, (list, tuple, set, frozenset, range)) or len(listed) != 1):
        return None
    for v in (begin, end, *(listed or [])):
        if v not in (None, ""):
            if not re.fullmatch("[0-9]{1,4}", str(v)):
                return None
            values.add(int(v))
    if len(values) == 1 and 0 not in values:
        return values.pop()
    return None


def single_episode(media, meta, text):
    """仅确认身份和季集明确的单集，描述或元数据中的矛盾信息直接放行。"""
    source = getattr(media, "media_source", None)
    source = str(getattr(source, "value", source) or "").lower()
    if source and source not in ("tmdb", "themoviedb"):
        return None
    ids = [getattr(media, "tmdb_id", None)]
    if source:
        ids.append(getattr(media, "media_id", None))
    ids = {str(v).strip() for v in ids if v not in (None, "", 0, "0")}
    if len(ids) != 1 or len(text) > 4096 or _PACK.search(text) or getattr(meta, "episode_group", None):
        return None
    mid = ids.pop()
    season = _single(getattr(meta, "begin_season", None), getattr(meta, "end_season", None),
                     _SEASON.findall(text), getattr(meta, "season_list", None))
    episode = _single(getattr(meta, "begin_episode", None), getattr(meta, "end_episode", None),
                      _EPISODE.findall(text), getattr(meta, "episode_list", None))
    if not (_ID.fullmatch(mid) and season and episode):
        return None
    return mid, season, episode


def labels(text):
    """链接参数和 HTML 属性不参与分季规则。"""
    return _LINK.sub(" ", text) if len(text) <= 4096 else ""


def variant(text, rule):
    """只接受内置标记。明确的混包、负向描述由旧规则及单文件判定接管。"""
    if not rule or _MIXED.search(text) or _PACK.search(text):
        return None
    for name in rule.variants:
        match = _VARIANTS[name].search(text)
        if match:
            return name
    return None


def period(text):
    marks = {(int(n), part) for n, part in _PERIOD.findall(text[:4096])}
    if len(marks) == 1:
        n, part = marks.pop()
        if n > 0:
            return f"第{n}期{part}"
    return None


def history(path=Path("/config/user.db")):
    """仅打开详情时读取最近成功整理的单集记录。输出中不含文件名和路径。"""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        order = ("date DESC,id DESC" if any(row[1] == "date" for row in db.execute(
            "PRAGMA table_info(transferhistory)")) else "id DESC")
        rows = db.execute("""
            SELECT media_id, seasons, episodes, src, dest FROM transferhistory
            WHERE media_source='themoviedb' AND type='电视剧' AND status=1
              AND COALESCE(episode_group,'')=''
            ORDER BY """ + order + " LIMIT 1000").fetchall()
    facts, seen = set(), set()
    for mid, seasons, episodes, src, dest in rows:
        s = re.fullmatch(r"S(\d{1,3})", seasons or "")
        e = re.fullmatch(r"E(\d{1,4})", episodes or "")
        if not (_ID.fullmatch(str(mid)) and s and e and int(s[1]) and int(e[1])):
            continue
        key = (str(mid), int(s[1]), int(e[1]))
        if key in seen:
            continue
        seen.add(key)
        for name in (src, dest):
            mark = period(Path(name or "").name)
            if mark:
                facts.add((*key, mark))
    return facts


def recent_variants(config, path=Path("/config/user.db")):
    """只看分季规则范围内最新的单集成功回执。历史命中仅供复核，不写回订阅。"""
    if not config:
        return []
    if not path.is_file() or path.resolve() != path:
        raise ValueError("整理历史路径不可用")
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=0.2)) as db:
        rows = db.execute("""
            SELECT media_id,seasons,episodes,src,category,episode_group,episode_part,episode_offset,
                   episode_format,episode_detail
            FROM transferhistory WHERE media_source='themoviedb' AND type='电视剧' AND status=1
            ORDER BY date DESC,id DESC LIMIT 1000
        """).fetchall()
    result, seen = [], set()
    for mid, season, episode, src, category, *custom in rows:
        s = re.fullmatch(r"S([0-9]{1,3})", season or "")
        e = re.fullmatch(r"E([0-9]{1,4})", episode or "")
        if not s or not e or not int(e[1]):
            continue
        key = str(mid), int(s[1])
        entry = (*key, int(e[1]))
        if key not in config or entry in seen:
            continue
        seen.add(entry)
        if any(custom) or "综艺" not in (category or ""):
            continue
        name = Path(src or "").name
        if (len(name) > 1024 or _PACK.search(name)
                or _single(None, None, _SEASON.findall(name), None) != key[1]
                or _single(None, None, _EPISODE.findall(name), None) != entry[2]):
            continue
        marker = variant(name, config[key])
        if marker:
            result.append(f"TMDB {key[0]} S{key[1]:02d}E{entry[2]:02d} · {marker}")
    return result


def conflicts(facts):
    """只报告同一季同集多分期或同一分期多集，不根据期号推算集号。"""
    by_ep, by_part = defaultdict(set), defaultdict(set)
    for mid, season, ep, mark in facts:
        by_ep[mid, season, ep].add(mark)
        by_part[mid, season, mark].add(ep)
    result = []
    for (mid, season, ep), labels in sorted(by_ep.items()):
        if len(labels) > 1:
            result.append(f"TMDB {mid} S{season:02d}E{ep:02d} 对应 " + "、".join(sorted(labels)))
    for (mid, season, mark), eps in sorted(by_part.items()):
        if len(eps) > 1:
            result.append(f"TMDB {mid} S{season:02d} {mark} 对应 " +
                          "、".join(f"E{x:02d}" for x in sorted(eps)))
    return result
