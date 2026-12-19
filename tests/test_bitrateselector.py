"""码率优选 v1.4 补丁与巡检规划单测（宿主模块以桩替代）：python3 -m unittest discover tests"""
import enum
import importlib.util
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock, patch


def _stub(name, **attrs):
    module = sys.modules.get(name) or types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


class MediaType(enum.Enum):
    TV = "电视剧"
    MOVIE = "电影"


class _PluginBase:
    def __init__(self):
        self._data = {}
        self.messages = []

    def get_data(self, key):
        return self._data.get(key)

    def save_data(self, key, value):
        self._data[key] = value

    def post_message(self, **kwargs):
        self.messages.append(kwargs)


def _norm(raw):
    return {str(int(k)): int(v) for k, v in (raw or {}).items()} if isinstance(raw, dict) else {}


def _orig_prepare(subscribe, context, priority):
    return False


def _orig_pack_gate(subscribe, priority):
    return False


priority_mod = _stub(
    "app.application.subscription.priority",
    prepare_best_version_tv_candidate=_orig_prepare,
    should_prefer_full_pack_for_episode_best_version=_orig_pack_gate,
    is_full_best_version_enabled=lambda s: bool(getattr(s, "best_version_full", 0)),
    get_best_version_target_episodes=lambda s: list(range(1, (s.total_episode or 0) + 1)),
    get_downloaded_best_version_episodes=lambda s: [int(k) for k, v in _norm(s.episode_priority).items() if v > 0],
    get_episode_priority=lambda s: _norm(s.episode_priority),
    normalize_episode_priority=_norm,
)
for pkg in ("app", "app.application", "app.application.subscription", "app.chain", "app.db",
            "app.db.oper", "app.sdk", "app.schemas", "apscheduler", "apscheduler.triggers"):
    _stub(pkg)
_stub("app.application.subscription", priority=priority_mod)
_stub("app.chain.tmdb", TmdbChain=object)
_stub("app.chain.subscribe", SubscribeChain=object)
_stub("app.db.oper.subscribe", SubscribeOper=object)
_stub("app.plugins", _PluginBase=_PluginBase)
_stub("apscheduler.triggers.cron", CronTrigger=NS(from_crontab=lambda expr: expr))
_stub("app.sdk.events", Event=object, eventmanager=NS(register=lambda *_: (lambda f: f)))
_stub("app.sdk.logging", logger=NS(**{n: (lambda *a, **k: None) for n in ("info", "warning", "error", "debug")}))
_stub("app.sdk.media", Context=NS)
_stub("app.schemas.event", ResourceDownloadEventData=object, ResourceSelectionEventData=object)
_stub("app.schemas.media", resolve_media_identity=lambda media: (media.media_source, media.media_id))
_stub("app.schemas.types", ChainEventType=NS(ResourceSelection=1, ResourceDownload=2), EventType=NS(PluginAction=5, TransferComplete=6), MediaType=MediaType)

_ROOT = Path(__file__).resolve().parents[1] / "plugins.v3" / "bitrateselector"
_spec = importlib.util.spec_from_file_location(
    "bitrateselector", _ROOT / "__init__.py", submodule_search_locations=[str(_ROOT)])
bs = importlib.util.module_from_spec(_spec)
sys.modules["bitrateselector"] = bs
_spec.loader.exec_module(bs)
bs_library = sys.modules["bitrateselector.library"]


def make_plugin(**overrides):
    plugin = bs.BitrateSelector()
    plugin._enabled = True
    plugin._wash_enabled = True
    plugin._notify = True
    plugin._margin_percent = 15
    plugin._baselines = {}
    plugin._wash_marks = {}
    plugin._episode_runtimes = lambda media, season: {ep: 45 for ep in range(1, 26)}
    plugin._library_episode_minutes = lambda media, season: {}
    for key, value in overrides.items():
        setattr(plugin, key, value)
    return plugin


def make_subscribe(**kw):
    base = dict(id=124, name="玫瑰战争", year="2026", season=1, type="电视剧", best_version=1,
                best_version_full=0, total_episode=25, media_source="themoviedb", media_id="299276",
                episode_priority={str(e): 100 for e in range(1, 26)})
    base.update(kw)
    return NS(**base)


def make_pack(size_gb, pri=100, title="War of Thorns S01 2160p Pack"):
    return NS(
        torrent_info=NS(size=size_gb * 1024 ** 3, title=title, pri_order=pri),
        meta_info=NS(begin_season=1, begin_episode=None, end_episode=None, total_episode=None, episode_list=[]),
        media_info=NS(tmdb_id=299276, title="玫瑰战争", year="2026"),
        selected_episodes=None,
        allowed_episodes=None,
    )


class PatchLifecycleTest(unittest.TestCase):
    def tearDown(self):
        make_plugin()._remove_wash_patch()
        priority_mod.should_prefer_full_pack_for_episode_best_version = _orig_pack_gate
        priority_mod.prepare_best_version_tv_candidate = _orig_prepare

    def test_apply_is_idempotent_and_removable(self):
        plugin = make_plugin()
        plugin._apply_wash_patch()
        plugin._apply_wash_patch()  # 重复加载（如升级重启）不叠加包装
        gate = priority_mod.should_prefer_full_pack_for_episode_best_version
        self.assertTrue(gate._bitrateselector_wrapper)
        self.assertIs(gate._bitrateselector_original, _orig_pack_gate)
        self.assertEqual(set(plugin._patch_status.values()), {"active"})
        plugin._remove_wash_patch()
        self.assertIs(priority_mod.should_prefer_full_pack_for_episode_best_version, _orig_pack_gate)
        self.assertIs(priority_mod.prepare_best_version_tv_candidate, _orig_prepare)

    def test_incompatible_signature_is_skipped_and_alerted_once(self):
        def changed(subscribe, priority, extra):
            return False
        priority_mod.should_prefer_full_pack_for_episode_best_version = changed
        plugin = make_plugin()
        plugin._apply_wash_patch()
        self.assertIs(priority_mod.should_prefer_full_pack_for_episode_best_version, changed)
        self.assertTrue(plugin._patch_status[bs.PATCH_PACK_GATE].startswith("incompatible"))
        self.assertEqual(plugin._patch_status[bs.PATCH_PREPARE], "active")
        plugin._apply_wash_patch()
        self.assertEqual(len(plugin.messages), 1)

    def test_watchdog_reapplies_after_override(self):
        plugin = make_plugin()
        plugin._apply_wash_patch()
        priority_mod.should_prefer_full_pack_for_episode_best_version = _orig_pack_gate
        plugin._patch_watchdog()
        self.assertTrue(priority_mod.should_prefer_full_pack_for_episode_best_version._bitrateselector_wrapper)


