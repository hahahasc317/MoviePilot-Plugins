"""码率估算、实际可下载范围、巡检及查询次数的离线回归。"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from test_bitrateselector import MediaType, bs, make_pack, make_plugin, make_subscribe


class CoverageTest(unittest.TestCase):
    def setUp(self):
        self.plugin = make_plugin()
        self.plugin._baselines["themoviedb:299276:1"] = {
            "episodes": {str(i): 9 for i in range(1, 26)}
        }

    def test_pack_size_applies_to_whole_pack_when_one_episode_selected(self):
        for coverage in ([], list(range(1, 26))):
            with self.subTest(coverage=coverage):
                pack = make_pack(120)
                pack.meta_info.episode_list = coverage
                pack.selected_episodes = {1}
                # 25 集约 15.27 Mbps，不能误算为单集 381.8 Mbps。
                self.assertTrue(self.plugin._wash_admit(make_subscribe(), pack, 100, lambda *a: False))
                self.assertEqual(pack.allowed_episodes, {1})
                low = make_pack(30)
                low.meta_info.episode_list = coverage
                low.selected_episodes = {1}
                self.assertFalse(self.plugin._wash_admit(make_subscribe(), low, 100, lambda *a: True))

    def test_disjoint_pack_never_falls_back_to_all_targets(self):
        pack = make_pack(120)
        pack.meta_info.begin_episode = 26
        pack.meta_info.end_episode = 30
        self.assertFalse(self.plugin._wash_admit(make_subscribe(), pack, 100, lambda *a: True))

    def test_selected_episodes_cannot_expand_original_coverage(self):
        for selection, expected in (([], {1, 2}), ({2, 3}, {2}), ({3}, None)):
            with self.subTest(selection=selection):
                pack = make_pack(12)
                pack.meta_info.episode_list = [1, 2]
                pack.selected_episodes = selection
                ok = self.plugin._wash_admit(make_subscribe(), pack, 100, lambda *a: True)
                self.assertEqual(ok, bool(expected))
                self.assertEqual(pack.allowed_episodes, expected)

    def test_compact_season_ranges_ignore_resolution_and_cross_season(self):
        for title in ("Show S01E01-E25", "Show.S01E01-25", "Show S01E01-S01E25"):
            self.assertEqual(self.plugin._title_episode_range(NS(title=title)), set(range(1, 26)))
        for title in ("Show S01E01-1080p", "E01-720P", "S01E01-S02E25", "E01-12345"):
            self.assertEqual(self.plugin._title_episode_range(NS(title=title)), set())

    @staticmethod
    def _candidate(gb, episodes, allowed):
        ctx = make_pack(gb)
        ctx.meta_info.episode_list = episodes
        ctx.media_info.type = MediaType.TV
        ctx.media_info.media_source = "themoviedb"
        ctx.media_info.media_id = "299276"
        ctx.allowed_episodes = allowed
        return ctx

    def test_disjoint_allowed_ranges_preserve_both_candidates(self):
        for episodes, sizes in (([1, 2], (12, 8)), ([], (120, 80))):
            high = self._candidate(sizes[0], episodes, {1})
            low = self._candidate(sizes[1], episodes, {2})
            self.assertEqual(self.plugin._drop_dominated_candidates([high, low])[0], [high, low])
            high.allowed_episodes = {1, 2}
            self.assertEqual(self.plugin._drop_dominated_candidates([high, low])[0], [high])
            high.selected_episodes = {1}
            self.assertEqual(self.plugin._drop_dominated_candidates([high, low])[0], [high, low])
            high.allowed_episodes = {2}
            self.assertEqual(self.plugin._drop_dominated_candidates([high, low])[0], [high, low])

    def test_tmdb_complete_avoids_library_scan_but_pack_keeps_union(self):
        scan = Mock(return_value={26: 50})
        self.plugin._library_episode_minutes = scan
        self.assertEqual(self.plugin._resolve_episode_minutes(None, 1, {2}), ({2: 45}, "measured"))
        scan.assert_not_called()
        durations, _ = self.plugin._resolve_episode_minutes(None, 1, set())
        self.assertEqual(durations[26], 50)
        scan.assert_called_once()

    def test_empty_results_cached_briefly_then_retried(self):
        plugin = bs.BitrateSelector()
        # TMDB 别名目录检索先于 _find_show_dir，不能让宿主的真实媒体参与空目录测试。
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        plugin._library_root = empty.name
        lookup = Mock(return_value=[])
        plugin._tmdb_chain = NS(tmdb_episodes=lookup)
        plugin._find_show_dir = Mock(return_value=None)
        media = make_pack(10).media_info
        with patch("time.time", return_value=1000) as clock:
            for _ in range(30):
                self.assertEqual(plugin._resolve_episode_minutes(media, 1, {2}), (None, ""))
            lookup.assert_called_once()
            plugin._find_show_dir.assert_called_once()
            clock.return_value += 61
            lookup.return_value = [NS(episode_number=2, runtime=46)]
            self.assertEqual(plugin._resolve_episode_minutes(media, 1, {2}), ({2: 46}, "measured"))
            self.assertEqual(lookup.call_count, 2)
            plugin._library_episode_minutes(media, 1)
            self.assertEqual(plugin._find_show_dir.call_count, 2)

    def test_duplicate_notices_do_not_rewrite_plugin_data(self):
        notice = {"media": "Show", "drop_ver": "A", "keep_ver": "B"}
        self.plugin.save_data = Mock(wraps=self.plugin.save_data)
        self.assertEqual(self.plugin._dedupe_notices([notice]), [notice])
        self.assertEqual(self.plugin._dedupe_notices([notice]), [])
        self.plugin.save_data.assert_called_once()

    def test_low_bitrate_groups_are_separate_for_each_season(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.plugin._library_root = tmp
            for season in (1, 2):
                path = Path(tmp, "Show (2025)", f"Season {season}")
                path.mkdir(parents=True)
                (path / f"Show S{season:02d}E01-mediainfo.json").touch()
            self.plugin._mediainfo_bitrate_mbps = lambda p: 5.0
            self.plugin._strm_remote_size = lambda p: (True, None)
            groups = self.plugin._scan_low_bitrate_items(0)
            self.assertEqual(sorted(g["season"] for g in groups.values()), [1, 2])
            for group in groups.values():
                self.assertEqual(group["eps"], {1: [5.0]})

    def test_stale_sidecar_cannot_seed_a_high_baseline_without_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            season = Path(tmp, "Test Series (2030)", "Season 1")
            season.mkdir(parents=True)
            for ep in (1, 2, 3):
                (season / f"S01E0{ep}-mediainfo.json").touch()
            (season / "S01E02.strm").touch()
            (season / "S01E03.MKV").touch()
            self.plugin._mediainfo_bitrate_mbps = Mock(return_value=25.0)
            self.plugin._seed_verify_budget = 0
            self.plugin._seed_subscription_baseline(make_subscribe(name="Test Series", year="2030"), Path(tmp))
            episodes = self.plugin._baselines["themoviedb:299276:1"]["episodes"]
            self.assertEqual([episodes[str(i)] for i in (1, 2, 3)], [9, 25, 25])
            self.assertTrue((season / "S01E01-mediainfo.json").exists())

    def test_just_restored_episode_respects_cooldown_even_with_old_priority(self):
        self.assertEqual(self.plugin._plan_demotions(
            {"1": 99}, [1], {"1": 5}, {"1": {"cooldown": 1001}}, 1000, 20,
        ), ([], [], [1]))
