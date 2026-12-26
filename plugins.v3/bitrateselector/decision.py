"""订阅候选诊断。仅记录数字和预定义原因，不保存原始标题、链接或访问参数。"""

from collections import deque
import re
import threading
import time

from app.sdk.logging import logger

from .catalog import tmdb_id
from .constants import TITLE_EP_TOTAL_RE


def _positive(value):
    text = str(value or "")
    return int(text) if re.fullmatch(r"[1-9][0-9]{0,11}", text) else 0


def _names(value):
    if not isinstance(value, (list, tuple, set)):
        return set()
    return {str((v.get("name") if isinstance(v, dict) else v) or "").strip().casefold()
            for v in value} - {""}


def identity_alerts(sub, ctx):
    """只报告明确的编号/类别冲突，或至少两条互相支持的弱信号。绝不参与选种。"""
    media, torrent = ctx.media_info, ctx.torrent_info
    expected, resolved = tmdb_id(sub), tmdb_id(media)
    strong, weak = [], []
    if expected and resolved and expected != resolved:
        strong.append("TMDB 编号冲突")
    title = (getattr(torrent, "title", "") or "")[:512]
    desc = (getattr(torrent, "description", "") or "")[:2048]
    text = title + "\n" + desc
    genre_ids = getattr(media, "genre_ids", None) or []
    tags = getattr(media, "genres", None)
    animation = (isinstance(genre_ids, (list, tuple, set)) and any(str(n) == "16" for n in genre_ids))
    animation = animation or bool(_names(tags) & {"动画", "動畫", "animation"})
    if animation and re.search(r"真人(?:版|剧|劇)|\blive[ .-]action\b", title, re.I):
        strong.append("动画与真人版冲突")
    if animation and re.search(r"电视剧版|電視劇版|主演\s*[:：]", text):
        weak.append("动画出现真人剧标识")
    # 续季的发布年份可以与剧集首播年不同。
    year = _positive(getattr(sub, "year", None))
    years = {int(v) for v in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", title)}
    if (getattr(sub, "season", None) == 1 and year and len(years) == 1
            and abs(next(iter(years)) - year) > 1):
        weak.append("首播年不符")
    count = _positive(getattr(sub, "total_episode", None))
    totals = {int(v) for v in TITLE_EP_TOTAL_RE.findall(title)}
    if count and len(totals) == 1 and next(iter(totals)) > count:
        weak.append("标注全集数超出订阅")
    actors = _names(getattr(media, "actors", None))
    cast = re.search(r"主演\s*[:：]\s*([^\n|:：]{2,128})", desc)
    if cast and actors:
        named = _names(re.split(r"[/、,，]", cast[1]))
        if len(actors) >= 2 and len(named) >= 2 and named.isdisjoint(actors):
            weak.append("主演不符")
    original = str(getattr(media, "original_title", "") or "").strip().casefold()
    english = re.search(r"(?:英文名|英文片名)\s*[:：]\s*([a-z][a-z \-']{3,80})(?=\n|$|[|/])", desc, re.I)
    if (english and re.fullmatch(r"[a-z][a-z \-']{3,80}", original)
            and english[1].strip().casefold() != original):
        weak.append("英文片名不符")
    return strong + weak if strong or len(weak) >= 2 else []


def describe(episodes, selected, pending, repeated, floors, seeders, values, sources,
             candidate, source, margin):
    """给出分集判定。按结果归类，每类至少有一个可核对的集号和基线。"""
    groups = {}
    for ep in sorted(episodes):
        if ep in repeated:
            result = "重复，跳过"
        elif ep in pending:
            result = "按缺集放行"
        elif ep in selected:
            result = "达到提升要求"
        elif ep in floors:
            result = "未超过已提交估算"
        elif ep in seeders:
            result = "做种数不足"
        elif values.get(str(ep)) is None:
            result = "已记录但无基线"
        else:
            result = "未达到提升要求"
        groups.setdefault(result, []).append(ep)
    lines = []
    for result, numbers in groups.items():
        ep = numbers[0]
        line = f"E{ep:02d}" + (f" 等 {len(numbers)} 集" if len(numbers) > 1 else "")
        base = float(values.get(str(ep)) or 0)
        if base > 0 and ep not in pending:
            threshold = margin if source == str(sources.get(str(ep), "measured")) else margin * 2
            line += (f"（E{ep:02d} 基线 {base:.2f} Mbps，变化 {candidate / base - 1:+.1%}，"
                     f"要求超过 {threshold:.0%}）")
        lines.append(f"{line} {result}")
    return f"候选 {candidate:.2f} Mbps。" + "。".join(lines)


class Decisions:
    """每个插件实例的短期记录。相同结论五分钟内合并，避免反复刷日志。"""

    def __init__(self):
        self._recent = deque(maxlen=256)
        self._important = deque(maxlen=16)
        self._routine = {}
        self._merged = 0
        self._submissions = 0
        self._lock = threading.Lock()

    def record(self, sub, message, routine=False):
        sid = _positive(getattr(sub, "id", None))
        season = _positive(getattr(sub, "season", None))
        line = f"订阅 {sid} S{season:02d} {message}"
        now = time.monotonic()
        with self._lock:
            while self._recent and now - self._recent[0][0] >= 300:
                self._recent.popleft()
            if any(item[1] == line for item in self._recent):
                return
            self._recent.append((now, line))
            if message.startswith(("疑似同名", "提交复核")):
                self._important.append((time.strftime("%m-%d %H:%M"), line))
                self._submissions += int(message.startswith("提交复核"))
            if routine:
                # 普通未达标候选仍保留详细页，仅将同一订阅一刻钟内的日志合并。
                key = (sid, season)
                if key in self._routine and now - self._routine[key] < 900:
                    self._merged += 1
                    return
                if len(self._routine) >= 512:
                    self._routine.clear()
                self._routine[key] = now
        logger.info("码率优选：判定记录 " + line)

    def page(self):
        with self._lock:
            return [row[1] for row in list(self._recent)[-10:][::-1]]

    def digest(self):
        with self._lock:
            lines = [f"本次加载后合并普通日志 {self._merged} 条，提交复核记录 {self._submissions} 条。"]
            lines.extend(f"{stamp}　{line}" for stamp, line in reversed(self._important))
        return "\n".join(lines)