class PackGateTest(unittest.TestCase):
    def setUp(self):
        self.plugin = make_plugin()
        self.plugin._apply_wash_patch()

    def tearDown(self):
        self.plugin._remove_wash_patch()

    def _policy_loop(self, subscribe, contexts):
        """模拟核心 policy 循环：局部变量 context + 只传 priority 调门槛。"""
        accepted = []
        for context in contexts:
            if priority_mod.should_prefer_full_pack_for_episode_best_version(
                    subscribe, context.torrent_info.pri_order):
                accepted.append(context)
        return accepted

    def test_high_bitrate_pack_admitted_after_wash_admit(self):
        subscribe = make_subscribe(episode_priority={**{str(e): 100 for e in range(1, 26)}, "6": 99})
        self.plugin._baselines = {"themoviedb:299276:1": {"episodes": {str(e): 4.0 for e in range(1, 26)}}}
        pack = make_pack(60)  # 60GB / 25×45min ≈ 7.6Mbps，领先基线 4.0 超 15%
        self.assertTrue(priority_mod.prepare_best_version_tv_candidate(subscribe, pack, 100))
        self.assertEqual(self._policy_loop(subscribe, [pack]), [pack])

    def test_low_bitrate_pack_still_rejected(self):
        subscribe = make_subscribe()
        self.plugin._baselines = {"themoviedb:299276:1": {"episodes": {str(e): 20.0 for e in range(1, 26)}}}
        pack = make_pack(60)
        self.assertFalse(priority_mod.prepare_best_version_tv_candidate(subscribe, pack, 100))
        self.assertEqual(self._policy_loop(subscribe, [pack]), [])

    def test_unmarked_pack_falls_back_to_core(self):
        self.assertEqual(self._policy_loop(make_subscribe(), [make_pack(60)]), [])

    def test_stale_mark_with_reused_id_ignored(self):
        pack = make_pack(60)
        self.plugin._wash_marks[id(pack)] = (time.time(), "another torrent", {5})
        self.assertEqual(self._policy_loop(make_subscribe(), [pack]), [])

    def test_full_mode_never_widened(self):
        pack = make_pack(60)
        self.plugin._mark_wash_candidate(pack, [5])
        self.assertEqual(self._policy_loop(make_subscribe(best_version_full=1), [pack]), [])


class InspectPlanningTest(unittest.TestCase):
    def test_plan_demotions(self):
        now = 1_000_000
        priority = {"1": 100, "2": 100, "3": 94, "4": 100, "5": 100}
        baselines = {"1": 5.0, "2": 5.0, "3": 5.0, "5": 5.0}
        records = {"5": {"cooldown": now + 10}}
        demote, pending, skipped = bs.BitrateSelector._plan_demotions(
            priority, [1, 2, 3, 4, 5, 9], baselines, records, now, budget=1)
        self.assertEqual(demote, [1])          # 预算 1
        self.assertEqual(pending, [3])         # 已在待洗
        self.assertEqual(skipped, [2, 4, 5, 9])  # 超预算 / 缺基线 / 冷却 / 未下载

    def test_plan_restores(self):
        now = 1_000_000
        ttl = bs.INSPECT_DEMOTE_TTL_SECONDS
        records = {
            "1": {"ts": now - ttl - 1},   # 超时仍 99 → 恢复
            "2": {"ts": now - 60},        # 未超时 → 保留
            "3": {"ts": now - 60},        # 已洗成 100 → 清理
            "4": {"cooldown": now - 1},   # 冷却到期 → 清理
            "5": {"cooldown": now + 99},  # 冷却中 → 保留
        }
        restore, finished = bs.BitrateSelector._plan_restores(
            {"1": 99, "2": 99, "3": 100, "4": 100, "5": 100}, records, now)
        self.assertEqual(restore, [1])
        self.assertEqual(sorted(finished), [3, 4])


class MatchSubscribeTest(unittest.TestCase):
    def test_year_and_exact_match(self):
        plugin = make_plugin()
        subs = [make_subscribe(id=1, name="遮天", year="2023"), make_subscribe(id=2, name="遮天", year="2026")]
        self.assertEqual(plugin._match_subscribe_id("遮天 (2026)", 1, subs).id, 2)

    def test_ambiguous_fuzzy_rejected(self):
        plugin = make_plugin()
        subs = [make_subscribe(id=1, name="蓝色星球", year=""), make_subscribe(id=2, name="蓝色星球2", year="")]
        self.assertEqual(plugin._match_subscribe_id("蓝色星球 (2001)", 1, subs).id, 1)
        self.assertIsNone(plugin._match_subscribe_id("星球", 1, subs))




def _notice(media="玫瑰战争 S01", drop_ver="OurTV · Vivid HDR", drop_rate=4.8,
            keep_ver="ADWeb · HDR10", keep_rate=14.9):
    return {"media": media, "drop_ver": drop_ver, "drop_rate": drop_rate,
            "keep_ver": keep_ver, "keep_rate": keep_rate}


class NoticeTest(unittest.TestCase):
    def test_same_pair_notified_once_despite_bitrate_jitter(self):
        plugin = make_plugin()
        self.assertEqual(len(plugin._dedupe_notices([_notice()])), 1)
        self.assertEqual(plugin._dedupe_notices([_notice(keep_rate=14.8)]), [])
        self.assertEqual(len(plugin._dedupe_notices([_notice(media="折月亮 S01")])), 1)

    def test_expired_entry_notifies_again(self):
        plugin = make_plugin()
        key = "玫瑰战争 S01|OurTV · Vivid HDR|ADWeb · HDR10"
        plugin.save_data(bs.SELECTION_NOTICE_KEY, {key: time.time() - bs.SELECTION_NOTICE_TTL_SECONDS - 1})
        self.assertEqual(len(plugin._dedupe_notices([_notice()])), 1)

    def test_render_grouped(self):
        text = bs.BitrateSelector._render_selection_notice([
            _notice(), _notice(drop_ver="CHDWEB", drop_rate=7.0),
            _notice(media="折月亮 S01", drop_ver="A", drop_rate=3.0, keep_ver="B", keep_rate=9.0),
        ])
        self.assertEqual(text, (
            "玫瑰战争 S01\n"
            "✅ 保留 ADWeb · HDR10　14.9 Mbps\n"
            "⛔ 淘汰 OurTV · Vivid HDR　4.8 Mbps（低 68%）\n"
            "⛔ 淘汰 CHDWEB　7.0 Mbps（低 53%）\n\n"
            "折月亮 S01\n"
            "✅ 保留 B　9.0 Mbps\n"
            "⛔ 淘汰 A　3.0 Mbps（低 67%）"))

    def test_effect_tokens_deduped(self):
        self.assertEqual(bs.BitrateSelector._dedupe_effect_tokens("HDR10 HDR"), "HDR10")
        self.assertEqual(bs.BitrateSelector._dedupe_effect_tokens("Vivid HDR"), "Vivid HDR")
        self.assertEqual(bs.BitrateSelector._dedupe_effect_tokens("DV HDR10 HDR"), "DV HDR10")
        label = bs.BitrateSelector._notify_version_label(
            NS(meta_info=NS(resource_team="ADWeb", resource_effect="HDR10 HDR"), torrent_info=NS(title="x")))
        self.assertEqual(label, "ADWeb · HDR10")


