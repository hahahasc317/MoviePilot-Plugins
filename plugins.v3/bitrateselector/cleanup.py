"""码率优选：清理被其他种子替代、长期停滞的订阅下载任务。"""

import json
import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from app.sdk.logging import logger
from app.schemas.types import MediaType

from .constants import *  # noqa: F401,F403  pylint: disable=wildcard-import,unused-wildcard-import


class CleanupMixin:
    """
    同一集已经由别的种子整理入库后，清理仍停在 0% 的旧下载任务。

    典型场景：洗版先选中了一个几乎没人做种的单集种子，迟迟下不动；
    之后另一个种子把同一集洗进了库，旧任务却一直挂在下载器里。
    只删同时满足以下条件的任务：订阅来源、进度为 0、添加超过
    CLEANUP_MIN_AGE_SECONDS、所覆盖的每一集都在该任务添加之后由其他种子入库。
    手动下载、已有进度的任务、无法识别集数的任务一律不动。
    """

    _cleanup_lock = threading.Lock()

    # ---------- 入库记录 ----------

    def _note_transfer_marks(self, data: Any) -> Optional[Tuple[str, List[int]]]:
        """整理成功后记下「媒体:季」的哪些集在何时入库，供清理判断用。"""
        info = getattr(data, "transferinfo", None)
        meta = getattr(data, "meta", None)
        media = getattr(data, "mediainfo", None)
        if info is None or not getattr(info, "success", False) or meta is None or media is None:
            return None
        if getattr(media, "type", None) not in (MediaType.TV, MediaType.TV.value, "电视剧"):
            return None
        # 入库标记会作为删除依据。缺季号时不能默认第一季，集号列表损坏时也不能只记首集。
        season = self._parse_season(getattr(meta, "begin_season", None))
        end_season = getattr(meta, "end_season", None)
        if not season or (end_season is not None and self._parse_season(end_season) != season):
            return None
        raw_episodes = getattr(meta, "episode_list", None)
        if raw_episodes is None or (isinstance(raw_episodes, (list, tuple, set)) and not raw_episodes):
            raw_episodes = getattr(meta, "begin_episode", None)
        episodes = sorted(self._parse_episodes(raw_episodes))
        if not episodes:
            return None
        key = self._transfer_media_key(media, season)
        if not key:
            return None
        now = time.time()
        with self._baseline_lock:
            marks: Dict[str, Dict[str, float]] = self.get_data(TRANSFER_MARKS_KEY) or {}
            entry = marks.setdefault(key, {})
            for episode in episodes:
                entry[str(episode)] = now
            # 只保留最近的入库记录，防止数据无限增长
            for mkey in list(marks):
                marks[mkey] = {
                    ep: ts for ep, ts in marks[mkey].items()
                    if now - float(ts) < TRANSFER_MARKS_TTL_SECONDS
                }
                if not marks[mkey]:
                    marks.pop(mkey)
            self.save_data(TRANSFER_MARKS_KEY, marks)
        return key, episodes

    # ---------- 解析工具 ----------

    @staticmethod
    def _is_zero_progress(raw: Any) -> bool:
        """仅接受下载器明确返回的数值零或零值文本。缺失、异常值均不清理。"""
        if isinstance(raw, str):
            return re.fullmatch(r"0+(?:\.0+)?", raw.strip()) is not None
        return isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw == 0

    @staticmethod
    def _parse_season(raw: Any) -> Optional[int]:
        """解析下载任务的季号：1 / "S01" / [1]；多季或无法解析返回 None。"""
        if isinstance(raw, (list, tuple, set)):
            if len(raw) != 1:
                return None
            raw = next(iter(raw))
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw if raw > 0 else None
        if not isinstance(raw, str):
            return None
        match = re.fullmatch(r"(?:S(?:eason)?\s*)?([0-9]+)", raw.strip(), re.IGNORECASE)
        if not match:
            return None
        try:
            return int(match.group(1)) or None
        except ValueError:
            return None

    @staticmethod
    def _parse_episodes(raw: Any) -> Set[int]:
        """整项解析单集、连续范围及列表。任一项不明确就放弃整个任务。"""
        items = raw if isinstance(raw, (list, tuple, set)) else (raw,)
        result: Set[int] = set()
        for item in items:
            if isinstance(item, int) and not isinstance(item, bool) and item > 0:
                result.add(item)
                continue
            if not isinstance(item, str):
                return set()
            for part in item.split(","):
                match = re.fullmatch(
                    r"(?:EP?\s*)?([0-9]+)(?:\s*[-~～至]\s*(?:EP?\s*)?([0-9]+))?",
                    part.strip(), re.IGNORECASE,
                )
                if not match:
                    return set()
                try:
                    begin = int(match.group(1))
                    stop = int(match.group(2)) if match.group(2) else begin
                except ValueError:
                    return set()
                if begin <= 0 or stop < begin or stop - begin > 500:
                    return set()
                result.update(range(begin, stop + 1))
        return result

    @staticmethod
    def _parse_history_time(raw: Any) -> Optional[float]:
        """把下载历史的时间文本（%Y-%m-%d %H:%M:%S）转成时间戳。"""
        if not raw:
            return None
        try:
            return datetime.strptime(str(raw)[:19], "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            return None

    @staticmethod
    def _is_subscribe_note(note: Any) -> bool:
        """下载历史 note.source 以 Subscribe| 开头才算订阅下载。"""
        payload = note
        if not isinstance(payload, dict):
            try:
                payload = json.loads(str(note or "{}"))
            except (TypeError, ValueError):
                return False
        if not isinstance(payload, dict):
            return False
        return str(payload.get("source") or "").startswith("Subscribe|")

    # ---------- 判定与执行 ----------

    def _plan_superseded(
        self,
        torrents: List[Any],
        histories: Dict[str, Any],
        marks: Dict[str, Dict[str, float]],
        now: float,
    ) -> List[Tuple[Any, str]]:
        """
        找出可清理的下载任务。

        :return: [(下载任务, 说明文字)]
        """
        plan: List[Tuple[Any, str]] = []
        for torrent in torrents or []:
            torrent_hash = str(getattr(torrent, "hash", "") or "")
            if not torrent_hash:
                continue
            if not self._is_zero_progress(getattr(torrent, "progress", None)):
                continue
            media = getattr(torrent, "media", None)
            if media is None:
                continue
            source = getattr(media, "media_source", None)
            source = getattr(source, "value", source)
            media_id = getattr(media, "media_id", None)
            season = self._parse_season(getattr(media, "season", None))
            episodes = self._parse_episodes(getattr(media, "episode", None))
            if not (source and media_id and season and episodes):
                continue
            entry = marks.get(f"{source}:{media_id}:{season}")
            if not isinstance(entry, dict) or not entry:
                continue
            history = histories.get(torrent_hash) or histories.get(torrent_hash.lower())
            if history is None or not self._is_subscribe_note(getattr(history, "note", None)):
                continue
            added = self._parse_history_time(getattr(history, "date", None))
            if added is None or now - added < CLEANUP_MIN_AGE_SECONDS:
                continue
            try:
                replaced = all(added < float(entry.get(str(ep), 0)) <= now for ep in episodes)
            except (TypeError, ValueError, OverflowError):
                continue
            if not replaced:
                continue
            label = (
                f"{getattr(media, 'title', '') or getattr(torrent, 'name', '') or ''} "
                f"S{season:02d}{self._compress_episode_ranges(sorted(episodes))}"
            ).strip()
            plan.append((torrent, label))
        return plan

    def _safe_cleanup_superseded(self) -> Dict[str, Any]:
        """清理入口：异常只记日志，不影响其他功能。"""
        if not (self._enabled and self._wash_enabled and self._cleanup_enabled):
            return {"success": False, "removed": 0}
        if not self._cleanup_lock.acquire(blocking=False):
            return {"success": False, "removed": 0}
        try:
            return self._cleanup_superseded()
        except Exception as err:
            logger.warning(f"码率优选：清理被替代的停滞下载失败：{err}")
            return {"success": False, "removed": 0, "message": str(err)}
        finally:
            self._cleanup_lock.release()

    def _cleanup_superseded(self) -> Dict[str, Any]:
        """查询下载中的任务，删除已被其他种子替代且停在 0% 的订阅任务。"""
        marks = self.get_data(TRANSFER_MARKS_KEY) or {}
        if not marks:
            return {"success": True, "removed": 0}
        from app.chain.download import DownloadChain  # pylint: disable=import-outside-toplevel
        from app.db.oper.downloadhistory import (  # pylint: disable=import-outside-toplevel
            DownloadHistoryOper,
        )

        chain = DownloadChain()
        torrents = chain.downloading(None) or []
        stalled = [
            t for t in torrents
            if getattr(t, "hash", None) and self._is_zero_progress(getattr(t, "progress", None))
        ]
        if not stalled:
            return {"success": True, "removed": 0}
        histories = DownloadHistoryOper().get_by_hashes([str(t.hash) for t in stalled]) or {}
        plan = self._plan_superseded(stalled, histories, marks, time.time())
        removed: List[str] = []
        for torrent, label in plan:
            if chain.remove_downloading(str(torrent.hash), getattr(torrent, "downloader", None)):
                removed.append(label)
                logger.info(
                    f"码率优选：{label} 已由其他种子入库，删除停在 0% 的旧下载任务"
                    f"（{(getattr(torrent, 'title', '') or '')[:60]}）"
                )
            else:
                logger.warning(f"码率优选：删除停滞下载任务失败（{label}）")
        if removed and self._notify:
            self.post_message(
                mtype=None,
                title="码率优选",
                text="以下集已由其他种子入库，已删除停在 0% 的旧下载任务：\n"
                + "\n".join(f"· {line}" for line in removed),
            )
        return {"success": True, "removed": len(removed)}
