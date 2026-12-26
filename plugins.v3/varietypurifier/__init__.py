import json
import sqlite3
import threading
import time
import os
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.plugins import _PluginBase
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.schemas.types import ChainEventType, EventType, MediaType

from . import purifier, seasons
from .purifier import DEFAULT_KEYWORDS, decide, is_subscribe_source, match_keyword

DATA_SOURCES_KEY = "torrent_sources"
DATA_BLOCKS_KEY = "recent_blocks"
SOURCE_TTL_DAYS = 30
NOTIFY_DEBOUNCE_SECONDS = 30
BLOCKS_CAP = 50
# 下载历史来源查询结果的缓存时长（秒），避免整理时每个文件都查一次数据库
HISTORY_LOOKUP_TTL = 600
HISTORY_CACHE_CAP = 1024
HistoryCache = Dict[str, Tuple[float, Optional[bool]]]
# 选种阶段处理优先级：须早于码率优选（默认 10），先剔除非正片候选再比码率，
# 否则高码的加更包可能先把同集干净的正片版本淘汰掉
SELECTION_PRIORITY = 5


class VarietyPurifier(_PluginBase):
    """综艺正片净化：整理阶段拦截自动下载综艺中的加更/花絮等非正片文件，手动下载放行。"""

    plugin_name = "综艺正片净化"
    plugin_desc = (
        "自动下载的综艺拦截非正片：下载准入时整包拒收命中加更/花絮/纯享等标记的种子（手动放行），"
        "整理入库时逐文件拦截漏网的非正片及 Part 半集，防止占号污染媒体库；"
        "被拦文件保留在下载目录不影响做种。"
    )
    plugin_icon = ""
    plugin_version = "1.5.0"
    plugin_author = "hahahasc317"
    plugin_config_prefix = "varietypurifier_"
    plugin_order = 16
    auth_level = 1

    _enabled = False
    _scope_variety_only = True
    _block_parts = True
    _block_special_ep = True
    _notify = True
    _exempt_manual = True
    _block_download = True
    _keywords: Tuple[str, ...] = DEFAULT_KEYWORDS
    _season_rules = {}
    _invalid_lines = []
    _segment_review = False
    _observations = {}
    _segments = {}

    _torrent_sources: Dict[str, Dict[str, Any]] = {}
    _notify_buffer: List[str] = []
    _notify_timer: Optional[threading.Timer] = None
    _notify_lock = threading.Lock()
    _source_lock = threading.RLock()
    _history_cache: HistoryCache = {}

    def _check_local_shadow(self) -> List[str]:
        """
        检查本地插件目录中是否存在本插件的同名副本。

        MoviePilot 会优先加载本地副本，插件市场的更新因此不生效（安装提示成功但仍运行旧版）。
        发现副本时按路径去重通知一次，返回发现的路径列表。
        """
        roots: List[str] = []
        try:
            from app.core.config import settings  # pylint: disable=import-outside-toplevel

            raw = getattr(settings, "PLUGIN_LOCAL_REPO_PATHS", "") or ""
            roots = [part.strip() for part in str(raw).replace(";", ",").split(",") if part.strip()]
        except Exception:
            roots = []
        if not roots:
            roots = ["/config/local-plugins"]
        plugin_dir = self.__class__.__name__.lower()
        found: List[str] = []
        for root in roots:
            for sub in ("", "plugins.v3", "plugins.v2", "plugins"):
                candidate = os.path.join(root, sub, plugin_dir) if sub else os.path.join(root, plugin_dir)
                if os.path.isdir(candidate):
                    found.append(candidate)
        if not found:
            return []
        signature = "|".join(sorted(found))
        try:
            if self.get_data("local_shadow_alert") != signature:
                self.save_data("local_shadow_alert", signature)
                self.post_message(
                    mtype=None,
                    title=f"{self.plugin_name}：发现本地副本",
                    text=(
                        "本地插件目录中有本插件的同名副本，MoviePilot 会优先加载它，"
                        "插件市场的更新可能不会生效：\n" + "\n".join(found)
                        + "\n如非有意保留，请移走该目录后重新安装插件。"
                    ),
                )
        except Exception as err:
            logger.warning(f"{self.plugin_name}：本地副本告警发送失败：{err}")
        logger.warning(f"{self.plugin_name}：本地插件目录存在同名副本 {found}，可能覆盖插件市场版本")
        return found

    def init_plugin(self, config: dict = None) -> None:
        """根据插件配置初始化运行状态，并回填近期下载来源。"""
        try:
            self._check_local_shadow()
        except Exception as err:
            logger.warning(f"{self.plugin_name}：本地副本检查失败：{err}")
        self._notify_buffer = []
        if self._notify_timer is not None:
            self._notify_timer.cancel()
            self._notify_timer = None
        self._enabled = False
        self._season_rules, self._invalid_lines = seasons.rules((config or {}).get("season_rules"))
        self._segment_review = bool((config or {}).get("segment_review", False))
        with self._source_lock:
            self._observations = {}
            self._segments = {}
        if self._invalid_lines:
            logger.warning(f"综艺正片净化：分季规则无效或重复，已忽略行号 {self._invalid_lines}")
        if not config:
            with self._source_lock:
                self._history_cache = {}
            return
        self._enabled = bool(config.get("enabled") or False)
        self._scope_variety_only = bool(config.get("scope_variety_only", True))
        self._block_parts = bool(config.get("block_parts", True))
        self._block_special_ep = bool(config.get("block_special_ep", True))
        self._notify = bool(config.get("notify", True))
        self._exempt_manual = bool(config.get("exempt_manual", True))
        self._block_download = bool(config.get("block_download", True))
        raw_keywords = str(config.get("keywords") or "").strip()
        if raw_keywords:
            self._keywords = tuple(
                kw.strip() for kw in re_split_keywords(raw_keywords) if kw.strip()
            )
        else:
            self._keywords = DEFAULT_KEYWORDS
        with self._source_lock:
            self._history_cache = {}
            self._torrent_sources = self.get_data(DATA_SOURCES_KEY) or {}
            self._prune_sources()
            if self._enabled:
                self._seed_sources_from_history()
        logger.info(
            f"综艺正片净化：已{'启用' if self._enabled else '停用'}，"
            f"仅综艺={self._scope_variety_only}，拦Part={self._block_parts}，"
            f"拦E00={self._block_special_ep}，下载准入拦截={self._block_download}，"
            f"手动放行={self._exempt_manual}，"
            f"关键词 {len(self._keywords)} 个，来源映射 {len(self._torrent_sources)} 条，"
            f"分季规则 {len(self._season_rules)} 条，分期核对={self._segment_review}"
        )

    def get_state(self) -> bool:
        """获取插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 列表。"""
        return []

    def get_form(self) -> Tuple[Optional[List[dict]], Dict[str, Any]]:
        """返回插件配置表单与默认配置。"""
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "enabled", "label": "启用插件"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "scope_variety_only",
                                            "label": "仅作用于综艺分类（关闭则全部电视剧生效）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "exempt_manual",
                                            "label": "手动下载放行（仅拦截订阅来源）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "block_parts",
                                            "label": "拦截 Part 分半文件（QHstudIo/PTerWEB 等）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "block_download",
                                            "label": "下载准入拦截：订阅种子命中非正片标记整包拒收（手动放行）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "block_special_ep",
                                            "label": "拦截 E00 特殊集号",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "notify", "label": "拦截时发送通知"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "keywords",
                                            "label": "拦截关键词（逗号或换行分隔，命中文件名即拦）",
                                            "rows": 3,
                                            "placeholder": "，".join(DEFAULT_KEYWORDS[:8]) + "…",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {"component": "VTextarea", "props": {
                                        "model": "season_rules", "label": "分季补充规则（每行一季，留空关闭）",
                                        "rows": 3, "placeholder": "123456 1 audit extra,kids",
                                    }},
                                    {"component": "VAlert", "props": {
                                        "type": "info",
                                        "text": "依次填写 TMDB 剧集编号、季号、模式、标记列表，用空格分隔。"
                                                "audit 只记录，filter 过滤。extra 匹配独立 Extra 和加码版，"
                                                "kids 匹配萌娃版和萌娃当家，vip 匹配会员专享版。多个标记用逗号分隔。"
                                                "仅对订阅综艺的明确单集生效，混合包留待逐文件检查。"
                                                "原有关键词继续独立生效，不必重复添加到排除词。",
                                    }},
                                    {"component": "VSwitch", "props": {
                                        "model": "segment_review",
                                        "label": "详情页对照分期编号（只读，不改名、不拦截）",
                                    }},
                                ],
                            },
                        ],
                    }
                ],
            }
        ], {
            "enabled": False,
            "scope_variety_only": True,
            "exempt_manual": True,
            "block_download": True,
            "block_parts": True,
            "block_special_ep": True,
            "notify": True,
            "keywords": "，".join(DEFAULT_KEYWORDS),
            "season_rules": "",
            "segment_review": False,
        }

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页面（最近拦截记录）。"""
        page = []
        if self._invalid_lines:
            page.append({"component": "VAlert", "props": {
                "type": "warning", "text": f"无效或重复的分季规则已忽略，行号 {self._invalid_lines}"}})
        with self._source_lock:
            observations = list(self._observations)
            segments = set(self._segments)
        if self._season_rules:
            page.append({"component": "VAlert", "props": {
                "type": "info", "title": "本次启动以来的分季判断（最近 20 个不同结果）",
                "text": "\n".join(reversed(observations[-20:])) or "暂无命中。"}})
            if self._segment_review:
                try:
                    review = seasons.recent_variants(self._season_rules)
                except (OSError, ValueError, TypeError, sqlite3.Error):
                    review = None
                if review is None:
                    page.append({"component": "VAlert", "props": {
                        "type": "info", "text": "本次未能核对历史分季标记，现有过滤规则不受影响。"}})
                elif review:
                    page.append({"component": "VAlert", "props": {
                        "type": "warning", "title": f"已整理的分集含附加内容标记 · {len(review)} 项",
                        "text": "取近 1000 条成功剧集记录中每集最后一次的源文件名。仅供核对，未修改订阅或文件。\n"
                        + "\n".join(review[:20])}})
        if self._segment_review:
            scope = "近 1000 条成功剧集整理记录及近期订阅候选"
            try:
                segments.update(seasons.history())
            except Exception:
                scope = "整理历史不可用，仅对照近期订阅候选"
            issues = seasons.conflicts(segments)
            page.append({"component": "VAlert", "props": {
                "type": "warning" if issues else "info",
                "title": f"分期核对 · {scope}，疑似错位 {len(issues)} 项",
                "text": ("标题里的分期可能随版本变化。仅提示，未更改文件。\n" + "\n".join(issues[:20])
                         if issues else f"可对照的分期标记共 {len(segments)} 组，未发现冲突。")}})
        blocks = self.get_data(DATA_BLOCKS_KEY) or []
        if not blocks:
            return page + [
                {
                    "component": "VAlert",
                    "props": {"type": "info", "text": "尚无拦截记录。"},
                }
            ]
        lines = [
            f"{item.get('time', '-')}　{item.get('reason', '-')}\n　{item.get('file', '-')}"
            for item in blocks[:20]
        ]
        return page + [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "title": f"最近拦截 {len(blocks)} 条（显示前 20 条）",
                    "text": "\n".join(lines),
                },
            }
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """无定时服务，拦截在整理事件内实时完成。"""
        return []

    def stop_service(self) -> None:
        """停止插件后台服务并释放定时器。"""
        if self._notify_timer is not None:
            self._notify_timer.cancel()
            self._notify_timer = None
        self._flush_notify()

    @eventmanager.register(EventType.DownloadAdded)
    def on_download_added(self, event: Event = None) -> None:
        """记录每个下载任务的来源类型（订阅/手动），供整理拦截时判别。"""
        try:
            data = getattr(event, "event_data", None)
            if data is None:
                return
            if isinstance(data, dict):
                source = data.get("source")
                context = data.get("context")
                torrent_hash = data.get("hash")
            else:
                source = getattr(data, "source", None)
                context = getattr(data, "context", None)
                torrent_hash = getattr(data, "hash", None)
            record = {"manual": not is_subscribe_source(source), "ts": time.time()}
            title = self._extract_torrent_title(context)
            if not title and not torrent_hash:
                return
            with self._source_lock:
                if torrent_hash:
                    self._torrent_sources[f"hash:{str(torrent_hash).lower()}"] = record
                if title:
                    self._torrent_sources[title] = dict(record)
                # 新下载可能复用旧路径，也可能补齐此前查不到的 hash。换新缓存使在途查询失效。
                self._history_cache = {}
                self._prune_sources()
                self.save_data(DATA_SOURCES_KEY, self._torrent_sources)
        except Exception as err:
            logger.error(f"综艺正片净化：记录下载来源失败：{err}")

    @eventmanager.register(ChainEventType.TransferIntercept)
    def on_transfer_intercept(self, event: Event = None) -> None:
        """整理写入前逐文件裁决：命中非正片特征的自动下载综艺文件予以取消。"""
        if not self._enabled:
            return
        try:
            data = getattr(event, "event_data", None)
            if data is None or getattr(data, "cancel", False):
                return
            fileitem = getattr(data, "fileitem", None)
            mediainfo = getattr(data, "mediainfo", None)
            meta = getattr(data, "meta", None)
            if fileitem is None or mediainfo is None or meta is None:
                # 目录事件或上下文不全，不裁决
                return
            path = getattr(fileitem, "path", "") or ""
            filename = getattr(fileitem, "name", "") or path.rsplit("/", 1)[-1]
            media_type = self._media_type_str(mediainfo)
            category = str(
                getattr(mediainfo, "library_category", "")
                or getattr(mediainfo, "category", "")
                or ""
            )
            result = decide(
                filename=filename,
                org_string=str(getattr(meta, "org_string", "") or ""),
                media_type=media_type,
                library_category=category,
                begin_episode=getattr(meta, "begin_episode", None),
                part=str(getattr(meta, "part", "") or ""),
                keywords=self._keywords,
                scope_variety_only=self._scope_variety_only,
                block_parts=self._block_parts,
                block_special_ep=self._block_special_ep,
            )
            if result == "allow":
                if not self._season_rules or media_type != "电视剧" or "综艺" not in category:
                    return
                # 混合包的目录与解析标题可能标有 Extra，逐文件判定只能看当前文件名。
                variant = self._season_decision(mediainfo, meta, filename, path=path)
                if not variant:
                    return
                result = f"blocked:{variant}"
            elif self._exempt_manual and self._is_manual_torrent(path):
                return
            reason = {
                "blocked:e00": "E00 特殊集号",
                "blocked:part": "Part 分半文件",
            }.get(result, f"命中关键词 {result.split(':', 1)[-1]}")
            data.cancel = True
            data.source = "综艺正片净化"
            data.reason = reason
            logger.info(f"综艺正片净化：已拦截 {filename}（{reason}）")
            self._record_block(filename, reason)
        except Exception as err:
            logger.error(f"综艺正片净化：整理拦截处理失败：{err}")

    @eventmanager.register(ChainEventType.ResourceSelection, priority=SELECTION_PRIORITY)
    def on_resource_selection(self, event: Event = None) -> None:
        """选种阶段剔除命中非正片标记的综艺候选，让干净的正片版本参与后续优选。"""
        if not self._enabled or not self._block_download:
            return
        try:
            data = getattr(event, "event_data", None)
            if data is None:
                return
            if self._exempt_manual and str(getattr(data, "origin", "") or "") == "Manual":
                return
            if getattr(data, "updated", False) and getattr(data, "updated_contexts", None) is not None:
                contexts = list(data.updated_contexts)
            else:
                contexts = list(getattr(data, "contexts", None) or [])
            if not contexts:
                return
            kept = []
            dropped = []
            origin = getattr(data, "origin", None)
            for context in contexts:
                keyword = self._non_feature_keyword(context, origin)
                if keyword:
                    title = str(getattr(getattr(context, "torrent_info", None), "title", "") or "")
                    dropped.append((title, keyword))
                else:
                    kept.append(context)
            if not dropped:
                return
            data.updated = True
            data.updated_contexts = kept
            data.source = "综艺正片净化"
            for title, keyword in dropped:
                logger.info(f"综艺正片净化：选种剔除 {title}（命中 {keyword}）")
                self._record_block(title, f"选种剔除：命中 {keyword}")
        except Exception as err:
            logger.error(f"综艺正片净化：选种过滤处理失败：{err}")

    def _non_feature_keyword(self, context: Any, origin: Any = None, episodes: Any = None) -> Optional[str]:
        """判断候选是否为范围内综艺且标题/副标题命中非正片标记，返回命中的关键词。"""
        torrent_info = getattr(context, "torrent_info", None)
        mediainfo = getattr(context, "media_info", None)
        if torrent_info is None or mediainfo is None:
            return None
        if self._media_type_str(mediainfo) != "电视剧":
            return None
        category = str(
            getattr(mediainfo, "library_category", "")
            or getattr(mediainfo, "category", "")
            or ""
        )
        if self._scope_variety_only and "综艺" not in category:
            return None
        title = str(getattr(torrent_info, "title", "") or "")
        description = str(getattr(torrent_info, "description", "") or "")
        text = f"{title} {description}".strip()
        old = match_keyword(text, self._keywords)
        if old or "综艺" not in category or not (self._season_rules or self._segment_review):
            return old
        if not is_subscribe_source(getattr(origin, "value", origin)):
            return None
        try:
            if getattr(context, "episode_group", None) or getattr(mediainfo, "episode_group", None):
                return None
            return self._season_decision(
                mediainfo, getattr(context, "meta_info", None), seasons.labels(text),
                selected=(getattr(context, "selected_episodes", None), episodes),
            )
        except Exception as err:
            # 单项元数据异常不能让同一批次中已命中原关键词的资源重新入选。
            logger.debug(f"综艺正片净化：跳过无法核对的分季候选（{type(err).__name__}）")
            return None

    def _season_decision(self, media: Any, meta: Any, text: str, *,
                         path: Optional[str] = None, selected: tuple = ()) -> Optional[str]:
        """候选按订阅来源，文件按哈希确认来源。缺少证据时放行补充规则。"""
        key = seasons.single_episode(media, meta, text)
        if not key:
            return None
        mid, season, episode = key
        for values in selected:
            if values and (not isinstance(values, (list, tuple, set, frozenset, range))
                           or len(values) != 1 or str(next(iter(values))) != str(episode)):
                return None
        rule = self._season_rules.get((mid, season))
        marker = seasons.variant(text, rule)
        if not marker:
            if self._segment_review and path is None:
                mark = seasons.period(text)
                if mark:
                    with self._source_lock:
                        self._segments[(*key, mark)] = True
                        if len(self._segments) > 512:
                            self._segments.pop(next(iter(self._segments)))
            return None
        phase = "候选"
        if path is not None:
            phase = "文件"
            with self._source_lock:
                cache = self._history_cache
            if not path or self._cached_source(cache, f"hash-path:{path}", self._source_by_hash, path) is not False:
                return None
            with self._source_lock:
                if cache is not self._history_cache:
                    return None
        enforce = rule.mode == "filter"
        action = "拦截" if enforce else "仅记录"
        summary = f"TMDB {mid} S{season:02d}E{episode:02d} {phase} {marker} {action}"
        with self._source_lock:
            if summary not in self._observations:
                self._observations[summary] = True
                if len(self._observations) > 100:
                    self._observations.pop(next(iter(self._observations)))
                logger.info(f"综艺正片净化：分季核对 {summary}")
        return f"分季标记 {marker}" if enforce else None

    @eventmanager.register(ChainEventType.ResourceDownload)
    def on_resource_download(self, event: Event = None) -> None:
        """下载提交前裁决：非手动来源的综艺种子命中非正片标记时整包拒收。"""
        if not self._enabled or not self._block_download:
            return
        try:
            data = getattr(event, "event_data", None)
            if data is None or getattr(data, "cancel", False):
                return
            if self._exempt_manual and str(getattr(data, "origin", "") or "") == "Manual":
                return
            context = getattr(data, "context", None)
            keyword = self._non_feature_keyword(context, getattr(data, "origin", None), getattr(data, "episodes", None))
            if not keyword:
                return
            title = str(getattr(getattr(context, "torrent_info", None), "title", "") or "")
            data.cancel = True
            data.source = "综艺正片净化"
            data.reason = f"种子含非正片内容（命中 {keyword}），整包拒收"
            logger.info(f"综艺正片净化：下载准入拦截 {title}（命中 {keyword}）")
            self._record_block(title, f"下载拦截：命中 {keyword}")
        except Exception as err:
            logger.error(f"综艺正片净化：下载准入拦截处理失败：{err}")

    def _media_type_str(self, mediainfo: Any) -> str:
        """把媒体信息对象的类型字段规范化为字符串。"""
        mt = getattr(mediainfo, "type", None)
        if isinstance(mt, MediaType):
            return str(mt.value)
        if mt is None:
            return ""
        return str(mt)

    def _is_manual_torrent(self, path: str) -> bool:
        """
        判别文件所属种子是否手动来源。

        优先由文件路径在下载文件记录中反查种子 hash，再按 hash 取下载事件记录的来源
        或下载历史的 note.source；查不到 hash 时退回旧的「种子目录名 ↔ 标题」映射。
        """
        # 查询下载历史时不持锁。若期间收到了新下载事件，按新映射重新判定一次。
        for _ in range(2):
            with self._source_lock:
                cache = self._history_cache
            manual = self._resolve_source(path, cache)
            with self._source_lock:
                if cache is self._history_cache:
                    break
        return manual

    def _resolve_source(self, path: str, cache: HistoryCache) -> bool:
        by_hash = self._cached_source(cache, f"hash-path:{path}", self._source_by_hash, path)
        if by_hash is not None:
            return by_hash
        directory = self._torrent_dir(path)
        if directory:
            with self._source_lock:
                entry = self._torrent_sources.get(directory)
            if entry is not None:
                return bool(entry.get("manual"))
        # 未知来源仍按订阅处理。
        return bool(self._cached_source(cache, directory or path, self._lookup_source_from_history, path))

    def _cached_source(
        self, cache: HistoryCache, key: str, lookup: Callable[[str], Optional[bool]], path: str,
    ) -> Optional[bool]:
        """短期缓存路径和目录的查询结果，包括无法判定的来源。"""
        with self._source_lock:
            cached = cache.get(key)
            if cached is not None and time.monotonic() - cached[0] < HISTORY_LOOKUP_TTL:
                return cached[1]
        result = lookup(path)
        with self._source_lock:
            if cache is self._history_cache:
                if len(cache) >= HISTORY_CACHE_CAP and key not in cache:
                    cache.pop(next(iter(cache)))
                cache[key] = (time.monotonic(), result)
        return result

    def _source_by_hash(self, path: str) -> Optional[bool]:
        """按文件路径反查种子 hash 判别来源；无法判别时返回 None。"""
        result: Optional[bool] = None
        try:
            from app.db.oper.downloadhistory import (  # pylint: disable=import-outside-toplevel
                DownloadHistoryOper,
            )

            oper = DownloadHistoryOper()
            torrent_hash = oper.get_hash_by_fullpath(path)
            if torrent_hash:
                with self._source_lock:
                    entry = self._torrent_sources.get(f"hash:{str(torrent_hash).lower()}")
                if entry is not None:
                    result = bool(entry.get("manual"))
                else:
                    history = oper.get_by_hash(torrent_hash)
                    source = self._note_source(getattr(history, "note", None)) if history else None
                    if source:
                        result = not is_subscribe_source(str(source))
        except Exception as err:
            logger.debug(f"综艺正片净化：按 hash 判别来源失败，退回目录映射：{err}")
            result = None
        return result

    @staticmethod
    def _note_source(note: Any) -> Optional[str]:
        """从下载历史 note（字典或 JSON 字符串）中取 source。"""
        if isinstance(note, dict):
            return note.get("source")
        try:
            payload = json.loads(str(note or "{}"))
        except (TypeError, ValueError):
            return None
        return payload.get("source") if isinstance(payload, dict) else None

    def _lookup_source_from_history(self, path: str) -> Optional[bool]:
        """按路径查下载历史 note.source 判别来源；异常返回 None。"""
        try:
            import sys as _sys

            from sqlalchemy import create_engine, text

            if "/app" not in _sys.path:
                _sys.path.insert(0, "/app")
            from app.runtime.config import settings  # pylint: disable=import-outside-toplevel

            if str(getattr(settings, "DB_TYPE", "")).lower() == "postgresql":
                engine = create_engine(settings.DB_POSTGRESQL_URL())
            else:
                engine = create_engine(f"sqlite:///{getattr(settings, 'CONFIG_PATH')}/user.db")
            try:
                with engine.connect() as conn:
                    rows = conn.execute(
                        text(
                            "select note from downloadhistory "
                            "where path like :pat order by id desc limit 3"
                        ),
                        {"pat": f"%{self._torrent_dir(path) or path}%"},
                    ).fetchall()
            finally:
                engine.dispose()
            for (note,) in rows:
                source = None
                try:
                    payload = json.loads(str(note or "{}"))
                    if isinstance(payload, dict):
                        source = payload.get("source")
                except Exception:
                    source = None
                if source:
                    return not is_subscribe_source(str(source))
            return None
        except Exception:
            return None

    def _seed_sources_from_history(self) -> None:
        """启动时回填近 14 天下载历史中的来源映射，覆盖插件安装前的存量任务。"""
        try:
            import sys as _sys
            from datetime import datetime, timedelta

            from sqlalchemy import create_engine, text

            if "/app" not in _sys.path:
                _sys.path.insert(0, "/app")
            from app.runtime.config import settings  # pylint: disable=import-outside-toplevel

            since = (datetime.now() - timedelta(days=14)).strftime("%Y-%m-%d")
            if str(getattr(settings, "DB_TYPE", "")).lower() == "postgresql":
                engine = create_engine(settings.DB_POSTGRESQL_URL())
            else:
                engine = create_engine(f"sqlite:///{getattr(settings, 'CONFIG_PATH')}/user.db")
            try:
                with engine.connect() as conn:
                    rows = conn.execute(
                        text(
                            "select path, torrent_name, note from downloadhistory "
                            "where date >= :since order by id desc limit 200"
                        ),
                        {"since": since},
                    ).fetchall()
            finally:
                engine.dispose()
            added = 0
            for path, torrent_name, note in rows:
                title = str(torrent_name or "").strip() or self._torrent_dir(str(path or ""))
                if not title or title in self._torrent_sources:
                    continue
                source = None
                try:
                    payload = json.loads(str(note or "{}"))
                    if isinstance(payload, dict):
                        source = payload.get("source")
                except Exception:
                    source = None
                self._torrent_sources[title] = {
                    "manual": not is_subscribe_source(source if source else ""),
                    "ts": time.time(),
                }
                added += 1
            if added:
                self.save_data(DATA_SOURCES_KEY, self._torrent_sources)
                logger.info(f"综艺正片净化：从下载历史回填 {added} 条来源映射")
        except Exception as err:
            logger.warning(f"综艺正片净化：回填下载来源失败（忽略）：{err}")

    @staticmethod
    def _extract_torrent_title(context: Any) -> str:
        """从下载事件上下文中尽力提取种子标题。"""
        if context is None:
            return ""
        torrent_info = getattr(context, "torrent_info", None)
        if torrent_info is None and isinstance(context, dict):
            torrent_info = context.get("torrent_info")
        title = getattr(torrent_info, "title", None)
        if title is None and isinstance(torrent_info, dict):
            title = torrent_info.get("title")
        return str(title or "").strip()

    @staticmethod
    def _torrent_dir(path: str) -> str:
        """从 /downloads/<种子目录>/<文件> 路径中提取种子目录名。"""
        parts = str(path or "").split("/")
        if len(parts) >= 4 and parts[1] == "downloads":
            return parts[2]
        return ""

    def _prune_sources(self) -> None:
        """清理超过 TTL 的来源映射。"""
        deadline = time.time() - SOURCE_TTL_DAYS * 86400
        stale = [k for k, v in self._torrent_sources.items() if v.get("ts", 0) < deadline]
        for key in stale:
            self._torrent_sources.pop(key, None)

    def _record_block(self, filename: str, reason: str) -> None:
        """记录拦截明细，聚合推送通知。"""
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        blocks = self.get_data(DATA_BLOCKS_KEY) or []
        blocks.insert(0, {"time": now, "file": filename, "reason": reason})
        self.save_data(DATA_BLOCKS_KEY, blocks[:BLOCKS_CAP])
        if not self._notify:
            return
        with self._notify_lock:
            self._notify_buffer.append(f"{filename}（{reason}）")
            if self._notify_timer is None:
                self._notify_timer = threading.Timer(
                    NOTIFY_DEBOUNCE_SECONDS, self._flush_notify
                )
                self._notify_timer.daemon = True
                self._notify_timer.start()

    def _flush_notify(self) -> None:
        """把缓冲的拦截记录合并为一条通知发送。"""
        with self._notify_lock:
            if not self._notify_buffer:
                return
            lines = self._notify_buffer[:10]
            more = len(self._notify_buffer) - len(lines)
            self._notify_buffer = []
            if self._notify_timer is not None:
                self._notify_timer.cancel()
                self._notify_timer = None
        text = "已拦截非正片文件（保留在下载目录）：\n" + "\n".join(lines)
        if more > 0:
            text += f"\n…等共 {more + len(lines)} 项"
        self.post_message(mtype=None, title="综艺正片净化", text=text)


def re_split_keywords(raw: str) -> List[str]:
    """按逗号、换行、中文逗号拆分关键词。"""
    import re as _re

    return [part for part in _re.split(r"[,，\n]+", raw)]