class InspectCommandTest(unittest.TestCase):
    def test_command_runs_inspect_and_reports_clean(self):
        plugin = make_plugin(_inspect_enabled=True, _inspect_days=30, _inspect_min_mbps=8.0)
        plugin._safe_low_bitrate_inspect = lambda: {"success": True, "low": 0, "triggered": []}
        threads = []
        original = bs.threading.Thread

        class _Sync:
            def __init__(self, target, **_):
                self.target = target

            def start(self):
                threads.append(self)
                self.target()

        bs.threading.Thread = _Sync
        try:
            plugin.on_plugin_action(NS(event_data={"action": "bitrate_inspect"}))
        finally:
            bs.threading.Thread = original
        self.assertEqual(len(threads), 1)
        self.assertIn("无需处理", plugin.messages[-1]["text"])
        self.assertFalse(plugin._inspect_lock.locked())

    def test_other_action_ignored_and_disabled_reported(self):
        plugin = make_plugin(_inspect_enabled=False)
        plugin.on_plugin_action(NS(event_data={"action": "mpstage_fix"}))
        self.assertEqual(plugin.messages, [])
        plugin.on_plugin_action(NS(event_data={"action": "bitrate_inspect"}))
        self.assertIn("未启用", plugin.messages[-1]["text"])

    def test_manual_and_scheduled_are_mutually_exclusive(self):
        plugin = make_plugin(_inspect_enabled=True)
        scheduled = next(job["func"] for job in plugin.get_service()
                         if job["id"] == "BitrateSelectorLowBitrateInspect")
        event = NS(event_data={"action": "bitrate_inspect"})
        plugin._safe_low_bitrate_inspect = Mock(return_value={"success": True, "low": 0})
        with patch.object(bs.threading, "Thread") as thread:
            plugin.on_plugin_action(event)
            try:
                self.assertFalse(scheduled()["success"])
                plugin._safe_low_bitrate_inspect.assert_not_called()
            finally:
                thread.call_args.kwargs["target"]()
            plugin._safe_low_bitrate_inspect.assert_called_once()
            thread.reset_mock()
            plugin._safe_low_bitrate_inspect.side_effect = lambda: plugin.on_plugin_action(event)
            scheduled()
            thread.assert_not_called()
            self.assertIn("已有巡检", plugin.messages[-1]["text"])
        self.assertFalse(plugin._inspect_lock.locked())

    def test_failed_thread_start_and_failed_schedule_release_lock(self):
        plugin = make_plugin(_inspect_enabled=True)
        with patch.object(bs.threading, "Thread") as thread:
            thread.return_value.start.side_effect = RuntimeError("start")
            with self.assertRaises(RuntimeError):
                plugin.on_plugin_action(NS(event_data={"action": "bitrate_inspect"}))
        self.assertFalse(plugin._inspect_lock.locked())
        plugin._safe_low_bitrate_inspect = Mock(side_effect=RuntimeError("job"))
        with self.assertRaises(RuntimeError):
            plugin._scheduled_low_bitrate_inspect()
        self.assertFalse(plugin._inspect_lock.locked())


class InspectSizeCacheTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name) / "玫瑰战争 (2026)" / "Season 1"
        folder.mkdir(parents=True)
        self.info = folder / "S01E01-mediainfo.json"
        self.strm = folder / "S01E01.strm"
        self.info.write_text(json.dumps([{"MediaSourceInfo": {
            "RunTimeTicks": 2700 * 10_000_000, "Size": 1700000000}}]))
        self.strm.write_text("http://example.invalid/1")
        self.plugin = make_plugin(_inspect_enabled=True, _library_root=tmp.name)
        self.plugin._safe_repair_missing_records = Mock()
        self.plugin._write_episode_priority = Mock()
        self.search = Mock()
        for name, obj in (("SubscribeOper", lambda: NS(list=lambda: [make_subscribe()])),
                          ("SubscribeChain", lambda: NS(search=self.search)),
                          ("SEED_VERIFY_INTERVAL_SECONDS", 0)):
            change = patch.object(bs_library, name, obj)
            change.start()
            self.addCleanup(change.stop)
        opener = patch.object(bs_library.urllib.request, "urlopen", return_value=self.response())
        self.http = opener.start()
        self.addCleanup(opener.stop)

    @staticmethod
    def response(length="1700000000", status=200, **extra):
        headers = {"Content-Length": length, **extra}
        result = MagicMock()
        result.__enter__.return_value = NS(status=status, headers=headers)
        return result

    def test_success_reused_only_within_round_preserves_budget_and_decisions(self):
        with patch.object(bs_library.logger, "info") as log:
            result = self.plugin._scheduled_low_bitrate_inspect()
        self.assertEqual((result["low"], self.search.call_count), (1, 1))
        self.plugin._write_episode_priority.assert_called_once_with("124", {"1": 99})
        self.assertEqual(self.plugin._seed_verify_budget, bs.SEED_VERIFY_MAX_PER_RUN - 1)
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.http.call_args.args[0].get_method(), "HEAD")
        self.assertIn("复用 1 次", str(log.call_args_list))
        self.assertNotIn("example.invalid", str(log.call_args_list))
        self.assertIsNone(bs_library._inspect_sizes.get())
        self.plugin._scheduled_low_bitrate_inspect()
        self.assertEqual(self.http.call_count, 2)
        self.plugin._safe_seed_baselines()
        self.assertEqual(self.http.call_count, 3)

    def test_failed_head_retried_and_low_sidecar_fallback_preserved(self):
        self.http.side_effect = OSError("unavailable")
        result = self.plugin._scheduled_low_bitrate_inspect()
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual((result["low"], self.search.call_count), (1, 1))
        self.plugin._write_episode_priority.assert_called_once_with("124", {"1": 99})

    def test_incomplete_or_ambiguous_response_never_cached(self):
        for response in (self.response(None), self.response("unknown"), self.response("0"),
                         self.response("-1"), self.response(status=206),
                         self.response(**{"Content-Range": "bytes 0-99/1000"}),
                         self.response(**{"Content-Type": "text/html; charset=utf-8"}),
                         self.response(**{"Content-Type": "application/json"}),
                         self.response(**{"Transfer-Encoding": "chunked"})):
            with self.subTest(response=response):
                self.http.reset_mock()
                self.http.side_effect = [response, self.response()]
                self.plugin._scheduled_low_bitrate_inspect()
                self.assertEqual(self.http.call_count, 2)

    def test_missing_runtime_never_reuses_unverified_size(self):
        self.info.write_text(json.dumps([{"MediaSourceInfo": {"Bitrate": 4500000}}]))
        self.plugin._scheduled_low_bitrate_inspect()
        self.assertEqual(self.http.call_count, 2)

    def test_distinct_files_with_identical_strm_content_are_checked_separately(self):
        (self.info.parent / "S01E02-mediainfo.json").write_bytes(self.info.read_bytes())
        (self.info.parent / "S01E02.strm").write_bytes(self.strm.read_bytes())
        self.plugin._scheduled_low_bitrate_inspect()
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.plugin._seed_verify_budget, bs.SEED_VERIFY_MAX_PER_RUN - 2)

    def test_file_changed_during_request_not_cached(self):
        for path in (self.info, self.strm):
            with self.subTest(name=path.name):
                def change(*args, **kwargs):
                    path.write_bytes(path.read_bytes())
                    os.utime(path, (time.time() - 120, time.time() - 120))
                    return self.response()

                self.http.reset_mock()
                self.http.side_effect = change
                self.plugin._scheduled_low_bitrate_inspect()
                self.assertEqual(self.http.call_count, 2)

    def test_content_change_invalidates_even_with_identical_reported_stat(self):
        scan = self.plugin._scan_low_bitrate_items

        def change_then_scan(cutoff):
            self.strm.write_text("http://example.invalid/2")
            return scan(cutoff)

        self.plugin._scan_low_bitrate_items = change_then_scan
        with patch.object(bs_library._InspectSizes, "signature", return_value=("unchanged",)):
            self.plugin._scheduled_low_bitrate_inspect()
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.http.call_args.args[0].full_url, "http://example.invalid/2")

    def test_exception_resets_round(self):
        self.plugin._scan_low_bitrate_items = Mock(side_effect=RuntimeError("interrupted"))
        self.assertFalse(self.plugin._scheduled_low_bitrate_inspect()["success"])
        self.assertIsNone(bs_library._inspect_sizes.get())
        self.assertFalse(self.plugin._inspect_lock.locked())


