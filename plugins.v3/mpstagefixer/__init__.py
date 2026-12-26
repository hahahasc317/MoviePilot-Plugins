import hashlib
import threading
import time
import os
from typing import Any, Dict, List, Optional, Tuple

from apscheduler.triggers.cron import CronTrigger
from app.plugins import _PluginBase
from app.sdk.events import Event, eventmanager
from app.sdk.logging import logger
from app.sdk.scheduler import add_plugin_once_job
from app.schemas.types import EventType

DEFAULT_CRON = "15 */6 * * *"
REPORT_KEY = "last_report"
REVIEW_KEY = "last_review_report"
COMPLETION_KEY = "last_completion_report"
COMPLETION_STATE = "completion_observations"
COMPLETION_START = "completion_started_at"
COMPLETION_LOCK = threading.Lock()
DAILY_KEY = "daily_health_report"
DAILY_LOCK = threading.Lock()
DEFAULT_REVIEW_CRON = "*/30 * * * *"
QUICK_DELAY_SECONDS = 420  # 须大于 stagefix.STAGE_MIN_AGE，否则定向复查会把新残留当新鲜对象跳过
# 扫描锁被占用时定向复查的重排间隔与最多重排次数
QUICK_RETRY_SECONDS = 300
QUICK_MAX_RETRIES = 3
# 同一错误告警的去重间隔
ERROR_ALERT_INTERVAL = 24 * 3600
ERROR_ALERT_KEY = "last_error_alert"
RUN_LOCK = threading.Lock()
REVIEW_LOCK = threading.Lock()


