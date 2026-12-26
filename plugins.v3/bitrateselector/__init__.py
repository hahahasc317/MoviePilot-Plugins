import inspect
import json
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path
import os
from typing import Any, Dict, List, Optional, Set, Tuple

from app.chain.tmdb import TmdbChain
from app.chain.subscribe import SubscribeChain
from app.application.subscription import priority as subscription_priority
from app.db.oper.subscribe import SubscribeOper
from app.plugins import _PluginBase
from apscheduler.triggers.cron import CronTrigger
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.media import Context
from app.schemas.event import ResourceDownloadEventData, ResourceSelectionEventData
from app.schemas.media import resolve_media_identity
from app.schemas.types import ChainEventType, EventType, MediaType

from .constants import *  # noqa: F401,F403  pylint: disable=wildcard-import,unused-wildcard-import
from .patches import PatchMixin
from .wash import WashMixin
from .library import LibraryMixin
from .selection import SelectionMixin
from .estimation import EstimationMixin
from .cleanup import CleanupMixin
from .decision import Decisions
from .duplicates import ProbeBudget, submitted


def _on_submit(fn):
    """旧宿主没有资源提交事件，保留原有下载事件处理。"""
    event = getattr(ChainEventType, "ResourceSubmit", None)
    return eventmanager.register(event)(fn) if event is not None else fn