class SeedVerifyTest(unittest.TestCase):
    """复现玫瑰战争：换版后边车 mediainfo 未刷新，基线停在 4Mbps、下限被误清。"""

    def setUp(self):
        import json
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.season = Path(self.tmp.name) / "玫瑰战争 (2026)" / "Season 1"
        self.season.mkdir(parents=True)
        runtime_ticks = 45 * 60 * 10_000_000
        for ep, sidecar_mbps in ((5, 5.18), (14, 14.72), (22, 4.03)):
            stem = f"玫瑰战争 - S01E{ep:02d} - 第 {ep} 集"
            (self.season / f"{stem}-mediainfo.json").write_text(json.dumps([{"MediaSourceInfo": {
                "RunTimeTicks": runtime_ticks,
                "MediaStreams": [{"Type": "Video", "BitRate": int(sidecar_mbps * 1_000_000)}]}}]))
            (self.season / f"{stem}.strm").write_text(f"http://nas/{ep}")
        # E5、E22 实际已是约 15Mbps 的新版本；E14 未换版
        self.sizes = {"5": 15.2, "22": 15.0, "14": 14.72}

    def tearDown(self):
        self.tmp.cleanup()

    def _plugin(self):
        plugin = make_plugin()
        plugin._baselines = {"themoviedb:299276:1": {
            "episodes": {"5": 5.18, "14": 14.72, "22": 4.03},
            "ep_floors": {"22": [15.01, time.time() - 3600]},
        }}
        sizes = self.sizes

        def remote_size(info_path):
            ep = str(int(info_path.name.split("S01E")[1][:2]))
            return True, int(sizes[ep] * 1_000_000 / 8 * 45 * 60)

        plugin._strm_remote_size = remote_size
        plugin._seed_verify_budget = 10
        bs_library.SEED_VERIFY_INTERVAL_SECONDS = 0
        return plugin

    def test_stale_sidecar_corrected_by_actual_file(self):
        plugin = self._plugin()
        seeded, corrected = plugin._seed_subscription_baseline(make_subscribe(), Path(self.tmp.name))
        entry = plugin._baselines["themoviedb:299276:1"]
        self.assertAlmostEqual(entry["episodes"]["5"], 15.2, places=1)
        self.assertAlmostEqual(entry["episodes"]["22"], 15.0, places=1)
        self.assertEqual(entry["episodes"]["14"], 14.72)
        self.assertNotIn("22", entry["ep_floors"])
        self.assertEqual((seeded, corrected), (0, 2))

    def test_floor_kept_when_verification_fails(self):
        plugin = self._plugin()
        plugin._strm_remote_size = lambda info_path: (True, None)
        plugin._seed_subscription_baseline(make_subscribe(), Path(self.tmp.name))
        entry = plugin._baselines["themoviedb:299276:1"]
        self.assertIn("22", entry["ep_floors"])
        self.assertEqual(entry["episodes"]["22"], 4.03)


class RecordBaselineTest(unittest.TestCase):
    """复现多喜一家人 E06：10.4GB 整季包只为 E06 下载，旧版按单集估出 30Mbps 虚高下限。"""

    def test_pack_for_single_episode_uses_pack_coverage(self):
        plugin = make_plugin()
        plugin._baselines = {"themoviedb:1:1": {"episodes": {"6": 1.5}}}
        size = int(10.4 * 1024 ** 3)
        ctx = NS(
            torrent_info=NS(size=size, title="Still.a.Family.S01.HHWEB", pri_order=100),
            meta_info=NS(begin_season=1, episode_list=[]),
            media_info=NS(media_source="themoviedb", media_id="1", tmdb_id=1, title="多喜一家人", year="2026"),
        )
        plugin._record_wash_baseline(NS(context=ctx, episodes={6}))
        entry = plugin._baselines["themoviedb:1:1"]
        pack_rate = size * 8 / (25 * 45 * 60) / 1_000_000   # 全季 25 集各 45 分钟
        self.assertAlmostEqual(entry["episodes"]["6"], round(pack_rate, 2), places=2)
        self.assertFalse(entry.get("ep_floors"))
        single_ep_rate = size * 8 / (45 * 60) / 1_000_000
        self.assertGreater(single_ep_rate, 30)   # 旧算法的虚高值

    def test_old_floors_migrated_once(self):
        plugin = make_plugin()
        plugin._baselines = {"k": {"episodes": {"6": 8.0}, "ep_floors": {"6": [30.27, time.time()]},
                                   "full_floor": [20.0, time.time()]}}
        plugin._migrate_inflated_floors()
        self.assertEqual(plugin._baselines["k"]["ep_floors"], {})
        self.assertNotIn("full_floor", plugin._baselines["k"])
        plugin._baselines["k"]["ep_floors"] = {"7": [12.0, time.time()]}
        plugin._migrate_inflated_floors()   # 第二次不再清除新记录的下限
        self.assertIn("7", plugin._baselines["k"]["ep_floors"])