class MPStageFixer(_PluginBase):
    """MP 暂存残留修复：自动检测并重建 115 网盘上的 mp-stage 暂存对象。"""

    plugin_name = "MP暂存残留修复"
    plugin_desc = (
        "通过 SHA1 秒传修复 115 网盘上的 mp-stage 暂存残留。整理完成约 7 分钟后定向复查，"
        "定时全量扫描并核验整理待复核任务。可选隔离已核实重复的单集 NFO、JPG 和 PNG，支持手动恢复。"
    )
    plugin_icon = ""
    plugin_version = "1.6.3"
    plugin_author = "hahahasc317"
    plugin_config_prefix = "mpstagefixer_"
    plugin_order = 15
    auth_level = 1

    _enabled = False
    _quick_check = True
    _notify = True
    _orphan_clean = True
    _link_review = False
    _completion_review = False
    _completion_manual = ""
    _daily_report = False
    _sweep_cron = DEFAULT_CRON
    _max_dirs = 3000
    _review_enabled = True
    _review_cron = DEFAULT_REVIEW_CRON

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
        """根据插件配置初始化运行状态。"""
        try:
            self._check_local_shadow()
        except Exception as err:
            logger.warning(f"{self.plugin_name}：本地副本检查失败：{err}")
        if not config:
            return
        self._enabled = bool(config.get("enabled") or False)
        self._quick_check = bool(config.get("quick_check", True))
        self._notify = bool(config.get("notify", True))
        self._orphan_clean = bool(config.get("orphan_clean", True))
        self._link_review = config.get("link_review") is True
        self._completion_review = config.get("completion_review") is True
        self._completion_manual = str(config.get("completion_manual") or "")
        self._activation = int(time.time())
        if self._enabled and self._completion_review:
            try:
                if not self.get_data(COMPLETION_START):
                    self.save_data(COMPLETION_START, {"at": self._activation})
            except Exception:
                logger.warning("MPStageFixer：启用时间暂未记录，首次对账时重试")
        self._daily_report = config.get("daily_report") is True
        cron_text = str(config.get("sweep_cron") or "").strip()
        self._sweep_cron = cron_text or DEFAULT_CRON
        try:
            self._max_dirs = max(50, int(config.get("max_dirs") or 3000))
        except (TypeError, ValueError):
            self._max_dirs = 3000
        self._review_enabled = bool(config.get("review_enabled", True))
        review_cron = str(config.get("review_cron") or "").strip()
        self._review_cron = review_cron or DEFAULT_REVIEW_CRON
        logger.info(
            f"MPStageFixer：已{'启用' if self._enabled else '停用'}，"
            f"定向检测={self._quick_check}，扫描周期={self._sweep_cron}，"
            f"重复配套文件隔离={'开' if self._orphan_clean else '关'}，"
            f"待复核自动判定={'开' if self._review_enabled else '关'}"
            f"（{self._review_cron}）"
        )

    def get_state(self) -> bool:
        """获取插件启用状态。"""
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件远程命令列表。"""
        return [
            {
                "cmd": "/mpstage_fix",
                "event": EventType.PluginAction,
                "desc": "立即全量扫描修复 mp-stage 残留，按设置隔离重复配套文件",
                "category": "",
                "data": {"action": "mpstage_fix"},
            },
            {
                "cmd": "/mpstage_review",
                "event": EventType.PluginAction,
                "desc": "立即核验判定整理待复核任务",
                "category": "",
                "data": {"action": "mpstage_review"},
            },
        ]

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
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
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
                                            "model": "quick_check",
                                            "label": f"整理完成后定向检测（约{QUICK_DELAY_SECONDS // 60}分钟后复查目标目录）",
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
                                            "model": "notify",
                                            "label": "发送修复、对账及已启用的日报通知",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "link_review",
                                        "label": "全量扫描时复核 115 播放链接",
                                        "hint": "复用网盘目录，按文件编号对照 STRM。仅验证已稳定一天的少量差异，报告失效链接，不自动改写。",
                                        "persistentHint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "daily_report",
                                        "label": "每日 20:45 汇总近 24 小时下载、整理、站点异常与主库变化",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "completion_review",
                                        "label": "下载完成后只读核对入库情况",
                                        "hint": (
                                            "每 15 分钟检查近 7 天已完成的订阅。满 30 分钟初查，满 60 分钟复查仍有问题时合并提醒。"
                                            "核对已选视频、整理回执、115 索引、STRM、Emby 和分集资料。"
                                            "启用前完成的任务仅汇总，另行登记的任务除外。适用单个 qB 和 Emby、默认 115 路径。"
                                        ),
                                        "persistentHint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "completion_manual",
                                        "label": "另行核对的手动补集任务（可留空）",
                                        "hint": "填写 qB 完整的 40 位任务哈希，以逗号分隔，最多 20 个。未登记的手动任务不接管。",
                                        "persistentHint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "orphan_clean",
                                            "label": "全量扫描时隔离重复的单集配套文件",
                                            "hint": (
                                                "仅隔离旧名已无对应媒体、同集仅有一份现用媒体、同用途配套文件"
                                                "逐字节相同的 NFO、JPG 和 PNG。三份文件须稳定至少 24 小时。"
                                                "核验通过的文件超过 50 个时整批保留。可从 /config/mpstagefixer-quarantine/ 手动恢复。"
                                            ),
                                            "persistentHint": True,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "sweep_cron",
                                            "label": "全量扫描周期（cron 表达式）",
                                            "placeholder": DEFAULT_CRON,
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "max_dirs",
                                            "label": "单次全量扫描目录上限",
                                            "type": "number",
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
                                            "model": "review_enabled",
                                            "label": "待复核任务自动判定（仅目标核验一致才判 applied）",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "review_cron",
                                            "label": "待复核核验周期（cron 表达式）",
                                            "placeholder": DEFAULT_REVIEW_CRON,
                                        },
                                    }
                                ],
                            },
                        ],
                    }
                ],
            }
        ], {
            "enabled": False,
            "quick_check": True,
            "notify": True,
            "orphan_clean": True,
            "link_review": False,
            "completion_review": False,
            "completion_manual": "",
            "daily_report": False,
            "sweep_cron": DEFAULT_CRON,
            "max_dirs": 3000,
            "review_enabled": True,
            "review_cron": DEFAULT_REVIEW_CRON,
        }

    def get_page(self) -> Optional[List[dict]]:
        """返回插件详情页面（最近扫描修复与待复核判定报告）。"""
        content = self._scan_page_content()
        content.extend(self._review_page_content())
        if self._daily_report:
            from . import daily
            states = daily.current_sites()
            if states:
                content.append({"component": "VAlert", "props": {
                    "type": "info", "title": "当前站点状态（打开页面时读取）",
                    "text": "\n".join(states) + "\n重试时间以本机时间显示，实际请求由 MoviePilot 调度。",
                }})
            last = self.get_data(DAILY_KEY) or {}
            if last.get("summary"):
                names = last.get("site_names") or {}
                mapping = ("\n报告时的站点编号　" +
                           "、".join(f"{key} {names[key]}" for key in sorted(names))) if names else ""
                tasks = (last.get("source_problems") or {}).get("details") or []
                if tasks:
                    mapping += "\n" + "\n".join(tasks[:10])
                content.append({"component": "VAlert", "props": {
                    "type": "info", "title": "MoviePilot 每日运行报告", "text": last["summary"] + mapping,
                }})
        if self._completion_review:
            report = self.get_data(COMPLETION_KEY) or {}
            if report:
                content.append({
                    "component": "VAlert",
                    "props": {
                        "type": "warning" if report.get("video_alerts", report.get("alerts"))
                        or report.get("unconfirmed") or report.get("incomplete") else "info",
                        "title": "下载完成后对账（只读）",
                        "text": self._completion_summary(report),
                    },
                })
        return content

    @staticmethod
    def _sidecar_summary(report: Dict[str, Any]) -> str:
        """区分旧版删除报告与新版隔离报告，定向复查不处理配套文件。"""
        if report.get("source") == "quick":
            return ""
        if report.get("orphan_clean") is False:
            return "已关闭重复配套文件隔离。"
        guard = report.get("orphan_guard", 0)
        if "orphan_quarantined" not in report:
            return (
                f"旧版配套文件清理记录显示已删除 {report.get('orphan_deleted', 0)} 个，保护 {guard} 个。"
                + ("当轮候选过多，未执行删除。" if report.get("orphan_braked") else "")
            )
        if report.get("orphan_braked"):
            return "核验通过的重复配套文件超过 50 个，本轮暂停隔离，全部保留。"
        count = report["orphan_quarantined"]
        summary = f"单集配套文件已隔离 {count} 个，保护 {guard} 个。"
        if count:
            summary += "可从 /config/mpstagefixer-quarantine/ 按原相对路径手动恢复。"
        return summary

    def _scan_page_content(self) -> List[dict]:
        """构造最近一次扫描修复报告内容。"""
        report = self.get_data(REPORT_KEY) or {}
        if not report:
            return [
                {
                    "component": "VAlert",
                    "props": {"type": "info", "text": "尚未运行过扫描。"},
                }
            ]
        lines = [
            f"时间：{report.get('time', '-')}",
            f"来源：{report.get('source', '-')}",
            f"扫描目录：{report.get('visited', '-')}　残留：{report.get('findings', '-')}",
            f"重建：{report.get('fixed', 0)}　清理重复：{report.get('dedup', 0)}"
            f"　失败：{report.get('failed', 0)}　需人工：{report.get('manual', 0)}",
        ]
        sidecars = self._sidecar_summary(report)
        if sidecars:
            lines.append(sidecars)
        if report.get("link_summary"):
            lines.append(report["link_summary"])
        details = report.get("details") or []
        content = [
            {
                "component": "VAlert",
                "props": {"type": "info", "title": "最近一次扫描修复报告", "text": "\n".join(lines)},
            }
        ]
        if details:
            content.append(
                {
                    "component": "VTextarea",
                    "props": {
                        "model": None,
                        "label": "明细",
                        "readonly": True,
                        "rows": 8,
                        "modelValue": "\n".join(details[:30]),
                    },
                }
            )
        return content

    def _review_page_content(self) -> List[dict]:
        """构造最近一次待复核判定报告内容。"""
        report = self.get_data(REVIEW_KEY) or {}
        if not report:
            return []
        lines = [
            f"时间：{report.get('time', '-')}　来源：{report.get('source', '-')}",
            f"待复核：{report.get('scanned', 0)}　自动判定：{report.get('resolved', 0)}"
            f"　跳过：{report.get('skipped', 0)}　冲突：{report.get('conflict', 0)}",
        ]
        if report.get("rate_limited"):
            lines.append("上轮存储查询被限流，已中止等待下轮")
        details = report.get("details") or []
        if details:
            lines.append("　".join(details[:6]))
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "title": "最近一次待复核判定报告",
                    "text": "\n".join(lines),
                },
            }
        ]

    def get_service(self) -> List[Dict[str, Any]]:
        """注册 mp-stage 残留定时扫描与待复核自动判定服务。"""
        if not self._enabled:
            return []
        try:
            trigger = CronTrigger.from_crontab(self._sweep_cron)
        except ValueError:
            logger.warning(f"MPStageFixer：cron 表达式无效（{self._sweep_cron}），回退默认 {DEFAULT_CRON}")
            trigger = CronTrigger.from_crontab(DEFAULT_CRON)
        services = [
            {
                "id": "MPStageFixerSweep",
                "name": "mp-stage 残留定时扫描修复",
                "trigger": trigger,
                "func": self._safe_sweep,
                "kwargs": {},
            },
        ]
        if self._review_enabled:
            try:
                review_trigger = CronTrigger.from_crontab(self._review_cron)
            except ValueError:
                logger.warning(
                    f"MPStageFixer：待复核 cron 表达式无效（{self._review_cron}），"
                    f"回退默认 {DEFAULT_REVIEW_CRON}"
                )
                review_trigger = CronTrigger.from_crontab(DEFAULT_REVIEW_CRON)
            services.append(
                {
                    "id": "MPStageFixerReview",
                    "name": "整理待复核任务自动判定",
                    "trigger": review_trigger,
                    "func": self._safe_review,
                    "kwargs": {},
                }
            )
        if self._completion_review:
            services.append({
                "id": "MPStageFixerCompletion",
                "name": "下载完成后只读核对入库",
                "trigger": CronTrigger.from_crontab("7,22,37,52 * * * *"),
                "func": self._safe_completion,
                "kwargs": {},
            })
        if self._daily_report:
            services.append({
                "id": "MPStageFixerHealth",
                "name": "MoviePilot 每日运行报告",
                "trigger": CronTrigger.from_crontab("45 20 * * *"),
                "func": self._safe_health,
                "kwargs": {},
            })
        return services

    def _safe_health(self):
        if not (self._enabled and self._daily_report) or not DAILY_LOCK.acquire(blocking=False):
            return
        try:
            from pathlib import Path
            from . import daily
            old = self.get_data(DAILY_KEY) or {}
            if old.get("time", "")[:10] == self._now()[:10]:
                return
            row = daily.collect(Path("/config/user.db"))
            sweep = self.get_data("last_full_summary") or self.get_data(REPORT_KEY) or {}
            current = self.get_data(COMPLETION_KEY) if self._completion_review else {}
            if self._completion_review:
                try:
                    from . import receipts
                    row["source_problems"] = receipts.source_problems(Path("/config/user.db"))
                except Exception:
                    row["source_problems"] = None
            row["summary"] = daily.summary(row, old, sweep, current or {})
            self.save_data(DAILY_KEY, row)
            if self._notify:
                self.post_message(mtype=None, title="MoviePilot 每日运行报告", text=row["summary"])
        except Exception as err:
            logger.warning(f"MPStageFixer：日报未完成（{type(err).__name__}）")
        finally:
            DAILY_LOCK.release()

    @staticmethod
    def _completion_summary(report):
        lines = [
            f"{report.get('time', '')}　新核或复查 {report.get('checked', 0)} 个任务"
            f"（{report.get('files', 0)} 个文件），资料待核 {report.get('metadata', 0)} 个。",
            f"待复查 {report.get('waiting', 0)}，近 7 天提醒 {report.get('alerts', 0)}，"
            f"本轮解除 {report.get('cleared', 0)}，排队 {report.get('pending', 0)}，"
            f"证据不足或服务未就绪 {report.get('incomplete', 0)}。",
            f"启用前完成的任务已汇总 {report.get('historical', 0)} 个，"
            f"其中 {report.get('historical_issues', 0)} 个文件存在待核项，仅统计。",
        ]
        if "video_alerts" in report:
            lines.insert(1, f"近 7 天待核任务中，入库链路 {report['video_alerts']}，"
                         f"仅资料 {report['metadata_alerts']}，上次提醒待重核 {report['unconfirmed']}。")
            lines.append(f"同集另有在库版本 {report['other_versions']} 个文件。"
                         f"本轮转入其他版本记录 {report['reclassified']} 个任务，"
                         f"退出观察 {report['retired']} 个任务，均不计为原任务成功。")
        if report.get("budget_deferred"):
            lines.append(f"本轮已达 Emby 查询上限，排队中有 {report['budget_deferred']} 个任务顺延。")
        lines.extend(report.get("details", [])[:10])
        if report.get("version_details"):
            lines.append("同集另有版本，原任务情况如下")
            lines.extend(report["version_details"][:5])
        return "\n".join(lines)

    def _safe_completion(self):
        if not (self._enabled and self._completion_review) or not COMPLETION_LOCK.acquire(blocking=False):
            return
        try:
            from . import completion

            previous = self.get_data(COMPLETION_STATE) or {}
            activation = self.get_data(COMPLETION_START) or {}
            if not activation.get("at"):
                activation = {"at": self._activation}
                self.save_data(COMPLETION_START, activation)
            state, report, notices = completion.run(previous, self._completion_manual, activation["at"])
            report["time"] = self._now()
            self.save_data(COMPLETION_KEY, report)
            self.save_data(COMPLETION_STATE, state)
            logger.info(f"MPStageFixer：下载对账 {report['checked']} 个任务，"
                        f"待核 {report['alerts']}，证据不足 {report['incomplete']}")
            if self._notify and notices:
                title = ("入库资料待补" if all(line.startswith("【资料】") for line in notices)
                         else "下载已完成，请核对入库情况")
                self.post_message(mtype=None, title=title,
                                  text="\n".join(notices) + "\n仅提醒，未改动任务或媒体。")
        except Exception as err:
            # 网络异常有时带有 API 地址、凭据或下载路径，不转发原始文本。
            logger.warning(f"MPStageFixer：下载对账未完成（{type(err).__name__}），请核实服务配置和连通性")
        finally:
            COMPLETION_LOCK.release()

    def stop_service(self) -> None:
        """停止插件后台服务并释放资源。"""
        return None

    @eventmanager.register(EventType.TransferComplete)
    def on_transfer_complete(self, event: Event = None) -> None:
        """整理入库完成后延迟定向复查目标目录，尽快修复暂存残留。"""
        if not self._enabled or not self._quick_check:
            return
        data = getattr(event, "event_data", None)
        # V3 的整理完成事件经持久化投递，event_data 是字典，transferinfo 可能也是字典
        if isinstance(data, dict):
            info = data.get("transferinfo")
        else:
            info = getattr(data, "transferinfo", None) if data is not None else None
        if isinstance(info, dict):
            from types import SimpleNamespace  # pylint: disable=import-outside-toplevel

            target = info.get("target_diritem")
            info = SimpleNamespace(
                success=info.get("success", False),
                target_diritem=SimpleNamespace(**target) if isinstance(target, dict) else target,
            )
        if info is None or not getattr(info, "success", False):
            return
        diritem = getattr(info, "target_diritem", None)
        path = getattr(diritem, "path", None) if diritem is not None else None
        if not path:
            return
        dir_path = self._normalize_115_dir(str(path))
        if not dir_path:
            return
        self._schedule_quick_check(dir_path)

    def _schedule_quick_check(self, dir_path: str, retries: int = 0) -> None:
        """相同目录由宿主按任务 ID 替换，从最后一次整理起计算等待时间。"""
        job_id = "quick-" + hashlib.md5(dir_path.encode("utf-8")).hexdigest()[:12]
        delay = QUICK_RETRY_SECONDS if retries else QUICK_DELAY_SECONDS
        kwargs = {"dir_path": dir_path}
        if retries:
            job_id += f"-r{retries}"
            kwargs["retries"] = retries
        try:
            scheduled = add_plugin_once_job(
                self.__class__.__name__,
                job_id,
                self._run_quick_check,
                name="mp-stage 定向复查（重排）" if retries else "mp-stage 定向复查",
                delay_seconds=delay,
                func_kwargs=kwargs,
            )
        except Exception as err:
            logger.error(f"MPStageFixer：排队定向复查失败：{err}")
            return
        if not scheduled:
            logger.warning(f"MPStageFixer：定向复查未排入调度，交由定时扫描覆盖：{dir_path}")
        elif retries:
            logger.info(f"MPStageFixer：扫描任务占用中，{delay}s 后重试定向复查：{dir_path}")
        else:
            logger.info(f"MPStageFixer：已排队 {delay}s 后定向复查 {dir_path}")

    @eventmanager.register(EventType.PluginAction)
    def on_plugin_action(self, event: Event = None) -> None:
        """响应 /mpstage_fix 与 /mpstage_review 命令，立即执行对应任务。"""
        if not self._enabled:
            return
        event_data = getattr(event, "event_data", None)
        action = event_data.get("action") if event_data else None
        if action == "mpstage_review":
            if not self._review_enabled:
                return
            threading.Thread(
                target=self._run_review,
                kwargs={"source": "manual"},
                name="mpstagefixer-review",
                daemon=True,
            ).start()
            return
        if action != "mpstage_fix":
            return
        threading.Thread(
            target=self._safe_sweep,
            kwargs={"source": "manual"},
            name="mpstagefixer-manual",
            daemon=True,
        ).start()

    def _safe_sweep(self, source: str = "sweep") -> None:
        """全量扫描入口：吞掉异常避免影响调度器，并对失败（如 cookie 失效）告警。"""
        try:
            self._run_sweep(source=source)
        except Exception as err:
            logger.error(f"MPStageFixer：全量扫描失败：{err}")
            self._alert_error("全量扫描失败", err, force=source == "manual")

    def _alert_error(self, title: str, err: Exception, force: bool = False) -> None:
        """同一错误 24 小时内只通知一次；手动触发时总是通知。"""
        if not self._notify:
            return
        message = f"{type(err).__name__}: {err}"[:300]
        last = self.get_data(ERROR_ALERT_KEY) or {}
        import time as _time

        now = _time.time()
        if not force and last.get("message") == message and now - float(last.get("ts", 0)) < ERROR_ALERT_INTERVAL:
            return
        self.save_data(ERROR_ALERT_KEY, {"message": message, "ts": now})
        hint = "（可能是 P115Disk 的 115 cookie 失效）" if "cookie" in message.lower() else ""
        self.post_message(mtype=None, title=f"MP暂存残留修复：{title}", text=f"{message}{hint}")

    def _safe_review(self) -> None:
        """定时待复核判定入口，吞掉异常避免影响调度器。"""
        try:
            self._run_review(source="sweep")
        except Exception as err:
            logger.error(f"MPStageFixer：待复核判定失败：{err}")

    def _run_review(self, source: str = "sweep") -> Dict[str, Any]:
        """执行一轮待复核核验判定，保存报告并按需通知。

        仅 review.verify_task 判定可证实的任务会提交 applied；
        大小不符、目标缺失、不支持的步骤一律保留给人工。
        """
        if not REVIEW_LOCK.acquire(blocking=False):
            logger.info("MPStageFixer：已有待复核判定在运行，本次跳过")
            return {}
        try:
            from . import review

            report = review.run_review()
            report["time"] = self._now()
            report["source"] = source
            self._save_review_report(report)
            return report
        finally:
            REVIEW_LOCK.release()

    def _save_review_report(self, report: Dict[str, Any]) -> None:
        """保存最近判定报告；结果有变化或有限流时推送通知。"""
        old = self.get_data(REVIEW_KEY) or {}
        self.save_data(REVIEW_KEY, report)
        if not self._notify:
            return
        resolved = report.get("resolved", 0)
        unresolved = set(report.get("unresolved") or [])
        old_unresolved = set(old.get("unresolved") or [])
        if resolved <= 0 and unresolved == old_unresolved and not report.get("rate_limited"):
            return
        lines = [
            f"时间：{report.get('time', '-')}",
            f"待复核：{report.get('scanned', 0)}　自动判定：{resolved}"
            f"　留人工：{len(unresolved)}",
        ]
        if report.get("rate_limited"):
            lines.append("存储查询被限流，本轮中止，下轮自动重试")
        details = report.get("details") or []
        if details:
            lines.extend(details[:8])
        self.post_message(mtype=None, title="MP整理待复核判定", text="\n".join(lines))

    def _run_sweep(self, source: str = "sweep") -> Dict[str, Any]:
        """全量扫描媒体库并修复残留，返回并保存报告。"""
        if not RUN_LOCK.acquire(blocking=False):
            logger.info("MPStageFixer：已有扫描任务在运行，本次跳过")
            return {}
        try:
            from . import stagefix

            report: Dict[str, Any] = {
                "time": self._now(),
                "source": source,
                "fixed": 0,
                "dedup": 0,
                "failed": 0,
                "manual": 0,
                "findings": 0,
                "visited": 0,
                "details": [],
                "orphan_clean": self._orphan_clean,
                "orphan_quarantined": 0,
                # 旧键仅计永久删除，隔离数单独记录。
                "orphan_deleted": 0,
                "orphan_guard": 0,
            }
            client = stagefix.make_client()
            root_cid = stagefix.library_root_cid(client)
            reviewer = None
            if self._link_review:
                from . import linkreview
                try:
                    root = stagefix.ORPHAN_MEDIA_ROOT
                    address = linkreview.configured_address(stagefix.USER_DB, root)
                    if address:
                        reviewer = linkreview.Reviewer(root, address, client.to_id)
                except Exception as err:
                    logger.warning(f"MPStageFixer：无法初始化链接复核（{type(err).__name__}）")
            findings, visited, aborted = stagefix.walk(
                client, root_cid, self._max_dirs, observer=reviewer.observe if reviewer else None
            )
            report["visited"] = visited
            report["findings"] = len(findings)
            report["aborted"] = aborted or ""
            for finding in findings:
                logger.info(f"MPStageFixer：发现残留 {finding['path']} ({finding['size']} 字节)")
                try:
                    result, detail = stagefix.fix_one(client, finding)
                except stagefix.StageRateLimited as err:
                    report["aborted"] = "115 限流"
                    logger.warning(f"MPStageFixer：修复中遇 115 限流，本轮中止：{err}")
                    break
                report[result] = report.get(result, 0) + 1
                report["details"].append(f"[{result}] {finding['path']} → {detail}")
                if result == "fixed":
                    logger.info(f"MPStageFixer：已重建 {detail}")
                else:
                    logger.warning(f"MPStageFixer：[{result}] {detail}")
            if self._link_review:
                result = {"incomplete": True}
                if reviewer and not report.get("aborted") and not findings:
                    try:
                        result = reviewer.finish()
                    except Exception as err:
                        logger.warning(f"MPStageFixer：链接复核未完成（{type(err).__name__}）")
                report["links"] = result
                report["link_summary"] = linkreview.summary(result)
                report["details"].extend(f"115 链接失效 · {s}" for s in result.get("samples", []))
                report["details"].extend(f"未见关联 STRM · {s}" for s in result.get("unlinked_samples", []))
                logger.info(f"MPStageFixer：{report['link_summary']}")
            if self._orphan_clean:
                quarantined, o_guard, o_braked = stagefix.clean_orphan_sidecars(apply=True)
                report["orphan_quarantined"] = quarantined
                report["orphan_guard"] = o_guard
                report["orphan_braked"] = o_braked
                logger.info(f"MPStageFixer：{self._sidecar_summary(report)}")
            # 定时扫描只在有修复结果/异常时通知；手动触发总是回报
            self._save_and_notify(report, always=source == "manual")
            return report
        finally:
            RUN_LOCK.release()

    def _run_quick_check(self, dir_path: str, retries: int = 0) -> None:
        """定向复查单个网盘目录并修复其中的暂存残留；扫描占用时稍后重排。"""
        if not self._enabled or not self._quick_check:
            return
        if not RUN_LOCK.acquire(blocking=False):
            if retries >= QUICK_MAX_RETRIES:
                logger.info(f"MPStageFixer：扫描任务持续占用，定向复查交由定时扫描覆盖：{dir_path}")
                return
            self._schedule_quick_check(dir_path, retries + 1)
            return
        try:
            from . import stagefix

            client = stagefix.make_client()
            root_cid = stagefix.library_root_cid(client)
            cid = stagefix.resolve_dir_cid(client, root_cid, dir_path)
            if cid is None:
                logger.info(f"MPStageFixer：目录不存在或已改名，跳过定向复查：{dir_path}")
                return
            findings = stagefix.scan_one_dir(client, cid)
            report: Dict[str, Any] = {
                "time": self._now(),
                "source": "quick",
                "visited": 1,
                "findings": len(findings),
                "fixed": 0,
                "dedup": 0,
                "failed": 0,
                "manual": 0,
                "details": [],
                "orphan_quarantined": 0,
                "orphan_deleted": 0,
                "orphan_guard": 0,
            }
            for finding in findings:
                logger.info(f"MPStageFixer：发现残留 {finding['path']} ({finding['size']} 字节)")
                result, detail = stagefix.fix_one(client, finding)
                report[result] = report.get(result, 0) + 1
                report["details"].append(f"[{result}] {finding['path']} → {detail}")
            self._save_and_notify(report, always=False)
        except stagefix.StageRateLimited as err:
            logger.warning(f"MPStageFixer：定向复查遇 115 限流，交由定时扫描覆盖 {dir_path}：{err}")
        except Exception as err:
            logger.error(f"MPStageFixer：定向复查失败 {dir_path}：{err}")
            self._alert_error("定向复查失败", err)
        finally:
            RUN_LOCK.release()

    def _save_and_notify(self, report: Dict[str, Any], always: bool = True) -> None:
        """保存最近报告，并按需推送修复结果通知。"""
        if report.get("source") == "quick" and report.get("findings", 0) == 0:
            # 定向复查无残留时不覆盖全量扫描报告
            return
        self.save_data(REPORT_KEY, report)
        if self._daily_report and report.get("source") != "quick":
            data = {k: report[k] for k in ("source", "time", "findings", "aborted") if k in report}
            data["links"] = {k: v for k, v in (report.get("links") or {}).items()
                             if k in ("matched", "scanned", "incomplete")}
            self.save_data("last_full_summary", data)
        if not self._notify:
            return
        interesting = (
            report.get("fixed", 0)
            + report.get("dedup", 0)
            + report.get("failed", 0)
            + report.get("manual", 0)
            + report.get("orphan_quarantined", 0)
        )
        review = report.get("links") or {}
        if review.get("confirmed") or review.get("held") or review.get("incomplete"):
            interesting += 1
        if report.get("orphan_braked") or report.get("aborted"):
            interesting += 1
        if not always and interesting <= 0:
            return
        lines = [
            f"时间：{report.get('time', '-')}",
            f"残留：{report.get('findings', 0)}　重建：{report.get('fixed', 0)}"
            f"　清理重复：{report.get('dedup', 0)}　失败：{report.get('failed', 0)}"
            f"　需人工：{report.get('manual', 0)}",
        ]
        details = report.get("details") or []
        if report.get("aborted"):
            lines.append(f"本轮扫描已中止：{report['aborted']}，下轮自动继续")
        sidecars = self._sidecar_summary(report)
        if sidecars:
            lines.append(sidecars)
        if report.get("link_summary"):
            lines.append(report["link_summary"])
        if details:
            lines.extend(details[:5])
        self.post_message(mtype=None, title="MP暂存残留修复", text="\n".join(lines))

    @staticmethod
    def _normalize_115_dir(path: str) -> Optional[str]:
        """把整理目标目录路径归一化为 115 网盘 /最近接收/... 路径。"""
        cleaned = path.strip().rstrip("/")
        for prefix in ("/115open/最近接收", "/最近接收"):
            if cleaned == prefix or cleaned.startswith(prefix + "/"):
                return "/最近接收" + cleaned[len(prefix):]
        return None

    @staticmethod
    def _now() -> str:
        """返回当前本地时间字符串。"""
        import datetime

        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