class BitrateSelector(
    PatchMixin, WashMixin, LibraryMixin, SelectionMixin, EstimationMixin, CleanupMixin, _PluginBase
):
    """
    码率优选：在下载执行前对比候选资源对每集的估算码率，自动保留高码率资源。

    码率估算公式：种子体积 × 8 ÷ (覆盖集时长之和 × 60)，单位 Mbps。
    单集时长按「TMDB → 库内 mediainfo 实测 → 同季中位数」三级回退解析，
    综艺等 TMDB 缺时长的剧集不再被排除在估算之外。
    对同一媒体、同一覆盖类别的候选，淘汰被更高码率候选覆盖的低码率候选；
    未标注集数的整季包按全季时长估算后同类比较。
    """

    plugin_name = "码率优选"
    plugin_desc = (
        "下载前按「种子体积 ÷ 每集时长」估算码率，同覆盖范围自动优选高码率资源；"
        "可选拦截低码率下载；支持洗版准入按估算码率优先，从媒体库播种实测基线，"
        "并支持每天定时巡检媒体库低码集、自动触发订阅搜索洗版。"
    )
    plugin_icon = ""
    plugin_version = "2.2.0"
    plugin_label = "下载管理"
    plugin_author = "hahahasc317"
    plugin_config_prefix = "bitrateselector_"
    plugin_order = 20
    auth_level = 1

    _enabled = False
    _margin_percent = 15
    _veto_enabled = False
    _veto_min_mbps = 8.0
    _notify = True
    _wash_enabled = False
    _library_root = DEFAULT_LIBRARY_ROOT
    _inspect_enabled = False
    _inspect_min_mbps = 8.0
    _inspect_days = 30
    _min_seeders = DEFAULT_MIN_SEEDERS
    _cleanup_enabled = True
    _recover_failed_episodes = False
    _decision_audit = False
    _skip_verified_duplicates = False
    _skip_imported_submissions = False
    _inspect_spacing = 0
    _inspect_stop = None
    _decisions = None
    _duplicate_probe = None
    _baselines: Dict[str, Dict[str, Any]] = {}
    # 基线读改写锁：下载事件、播种线程、定时任务会并发修改 _baselines
    _baseline_lock = threading.RLock()
    # 播种互斥：同一时间只允许一个播种任务
    _seed_lock = threading.Lock()
    # 手动与定时巡检共用同一把锁
    _inspect_lock = threading.Lock()
    # 本次播种剩余的 strm 核实额度
    _seed_verify_budget = 0
    # 最近一次巡检中「边车低码但实际文件已是高码」被忽略的条目数
    _last_scan_stale = 0
    # 按根目录、TMDB 编号、剧名、年份和季号区分缓存。
    _present_cache: Dict[tuple, Tuple[float, Optional[Set[int]]]] = {}
    # 本轮剩余的过期边车改名额度与已改名列表
    _retire_budget = 0
    _retired_sidecars: List[str] = []
    # 整包码率放行标记：{id(context): (时间, 种子标题, 可洗集合)}
    _wash_marks: Dict[int, Tuple[float, str, Set[int]]] = {}
    # 各补丁当前状态：{函数名: "active" / "incompatible:<原因>" / "missing"}
    _patch_status: Dict[str, str] = {}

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

    def init_plugin(self, config: Optional[Dict[str, Any]] = None) -> None:
        """根据插件配置初始化运行开关与参数。"""
        try:
            self._check_local_shadow()
        except Exception as err:
            logger.warning(f"{self.plugin_name}：本地副本检查失败：{err}")
        self.stop_service()
        if not config:
            return
        self._enabled = bool(config.get("enabled"))
        try:
            self._margin_percent = max(0, int(float(config.get("margin_percent") or 15)))
        except (TypeError, ValueError):
            self._margin_percent = 15
        self._veto_enabled = bool(config.get("veto_enabled"))
        try:
            self._veto_min_mbps = max(0.0, float(config.get("veto_min_mbps") or 8.0))
        except (TypeError, ValueError):
            self._veto_min_mbps = 8.0
        self._notify = bool(config.get("notify"))
        self._wash_enabled = bool(config.get("wash_enabled"))
        self._recover_failed_episodes = config.get("recover_failed_episodes") is True
        self._decision_audit = config.get("decision_audit") is True
        self._skip_verified_duplicates = config.get("skip_verified_duplicates") is True
        self._skip_imported_submissions = config.get("skip_imported_submissions") is True
        self._decisions = Decisions() if self._decision_audit else None
        if self._decision_audit or self._skip_verified_duplicates or self._skip_imported_submissions:
            self._duplicate_probe = ProbeBudget()
        self._inspect_stop = threading.Event()
        try:
            self._inspect_spacing = min(30, max(0, int(config.get("inspect_spacing") or 0)))
        except (TypeError, ValueError, OverflowError):
            self._inspect_spacing = 0
        self._library_root = (
            str(config.get("library_root") or DEFAULT_LIBRARY_ROOT).rstrip("/")
            or DEFAULT_LIBRARY_ROOT
        )
        self._inspect_enabled = bool(config.get("inspect_enabled"))
        try:
            self._inspect_min_mbps = max(0.0, float(config.get("inspect_min_mbps") or 8.0))
        except (TypeError, ValueError):
            self._inspect_min_mbps = 8.0
        try:
            self._inspect_days = max(1, int(float(config.get("inspect_days") or 30)))
        except (TypeError, ValueError):
            self._inspect_days = 30
        raw_seeders = config.get("min_seeders")
        try:
            self._min_seeders = max(
                0, int(float(DEFAULT_MIN_SEEDERS if raw_seeders in (None, "") else raw_seeders))
            )
        except (TypeError, ValueError):
            self._min_seeders = DEFAULT_MIN_SEEDERS
        # 旧配置没有这个键时按默认开启
        self._cleanup_enabled = bool(config.get("cleanup_enabled", True))
        with self._baseline_lock:
            self._baselines = self.get_data(WASH_BASELINES_KEY) or {}
            self._migrate_inflated_floors()
        self._wash_marks = {}
        self._apply_wash_patch()
        if self._wash_enabled:
            threading.Thread(
                target=self._safe_seed_baselines, name="bitrateselector-seed", daemon=True
            ).start()

    def get_state(self) -> bool:
        """获取插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表。"""
        return [
            {
                "cmd": "/bitrate_inspect",
                "event": EventType.PluginAction,
                "desc": "立即执行低码巡检洗版",
                "category": "",
                "data": {"action": "bitrate_inspect"},
            }
        ]

    @eventmanager.register(EventType.PluginAction)
    def on_plugin_action(self, event: Event = None) -> None:
        """响应 /bitrate_inspect 命令，在后台立即执行一轮低码巡检。"""
        event_data = getattr(event, "event_data", None) or {}
        if not isinstance(event_data, dict) or event_data.get("action") != "bitrate_inspect":
            return
        if not (self._enabled and self._inspect_enabled):
            self.post_message(
                mtype=None, title="码率优选巡检", text="插件或「低码巡检洗版」未启用，未执行。"
            )
            return
        if not self._inspect_lock.acquire(blocking=False):
            self.post_message(mtype=None, title="码率优选巡检", text="已有巡检在运行，请稍候。")
            return

        def run() -> None:
            """后台执行巡检；没有低码条目时也回报一条结果。"""
            try:
                result = self._safe_low_bitrate_inspect()
                if result.get("success") and not result.get("low"):
                    self.post_message(
                        mtype=None,
                        title="码率优选巡检",
                        text=f"最近 {self._inspect_days} 天更新的条目都不低于 {self._inspect_min_mbps:g} Mbps，无需处理。",
                    )
                elif not result.get("success"):
                    self.post_message(
                        mtype=None,
                        title="码率优选巡检",
                        text=f"巡检失败：{result.get('message', '未知错误')}",
                    )
            finally:
                self._inspect_lock.release()

        try:
            self.post_message(mtype=None, title="码率优选巡检", text="已开始巡检，完成后通知结果。")
            threading.Thread(target=run, name="bitrateselector-inspect", daemon=True).start()
        except Exception:
            # 尚未启动后台线程时，不能把后续定时任务永久锁住。
            self._inspect_lock.release()
            raise

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件 API 列表。"""
        return []

    def get_form(self) -> Tuple[Optional[List[Dict[str, Any]]], Dict[str, Any]]:
        """返回插件配置表单与默认配置。"""
        form = [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "enabled", "label": "启用插件"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "wash_enabled",
                                            "label": "码率优先洗版",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "notify", "label": "发送优选通知"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "veto_enabled", "label": "低码率拦截"},
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "inspect_enabled",
                                            "label": "低码巡检洗版",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "inspect_min_mbps",
                                            "label": "低码巡检门槛(Mbps)",
                                            "type": "number",
                                            "hint": "媒体库实测码率低于此值视为低码，默认 8",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "inspect_days",
                                            "label": "巡检范围(天)",
                                            "type": "number",
                                            "hint": "只检查最近 N 天内更新的条目，默认 30",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "margin_percent",
                                            "label": "码率领先比例(%)",
                                            "type": "number",
                                            "hint": "候选被淘汰需高码率候选领先此比例，默认 15%",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "veto_min_mbps",
                                            "label": "低码率拦截门槛(Mbps)",
                                            "type": "number",
                                            "hint": "估算码率低于此值时取消下载；可能导致缺集，慎用",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "library_root",
                                            "label": "媒体库根目录",
                                            "type": "text",
                                            "hint": "STRM 媒体库挂载点，用于按实测码率播种洗版基线",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "min_seeders",
                                            "label": "洗版最少做种人数",
                                            "type": "number",
                                            "hint": "做种少于此数的种子不用于洗版（缺集补齐不受影响），0 关闭，默认 3",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "recover_failed_episodes",
                                        "label": "恢复首次上传失败的缺集",
                                        "hint": "仅适用于 SQLite 和 115 网盘 Plus。上传多次失败超过一天，下载任务、源文件和两端媒体库均无该集时，恢复为缺集。沿用原订阅的搜索周期。",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "cleanup_enabled",
                                            "label": "清理被替代的停滞下载",
                                            "hint": "同一集已由其他种子入库时，删除停在 0% 超过 6 小时的订阅下载",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": (
                                                "码率=种子体积×8÷每集时长之和。单集时长按「TMDB→库内实测→同季中位」"
                                                "三级回退解析，综艺缺 TMDB 时长也可估算。批量下载前，同一媒体内"
                                                "集数覆盖相同（或被超集覆盖）且码率领先超过设定比例的低码率候选会被淘汰；"
                                                "整季包按全季时长估算后同类比较。无法估算（缺集数/缺时长/非TMDB）的候选不参与淘汰。"
                                                "「低码率拦截」作用于每个资源提交下载前，可能造成缺集，默认关闭。"
                                                "「码率优先洗版」开启后，洗版准入改按估算码率与插件记录的每集基线比较"
                                                "（需领先超过设定比例才升级），旧规则优先级基线不再参与洗版；"
                                                "候选与基线的时长来源不一致（如一方含中位数填充）时阈值自动加倍；"
                                                "规则组仍负责资源资格筛选。开启后会扫描媒体库根目录下"
                                                " P115StrmHelper 生成的 -mediainfo.json，为没有基线的剧集"
                                                "播种实测码率，倍差超过 2 倍的异常基线自动按实测校正，"
                                                "并每天 07:30 自动补充。规则同为满分的高码整包也按码率放行。"
                                                "「低码巡检洗版」把实测低于门槛的满分集降为待洗再搜索，"
                                                "48 小时内没洗到更高码则恢复并冷却 7 天，每轮最多 20 集。"
                                            ),
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        ]
        form[0]["content"].insert(-1, {
            "component": "VRow",
            "content": [
                {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [{
                    "component": kind,
                    "props": {"model": key, "label": label, "hint": hint, "persistent-hint": True,
                              **({"type": "number", "min": 0, "max": 30} if kind == "VTextField" else {})},
                }]}
                for kind, key, label, hint in (
                    ("VSwitch", "decision_audit", "记录洗版判定",
                     "显示提升比例、重复选集证据和疑似同名冲突。单独开启只记录，不改变下载。"),
                    ("VSwitch", "skip_imported_submissions", "跳过已全部入库的同任务提交",
                     "提交前核实同一订阅、真实种子标识、已完成选集和当前入库文件。手动、下载中、补缺及部分重合整组放行。"),
                    ("VSwitch", "skip_verified_duplicates", "跳过已核实的重复选集",
                     "仅作用于分集洗版。核实下载器的已选文件与同一订阅任务，不影响补缺。建议先只记录。"),
                    ("VTextField", "inspect_spacing", "巡检搜索最小间隔（秒）",
                     "0 沿用原流程。1 到 30 秒时合并本轮同订阅任务，错开连续搜索。"),
                )
            ],
        })
        defaults = {
            "enabled": False,
            "notify": True,
            "veto_enabled": False,
            "wash_enabled": False,
            "margin_percent": 15,
            "veto_min_mbps": 8.0,
            "library_root": DEFAULT_LIBRARY_ROOT,
            "inspect_enabled": False,
            "inspect_min_mbps": 8.0,
            "inspect_days": 30,
            "min_seeders": DEFAULT_MIN_SEEDERS,
            "cleanup_enabled": True,
            "recover_failed_episodes": False,
            "decision_audit": False,
            "skip_verified_duplicates": False,
            "skip_imported_submissions": False,
            "inspect_spacing": 0,
        }
        return form, defaults

    def get_page(self) -> Optional[List[Dict[str, Any]]]:
        """返回插件详情页面。"""
        if not self._enabled:
            return None
        audit = self._decisions
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "text": "码率优选已启用：批量下载前自动淘汰同覆盖范围的低码率候选。"
                    + ("洗版准入按估算码率优先。" if self._wash_enabled else ""),
                },
            },
            *self._patch_status_page(),
            *([{"component": "VAlert", "props": {
                "type": "info", "variant": "tonal", "title": "提交复核与同名提示",
                "text": audit.digest(),
            }}] if audit else []),
            *([{"component": "VAlert", "props": {
                "type": "info", "variant": "tonal", "title": "近期洗版判断（最近 10 条）",
                "text": "\n".join(audit.page()) or "暂无判定记录",
            }}] if audit else []),
        ]

    def _patch_status_page(self) -> List[Dict[str, Any]]:
        """详情页展示运行时补丁状态与当前降级待洗记录数。"""
        if not self._wash_enabled:
            return []
        labels = {PATCH_PREPARE: "洗版准入", PATCH_PACK_GATE: "整包门槛"}
        rows = []
        for name, state in (self._patch_status or {}).items():
            text = "已接管" if state == "active" else f"未接管（{state}）"
            rows.append(f"{labels.get(name, name)}：{text}")
        demotions = self.get_data(INSPECT_DEMOTIONS_KEY) or {}
        pending = sum(
            1 for records in demotions.values() for rec in records.values() if rec.get("ts")
        )
        rows.append(f"巡检降级待洗：{pending} 集")
        if self._skip_imported_submissions:
            rows.append("已启用同任务全组已入库去重" if getattr(ChainEventType, "ResourceSubmit", None)
                        else "宿主缺少提交事件，未启用全组已入库去重")
        broken = any(state != "active" for state in (self._patch_status or {}).values())
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "warning" if broken else "success",
                    "variant": "tonal",
                    "title": "运行时补丁（每次加载自动重新替换）",
                    "text": "\n".join(rows),
                },
            }
        ]

    def stop_service(self) -> None:
        """停止插件后台服务并清理运行时缓存。"""
        if self._inspect_stop:
            self._inspect_stop.set()
        self._decisions = None
        self._duplicate_probe = None
        self._skip_imported_submissions = False
        self._remove_wash_patch()
        self._runtime_cache = {}
        self._libdur_cache = {}
        self._present_cache = {}
        self._show_catalog = None
        self._tmdb_chain = None

    def get_service(self) -> List[Dict[str, Any]]:
        """注册库内基线播种与低码巡检自动洗版定时服务。"""
        services: List[Dict[str, Any]] = []
        if self._enabled and self._wash_enabled:
            services.append(
                {
                    "id": "BitrateSelectorGraduate",
                    "name": "码率达标集停止洗版",
                    "trigger": CronTrigger.from_crontab("45 7 * * *"),
                    "func": self._safe_graduate,
                    "kwargs": {},
                }
            )
        if self._enabled and self._wash_enabled:
            services.append(
                {
                    "id": "BitrateSelectorSeedBaselines",
                    "name": "码率基线库内播种",
                    "trigger": CronTrigger.from_crontab("30 7 * * *"),
                    "func": self._safe_seed_baselines,
                    "kwargs": {},
                }
            )
        if self._enabled and self._wash_enabled:
            services.append(
                {
                    "id": "BitrateSelectorPatchWatchdog",
                    "name": "码率优选补丁自检",
                    "trigger": CronTrigger.from_crontab("*/30 * * * *"),
                    "func": self._patch_watchdog,
                    "kwargs": {},
                }
            )
        if self._enabled and self._wash_enabled and self._cleanup_enabled:
            services.append(
                {
                    "id": "BitrateSelectorCleanupSuperseded",
                    "name": "清理被替代的停滞下载",
                    "trigger": CronTrigger.from_crontab("15 * * * *"),
                    "func": self._safe_cleanup_superseded,
                    "kwargs": {},
                }
            )
        if self._enabled and self._inspect_enabled:
            services.append(
                {
                    "id": "BitrateSelectorLowBitrateInspect",
                    "name": "低码巡检自动洗版",
                    "trigger": CronTrigger.from_crontab("30 10 * * *"),
                    "func": self._scheduled_low_bitrate_inspect,
                    "kwargs": {},
                }
            )
        return services

    @eventmanager.register(ChainEventType.ResourceSelection)
    def select_high_bitrate(self, event: Event) -> None:
        """批量下载前淘汰同覆盖范围内被高码率候选支配的低码率候选。"""
        if not self._enabled:
            return
        data = event.event_data
        if not isinstance(data, ResourceSelectionEventData):
            return
        # 链式事件中前序插件（如综艺正片净化）可能已改写候选，须在其结果上继续筛选
        if data.updated and data.updated_contexts is not None:
            contexts = list(data.updated_contexts)
        else:
            contexts = list(data.contexts or [])
        if not contexts:
            return
        try:
            kept, dropped_logs, dropped_notices = self._drop_dominated_candidates(contexts)
        except Exception as err:
            logger.error(f"码率优选：处理候选列表失败：{err}")
            return
        if not dropped_logs:
            return
        data.updated = True
        data.updated_contexts = kept
        data.source = "码率优选"
        logger.info(f"码率优选：淘汰 {len(dropped_logs)} 个低码率候选。{'；'.join(dropped_logs)}")
        if self._notify:
            fresh = self._dedupe_notices(dropped_notices)
            if fresh:
                self.post_message(
                    mtype=None,
                    title="码率优选",
                    text=self._render_selection_notice(fresh),
                )

    @eventmanager.register(ChainEventType.ResourceDownload)
    def on_resource_download(self, event: Event) -> None:
        """单个资源提交下载前拦截低码率，并在放行后记录洗版码率基线。"""
        data = event.event_data
        if not isinstance(data, ResourceDownloadEventData) or data.cancel:
            return
        ctx = data.context
        if not isinstance(ctx, Context) or not ctx.media_info or not ctx.torrent_info:
            return
        if getattr(ctx.media_info, "type", None) != MediaType.TV:
            return
        if self._enabled and self._veto_enabled:
            self._veto_low_bitrate(data, ctx)
        if self._enabled and self._wash_enabled and not data.cancel:
            self._record_wash_baseline(data)

    @_on_submit
    def on_resource_submit(self, event: Event) -> None:
        """订阅下载在真实哈希可用时复核，不拆分、重排或改写选集。"""
        audit = self._decisions
        skip = self._skip_imported_submissions
        if not self._enabled or not self._wash_enabled or not (audit or skip):
            return
        try:
            proof = submitted(self._duplicate_probe, event.event_data, self._library_root, skip_imported=skip)
            if proof and audit:
                audit.record(*proof)
            elif proof and event.event_data.cancel:
                logger.info("码率优选：" + event.event_data.reason)
        except Exception:
            logger.debug("码率优选：提交复核条件不足，继续原有流程")

    @staticmethod
    def _as_attr_obj(value: Any) -> Any:
        """把字典（含嵌套字典）转换为可用 getattr 读取的对象，其他类型原样返回。"""
        if isinstance(value, dict):
            from types import SimpleNamespace  # pylint: disable=import-outside-toplevel

            return SimpleNamespace(
                **{str(k): BitrateSelector._as_attr_obj(v) for k, v in value.items()}
            )
        return value

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event: Event = None) -> None:
        """整理入库后按实际文件大小记录该集码率基线（覆盖下载前的估算值）。"""
        if not (self._enabled and self._wash_enabled):
            return
        self._show_catalog = None
        self._present_cache = {}
        self._libdur_cache = {}
        # V3 的整理完成事件经持久化投递，event_data 是字典而不是对象，统一转成可按属性读取
        data = self._as_attr_obj(getattr(event, "event_data", None))
        try:
            self._record_transferred_baseline(data)
        except Exception as err:
            logger.warning(f"码率优选：入库实测记录基线失败：{err}")
        if not self._cleanup_enabled:
            return
        try:
            noted = self._note_transfer_marks(data)
        except Exception as err:
            logger.warning(f"码率优选：记录入库集失败：{err}")
            noted = None
        if noted:
            threading.Thread(
                target=self._safe_cleanup_superseded, name="bitrateselector-cleanup", daemon=True
            ).start()