class MisparsedPackTest(unittest.TestCase):
    """复现谷雨：20GB 整季包被识别为仅 E01，估出 62.6Mbps 后以「洗版升级」下载。"""

    TITLE = "[TV Series/HD]The Silent Storm S01 2026 2160p YK WEB-DL H265 AAC-ADWeb"
    DESC = "谷雨/The Silent Storm | 4K | 集数：E01-E30（共30集）"

    def _ctx(self, title=None, desc=None, size_gb=20.12, eps=(1,)):
        return NS(
            torrent_info=NS(size=int(size_gb * 1024 ** 3), title=title or self.TITLE,
                            description=self.DESC if desc is None else desc, pri_order=100),
            meta_info=NS(begin_season=1, begin_episode=1, end_episode=None, total_episode=None,
                         episode_list=list(eps)),
            media_info=NS(tmdb_id=279155, title="谷雨", year="2026",
                          media_source="themoviedb", media_id="279155"),
            selected_episodes=None, allowed_episodes=None,
        )

    def test_title_range_parsing(self):
        rng = bs.BitrateSelector._title_episode_range
        self.assertEqual(rng(NS(title="x", description="集数：E01-E30（共30集）")), set(range(1, 31)))
        self.assertEqual(rng(NS(title="Show 全24集", description="")), set(range(1, 25)))
        self.assertEqual(rng(NS(title="Show 第1-12集", description="")), set(range(1, 13)))
        self.assertEqual(rng(NS(title="Show S01E05 2160p WEB-DL H265-ADWeb", description="")), set())

    def test_estimate_uses_title_range(self):
        plugin = make_plugin()
        plugin._episode_runtimes = lambda media, season: {ep: 45 for ep in range(1, 31)}
        mbps, _ = plugin._estimate_bitrate_ex(self._ctx(), {1})
        self.assertAlmostEqual(mbps, 20.12 * 1024 ** 3 * 8 / (30 * 45 * 60) / 1e6, places=2)

    def test_wash_rejects_misparsed_pack(self):
        plugin = make_plugin()
        plugin._episode_runtimes = lambda media, season: {ep: 45 for ep in range(1, 31)}
        plugin._baselines = {"themoviedb:279155:1": {"episodes": {str(e): 16.0 for e in range(1, 31)}}}
        subscribe = make_subscribe(id=122, name="谷雨", total_episode=30, media_id="279155",
                                   episode_priority={str(e): 96 for e in range(1, 31)})
        self.assertFalse(plugin._wash_admit(subscribe, self._ctx(), 100, lambda *a: True))

    def test_implausible_estimate_rejected_not_fallback(self):
        plugin = make_plugin()
        plugin._episode_runtimes = lambda media, season: {ep: 45 for ep in range(1, 31)}
        plugin._baselines = {"themoviedb:279155:1": {"episodes": {str(e): 16.0 for e in range(1, 31)}}}
        subscribe = make_subscribe(id=122, name="谷雨", total_episode=30, media_id="279155",
                                   episode_priority={str(e): 96 for e in range(1, 31)})
        ctx = self._ctx(desc="")  # 无任何范围线索
        mbps, source = plugin._estimate_bitrate_ex(ctx, {1})
        self.assertEqual((mbps, source), (None, "implausible"))
        self.assertFalse(plugin._wash_admit(subscribe, ctx, 100, lambda *a: True))

    def test_remux_not_capped(self):
        plugin = make_plugin()
        ctx = self._ctx(title="Blue.Planet.II.S01E01.2160p.BluRay.REMUX.HEVC", desc="", size_gb=40)
        mbps, source = plugin._estimate_bitrate_ex(ctx, {1})
        self.assertGreater(mbps, 50)
        self.assertNotEqual(source, "implausible")


class TransferBaselineTest(unittest.TestCase):
    """入库后按实际文件大小记录基线：复现谷雨 E01 被 801MB 低码版覆盖后的修正。"""

    def _event(self, size, name="谷雨 - S01E01 - 第 1 集.mkv", eps=(1,), file_count=1, success=True,
               files=None):
        eps = list(eps)
        return NS(
            transferinfo=NS(success=success, file_count=file_count, total_size=size,
                            target_item=NS(size=size, name=name), file_list_new=files or []),
            meta=NS(begin_season=1, begin_episode=eps[0] if eps else None, episode_list=eps),
            mediainfo=NS(type=MediaType.TV, tmdb_id=279155, media_source="themoviedb", media_id="279155"),
        )

    def _plugin(self):
        plugin = make_plugin()
        plugin._episode_runtimes = lambda media, season: {ep: 45 for ep in range(1, 31)}
        plugin._baselines = {"themoviedb:279155:1": {
            "episodes": {"1": 17.47, "2": 15.72},
            "ep_floors": {"1": [62.61, time.time()]},
        }}
        return plugin

    def test_actual_file_overrides_stale_baseline_and_floor(self):
        plugin = self._plugin()
        size = int(801.62 * 1024 ** 2)
        key, eps, mbps = plugin._record_transferred_baseline(self._event(size))
        self.assertEqual((key, eps), ("themoviedb:279155:1", [1]))
        self.assertAlmostEqual(mbps, size * 8 / (45 * 60) / 1e6, places=2)
        entry = plugin._baselines[key]
        self.assertEqual(entry["episodes"]["1"], mbps)
        self.assertEqual(entry["episodes"]["2"], 15.72)
        self.assertNotIn("1", entry["ep_floors"])
        self.assertIs(plugin.get_data(bs.WASH_BASELINES_KEY), plugin._baselines)

    def test_skips_unusable_events(self):
        plugin = self._plugin()
        big = 6 * 1024 ** 3
        self.assertIsNone(plugin._record_transferred_baseline(self._event(big, file_count=4)))
        self.assertIsNone(plugin._record_transferred_baseline(self._event(2048, name="x.strm")))
        self.assertIsNone(plugin._record_transferred_baseline(self._event(big, success=False)))
        self.assertIsNone(plugin._record_transferred_baseline(self._event(big, eps=())))
        self.assertIsNone(plugin._record_transferred_baseline(None))
        self.assertEqual(plugin._baselines["themoviedb:279155:1"]["episodes"]["1"], 17.47)

    def test_multi_file_pack_records_average(self):
        """复现走马上任：E36-E40 合集 5 个视频文件一次整理入库。"""
        plugin = self._plugin()
        plugin._episode_runtimes = lambda media, season: {ep: 45 for ep in range(1, 41)}
        size = int(5.16 * 1024 ** 3)
        files = [f"/media/走马上任/Season 1/走马上任 - S01E{e:02d}.mkv" for e in range(36, 41)]
        files.append("/media/走马上任/Season 1/走马上任 - S01E36.zh.srt")
        key, eps, mbps = plugin._record_transferred_baseline(
            self._event(size, name="Season 1", eps=range(36, 41), file_count=6, files=files))
        self.assertEqual(eps, [36, 37, 38, 39, 40])
        self.assertAlmostEqual(mbps, round(size * 8 / (5 * 45 * 60) / 1e6, 2))
        self.assertTrue(all(plugin._baselines[key]["episodes"][str(e)] == mbps for e in eps))

    def test_multi_file_count_mismatch_skipped(self):
        plugin = self._plugin()
        files = [f"/media/x/S01E{e:02d}.mkv" for e in (1, 2, 3)]
        self.assertIsNone(plugin._record_transferred_baseline(
            self._event(9 * 1024 ** 3, eps=(1, 2), file_count=3, files=files)))

    def test_handler_respects_switches(self):
        plugin = self._plugin()
        plugin._wash_enabled = False
        plugin.on_transfer_complete(NS(event_data=self._event(6 * 1024 ** 3)))
        self.assertEqual(plugin._baselines["themoviedb:279155:1"]["episodes"]["1"], 17.47)
        plugin._wash_enabled = True
        plugin.on_transfer_complete(NS(event_data=self._event(6 * 1024 ** 3)))
        self.assertAlmostEqual(plugin._baselines["themoviedb:279155:1"]["episodes"]["1"],
                               round(6 * 1024 ** 3 * 8 / 2700 / 1e6, 2))


class GraduationTest(unittest.TestCase):
    def test_plan_graduation(self):
        now = 1_000_000
        day = 86400
        priority = {"1": 96, "2": 96, "3": 96, "4": 100, "5": 94, "6": 0, "7": 96}
        baselines = {"1": 16.0, "2": 16.0, "3": 12.0, "4": 16.0, "5": 18.5, "6": 16.0, "7": 16.0}
        watch = {
            "1": {"ts": now - 3 * day - 1, "mbps": 16.0},   # 观察满 3 天、未提升 → 毕业
            "2": {"ts": now - 1 * day, "mbps": 16.0},       # 观察未满 → 继续
            "5": {"ts": now - 5 * day, "mbps": 15.0},       # 期间洗到 +23% → 重新计时
        }
        graduate, new_watch = bs.BitrateSelector._plan_graduation(
            priority, baselines, watch, now, 0.15, excluded={"7"})
        self.assertEqual(graduate, [1])
        self.assertEqual(new_watch["2"], watch["2"])
        self.assertEqual(new_watch["5"], {"ts": now, "mbps": 18.5})
        self.assertNotIn("3", new_watch)   # 码率未达标
        self.assertNotIn("4", new_watch)   # 已满分
        self.assertNotIn("6", new_watch)   # 未下载
        self.assertNotIn("7", new_watch)   # 巡检降级中

    def test_idle_reason(self):
        plugin = make_plugin()
        now = time.time()
        text = plugin._idle_reason(
            {"1": 100, "2": 100, "3": 100}, [1, 2, 9], {"1": 5.0}, {"1": {"cooldown": now + 86400}}, now)
        self.assertIn("E1 近期洗过未找到更好版本", text)
        self.assertIn("E2 缺码率基线", text)
        self.assertIn("E9 订阅无下载记录", text)


class MediainfoMetricTest(unittest.TestCase):
    def test_total_bitrate_includes_audio(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x-mediainfo.json"
            size = 6 * 1024 ** 3
            path.write_text(json.dumps([{"MediaSourceInfo": {
                "Size": size, "RunTimeTicks": 45 * 60 * 10_000_000, "Bitrate": 1,
                "MediaStreams": [{"Type": "Video", "BitRate": 15_000_000}]}}]))
            self.assertAlmostEqual(make_plugin()._mediainfo_bitrate_mbps(path),
                                   round(size * 8 / 2700 / 1e6, 2))
            path.write_text(json.dumps([{"MediaSourceInfo": {
                "MediaStreams": [{"Type": "Video", "BitRate": 15_000_000}]}}]))
            self.assertEqual(make_plugin()._mediainfo_bitrate_mbps(path), 15.0)


class LocalShadowTest(unittest.TestCase):
    def test_detects_and_alerts_once(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            os_path = Path(tmp) / "bitrateselector"
            os_path.mkdir()
            _stub("app.core", )
            _stub("app.core.config", settings=NS(PLUGIN_LOCAL_REPO_PATHS=tmp))
            plugin = make_plugin(plugin_name="码率优选")
            self.assertEqual(plugin._check_local_shadow(), [str(os_path)])
            plugin._check_local_shadow()
            self.assertEqual(len(plugin.messages), 1)
            os_path.rmdir()
            self.assertEqual(plugin._check_local_shadow(), [])


class StaleSidecarTest(unittest.TestCase):
    """边车码率与实际文件不符时改名为 .stale，等神医助手重新提取。"""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "Show - S01E01-mediainfo.json"
        self.path.write_text("{}")
        old = time.time() - 3 * 86400
        os.utime(self.path, (old, old))
        self.plugin = make_plugin()
        self.plugin._retire_budget = 2
        self.plugin._retired_sidecars = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_mismatch_renamed_to_stale(self):
        self.assertTrue(self.plugin._retire_stale_sidecar(self.path, 5.1, 15.0))
        self.assertFalse(self.path.exists())
        self.assertTrue(self.path.with_name(self.path.name + ".stale").exists())
        self.assertEqual(self.plugin._retire_budget, 1)

    def test_small_difference_kept(self):
        self.assertFalse(self.plugin._retire_stale_sidecar(self.path, 14.0, 15.0))
        self.assertTrue(self.path.exists())

    def test_fresh_sidecar_kept(self):
        os.utime(self.path, None)
        self.assertFalse(self.plugin._retire_stale_sidecar(self.path, 5.1, 15.0))
        self.assertTrue(self.path.exists())

    def test_budget_exhausted_kept(self):
        self.plugin._retire_budget = 0
        self.assertFalse(self.plugin._retire_stale_sidecar(self.path, 5.1, 15.0))
        self.assertTrue(self.path.exists())


class LibraryPresenceTest(unittest.TestCase):
    """复现尚公主 E26：订阅无下载记录、库里也没有文件，却因残留基线被当成已有集比码率而补不回来。"""

    def _sub(self):
        prio = {str(e): 100 for e in range(1, 41)}
        prio.pop("26")
        return make_subscribe(id=114, name="尚公主", total_episode=40, media_id="114",
                              episode_priority=prio)

    def _ctx(self, eps):
        return NS(
            torrent_info=NS(size=int(2 * 1024 ** 3), title="Shang Gong Zhu S01E26 2160p WEB-DL", pri_order=100),
            meta_info=NS(begin_season=1, begin_episode=eps[0], end_episode=None, total_episode=None,
                         episode_list=list(eps)),
            media_info=NS(tmdb_id=114, title="尚公主", year="2026", media_source="themoviedb", media_id="114"),
            selected_episodes=None, allowed_episodes=None,
        )

    def _plugin(self, present):
        plugin = make_plugin()
        plugin._episode_runtimes = lambda media, season: {ep: 45 for ep in range(1, 41)}
        plugin._baselines = {"themoviedb:114:1": {"episodes": {str(e): 15.0 for e in range(1, 41)}}}
        plugin._library_present_episodes = lambda subscribe: present
        return plugin

    def test_really_missing_episode_admitted_despite_stale_baseline(self):
        plugin = self._plugin(present=set(range(1, 41)) - {26})
        # 约 6Mbps 的单集，远低于残留基线 15Mbps，但库里没有 E26，应按补缺放行
        self.assertTrue(plugin._wash_admit(self._sub(), self._ctx([26]), 100, lambda *a: False))

    def test_episode_in_library_without_record_still_compared(self):
        plugin = self._plugin(present=set(range(1, 41)))
        # 库里已有 E26：仍按基线比较，低码不放行
        self.assertFalse(plugin._wash_admit(self._sub(), self._ctx([26]), 100, lambda *a: True))

    def test_unknown_library_keeps_old_behavior(self):
        plugin = self._plugin(present=None)
        self.assertFalse(plugin._wash_admit(self._sub(), self._ctx([26]), 100, lambda *a: True))

    def test_present_episodes_scan(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            season = Path(tmp) / "国产剧" / "尚公主 (2026)" / "Season 1"
            season.mkdir(parents=True)
            for e in (1, 2, 25, 27):
                (season / f"尚公主 (2026) - S01E{e:02d} - 第 {e} 集.strm").write_text("x")
            (season / "尚公主 (2026) - S01E26 - 第 26 集-mediainfo.json").write_text("{}")
            (season / "尚公主 (2026) - S01E03-E04.mkv").write_text("x")
            plugin = make_plugin(_library_root=tmp, _present_cache={})
            got = plugin._library_present_episodes(make_subscribe(name="尚公主", year="2026", season=1))
            self.assertEqual(got, {1, 2, 3, 4, 25, 27})


class WriteEpisodePriorityMergeTest(unittest.TestCase):
    """分集优先级写回只合并本次改动的集，不用旧快照覆盖核心新记的集。"""

    def test_merges_into_latest_instead_of_overwriting(self):
        store = {7: make_subscribe(id=7, episode_priority={"1": 100, "2": 87})}
        written = {}

        class FakeOper:
            def __init__(self, session):
                pass

            def get(self, sid):
                return store.get(sid)

            def update(self, sid, payload):
                written[sid] = payload

        class FakeSession:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def commit(self):
                pass

        # 插件读快照后，核心又记下了第 3 集
        store[7].episode_priority = {"1": 100, "2": 87, "3": 95}
        old_oper = bs_library.SubscribeOper
        session_mod = _stub("app.db.session", SessionFactory=FakeSession)
        bs_library.SubscribeOper = FakeOper
        try:
            bs_library.LibraryMixin._write_episode_priority(7, {"2": 100})
        finally:
            bs_library.SubscribeOper = old_oper
        self.assertEqual(written[7]["episode_priority"], {"1": 100, "2": 100, "3": 95})
        self.assertIsNotNone(session_mod)

    def test_empty_changes_skips_write(self):
        bs_library.LibraryMixin._write_episode_priority(7, {})


class RepairMissingRecordsTest(unittest.TestCase):
    """库里已有、订阅无记录的集补记为已下载。"""

    def test_plan_repair_only_present_and_unrecorded(self):
        sub = make_subscribe(total_episode=10, start_episode=0, note=[4, 5],
                             episode_priority={"1": 0, "4": 87, "5": 87, "6": 95, "7": 0})
        present = {1, 2, 3, 4, 5, 6, 9}
        self.assertEqual(bs_library.LibraryMixin._plan_repair(sub, present), [1, 2, 3, 9])

    def test_plan_repair_respects_start_episode(self):
        sub = make_subscribe(total_episode=20, start_episode=15, note=[], episode_priority={})
        self.assertEqual(bs_library.LibraryMixin._plan_repair(sub, {1, 15, 16}), [15, 16])

    def test_repair_writes_merged_priority_and_lack(self):
        sub = make_subscribe(id=9, name="华灯起", total_episode=6, start_episode=0, note=[5],
                             lack_episode=5, episode_priority={"5": 95, "6": 0})
        written = {}

        class FakeOper:
            def __init__(self, session=None):
                pass

            def list(self):
                return [sub]

            def get(self, sid):
                return sub

            def update(self, sid, payload):
                written[sid] = payload

        class FakeSession:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def commit(self):
                pass

        _stub("app.db.session", SessionFactory=FakeSession)
        old = bs_library.SubscribeOper
        bs_library.SubscribeOper = FakeOper
        try:
            plugin = make_plugin(_notify=False)
            plugin._library_present_episodes = lambda s: {1, 2, 3, 5}
            result = plugin._repair_missing_records()
        finally:
            bs_library.SubscribeOper = old
        self.assertEqual(result["repaired"], 3)
        self.assertEqual(written[9]["episode_priority"], {"1": 1, "2": 1, "3": 1, "5": 95, "6": 0})
        self.assertEqual(written[9]["lack_episode"], 2)


class SeedersGateTest(unittest.TestCase):
    """复现把黑夜点燃 E10-E12：码率高 35% 但只有 1 人做种的单集种子被选去洗版，挂了两天 0%。"""

    def _sub(self):
        return make_subscribe(id=108, name="把黑夜点燃", total_episode=12, media_id="288328",
                              episode_priority={str(e): 96 for e in range(1, 13)})

    def _ctx(self, eps, seeders, size_gb=4.3):
        return NS(
            torrent_info=NS(size=int(size_gb * 1024 ** 3), title="Ba Hei Ye Dian Ran S01E12 2160p LongWeb",
                            pri_order=100, seeders=seeders),
            meta_info=NS(begin_season=1, begin_episode=eps[0] if eps else None, end_episode=None,
                         total_episode=None, episode_list=list(eps)),
            media_info=NS(tmdb_id=288328, title="把黑夜点燃", year="2026", type=MediaType.TV,
                          media_source="themoviedb", media_id="288328"),
            selected_episodes=None, allowed_episodes=None,
        )

    def _plugin(self, present=None):
        plugin = make_plugin(_min_seeders=3)
        plugin._episode_runtimes = lambda media, season: {ep: 45 for ep in range(1, 13)}
        plugin._baselines = {"themoviedb:288328:1": {"episodes": {str(e): 10.0 for e in range(1, 13)}}}
        plugin._library_present_episodes = lambda subscribe: present
        return plugin

    def test_low_seeders_blocked_for_wash(self):
        self.assertFalse(self._plugin()._wash_admit(self._sub(), self._ctx([12], 1), 100, lambda *a: True))

    def test_enough_seeders_admitted(self):
        self.assertTrue(self._plugin()._wash_admit(self._sub(), self._ctx([12], 6), 100, lambda *a: False))

    def test_unknown_seeders_not_blocked(self):
        self.assertTrue(self._plugin()._wash_admit(self._sub(), self._ctx([12], 0), 100, lambda *a: False))
        self.assertTrue(self._plugin()._wash_admit(self._sub(), self._ctx([12], None), 100, lambda *a: False))

    def test_disabled_when_zero(self):
        plugin = self._plugin()
        plugin._min_seeders = 0
        self.assertTrue(plugin._wash_admit(self._sub(), self._ctx([12], 1), 100, lambda *a: False))

    def test_missing_episode_still_downloaded(self):
        plugin = self._plugin(present=set(range(1, 12)))
        prio = {str(e): 96 for e in range(1, 12)}
        sub = make_subscribe(id=108, name="把黑夜点燃", total_episode=12, media_id="288328",
                             episode_priority=prio)
        plugin._baselines = {"themoviedb:288328:1": {"episodes": {str(e): 10.0 for e in range(1, 12)}}}
        ctx = self._ctx([12], 1)
        self.assertTrue(plugin._wash_admit(sub, ctx, 100, lambda *a: False))
        self.assertEqual(ctx.allowed_episodes, {12})

    def test_full_mode_low_seeders_rejected(self):
        plugin = self._plugin()
        plugin._baselines = {"themoviedb:288328:1": {"full": 10.0}}
        sub = make_subscribe(id=108, total_episode=12, media_id="288328", best_version_full=1)
        pack = self._ctx([], 1, size_gb=57)
        pack.meta_info.begin_episode = None
        self.assertFalse(plugin._wash_admit(sub, pack, 100, lambda *a: True))
        pack.torrent_info.seeders = 14
        self.assertTrue(plugin._wash_admit(sub, pack, 100, lambda *a: False))

    def test_weak_candidate_cannot_eliminate_others(self):
        plugin = self._plugin()
        strong = self._ctx([12], 1, size_gb=5.0)
        healthy = self._ctx([12], 8, size_gb=3.0)
        kept, dropped, _ = plugin._drop_dominated_candidates([strong, healthy])
        self.assertEqual(len(kept), 2)
        self.assertFalse(dropped)
        strong.torrent_info.seeders = 9
        kept, dropped, _ = plugin._drop_dominated_candidates([strong, healthy])
        self.assertEqual(kept, [strong])


class CleanupSupersededTest(unittest.TestCase):
    """E10-E12 已由 UBWEB 整季包入库后，旧的 LongWeb 单集任务停在 0%，应自动清理。"""

    NOW = 1_800_000_000.0

    def _torrent(self, h, eps="E12", progress=0.0, season="S01", media_id="288328"):
        return NS(hash=h, progress=progress, downloader="qb", title=f"LongWeb {eps}", name="把黑夜点燃",
                  media=NS(media_source="themoviedb", media_id=media_id, season=season, episode=eps,
                           title="把黑夜点燃"))

    def _history(self, hours_ago, source="Subscribe|把黑夜点燃 S01"):
        from datetime import datetime
        date = datetime.fromtimestamp(self.NOW - hours_ago * 3600).strftime("%Y-%m-%d %H:%M:%S")
        return NS(date=date, note={"source": source})

    def _marks(self, eps, hours_ago):
        return {"themoviedb:288328:1": {str(e): self.NOW - hours_ago * 3600 for e in eps}}

    def test_parse_helpers(self):
        P = bs.BitrateSelector
        self.assertEqual(P._parse_episodes("E10-E12"), {10, 11, 12})
        self.assertEqual(P._parse_episodes("E05"), {5})
        self.assertEqual(P._parse_episodes([3, 4]), {3, 4})
        self.assertEqual(P._parse_episodes(""), set())
        self.assertEqual(P._parse_season("S01"), 1)
        self.assertEqual(P._parse_season([2]), 2)
        self.assertIsNone(P._parse_season("S01-S02"))

    def test_superseded_stalled_task_planned(self):
        plugin = make_plugin()
        plan = plugin._plan_superseded(
            [self._torrent("a")], {"a": self._history(48)}, self._marks([10, 11, 12], 22), self.NOW)
        self.assertEqual(len(plan), 1)

    def test_keeps_tasks_with_progress_or_too_new_or_manual(self):
        plugin = make_plugin()
        marks = self._marks([10, 11, 12], 1)
        self.assertFalse(plugin._plan_superseded(
            [self._torrent("a", progress=0.5)], {"a": self._history(48)}, marks, self.NOW))
        self.assertFalse(plugin._plan_superseded(
            [self._torrent("a")], {"a": self._history(3)}, marks, self.NOW))
        self.assertFalse(plugin._plan_superseded(
            [self._torrent("a")], {"a": self._history(48, source="Manual|web")}, marks, self.NOW))

    def test_keeps_task_when_episode_not_replaced_after_it_was_added(self):
        plugin = make_plugin()
        # 入库发生在任务添加之前：库里那一版是旧的，任务可能正是来升级它的
        self.assertFalse(plugin._plan_superseded(
            [self._torrent("a")], {"a": self._history(48)}, self._marks([12], 60), self.NOW))
        # 任务覆盖 E10-E12，只有 E12 被替代
        self.assertFalse(plugin._plan_superseded(
            [self._torrent("a", eps="E10-E12")], {"a": self._history(48)}, self._marks([12], 22), self.NOW))
        # 不同季
        self.assertFalse(plugin._plan_superseded(
            [self._torrent("a", season="S02")], {"a": self._history(48)}, self._marks([12], 22), self.NOW))

    def test_transfer_marks_recorded(self):
        plugin = make_plugin()
        data = NS(
            transferinfo=NS(success=True),
            meta=NS(episode_list=[10], begin_season=1, begin_episode=10),
            mediainfo=NS(type="电视剧", media_source="themoviedb", media_id="288328", tmdb_id=288328),
        )
        key, eps = plugin._note_transfer_marks(data)
        self.assertEqual((key, eps), ("themoviedb:288328:1", [10]))
        self.assertIn("10", plugin.get_data("transfer_marks")[key])


class TransferSizeFallbackTest(unittest.TestCase):
    """网盘目标文件项不带大小时，回退到源文件大小记录入库实测基线。"""

    def test_uses_source_fileitem_size(self):
        plugin = make_plugin()
        size = int(4.63 * 1024 ** 3)
        data = NS(
            transferinfo=NS(success=True, file_count=1, total_size=0,
                            target_item=NS(size=None, name="把黑夜点燃 - S01E12.mkv"), fileitem=None),
            fileitem=NS(size=size, name="Light.the.Dark.S01E12.UBWEB.mkv"),
            meta=NS(episode_list=[12], begin_season=1, begin_episode=12),
            mediainfo=NS(type="电视剧", media_source="themoviedb", media_id="288328", tmdb_id=288328),
        )
        result = plugin._record_transferred_baseline(data)
        self.assertIsNotNone(result)
        self.assertAlmostEqual(result[2], round(size * 8 / (45 * 60) / 1e6, 2), places=2)


class TransferEventDictTest(unittest.TestCase):
    """V3 的整理完成事件经持久化投递，event_data 是字典：旧代码按属性读取永远拿不到，入库实测从未记录。"""

    def _payload(self, nested_dicts):
        size = int(4.63 * 1024 ** 3)
        info = dict(success=True, file_count=1, total_size=size,
                    target_item=dict(size=size, name="把黑夜点燃 (2026) - S01E12 - 第 12 集 - 2160p DoVi.mkv"))
        meta = dict(episode_list=[12], begin_season=1, begin_episode=12)
        media = dict(type="电视剧", media_source="themoviedb", media_id="288328", tmdb_id=288328)
        if not nested_dicts:
            info = NS(**{**info, "target_item": NS(**info["target_item"])})
            meta, media = NS(**meta), NS(**media)
        return {"transferinfo": info, "meta": meta, "mediainfo": media,
                "fileitem": None, "download_hash": "abc", "downloader": "qb"}

    def _run(self, payload):
        plugin = make_plugin(_cleanup_enabled=False)
        plugin.on_transfer_complete(NS(event_data=payload))
        return plugin

    def test_dict_payload_with_restored_objects(self):
        plugin = self._run(self._payload(nested_dicts=False))
        self.assertIn("12", plugin._baselines["themoviedb:288328:1"]["episodes"])

    def test_fully_dict_payload(self):
        plugin = self._run(self._payload(nested_dicts=True))
        self.assertIn("12", plugin._baselines["themoviedb:288328:1"]["ep_actual"])

    def test_transfer_marks_from_dict_payload(self):
        plugin = make_plugin(_cleanup_enabled=True)
        plugin._safe_cleanup_superseded = lambda: None
        plugin.on_transfer_complete(NS(event_data=self._payload(nested_dicts=True)))
        self.assertIn("12", plugin.get_data("transfer_marks")["themoviedb:288328:1"])


if __name__ == "__main__":
    unittest.main()
