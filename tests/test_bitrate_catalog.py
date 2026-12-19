"""目录匹配按剧集级 TMDB 编号隔离，并发或不完整的媒体信息保守跳过。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock

from test_bitrateselector import make_plugin, make_subscribe, bs
from bitrateselector.catalog import episode_range, show_id, tmdb_id


class CatalogTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.plugin = make_plugin(_library_root=temp.name, _present_cache={}, _libdur_cache={})
        self.sub = make_subscribe(name="同名", year="2026", media_id="123")
        self.media = NS(title="同名", year="2026", tmdb_id=123)

    def folder(self, name, identity, episode=1, season=1, kind="tmdbid", minutes=44):
        show = self.root / "剧集" / (name + " (2026)")
        folder = show / f"Season {season:02d}"
        folder.mkdir(parents=True)
        if identity is not None:
            code = (f"<tmdbid>{identity}</tmdbid>" if kind == "tmdbid"
                    else f'<uniqueid type="tmdb">{identity}</uniqueid>')
            (show / "tvshow.nfo").write_text(f"<tvshow>{code}</tvshow>")
        stem = f"{name} - S{season:02d}E{episode:02d}"
        (folder / (stem + ".strm")).write_text("link")
        info = [{"MediaSourceInfo": {"RunTimeTicks": minutes * 600000000, "Bitrate": 25000000}}]
        (folder / (stem + "-mediainfo.json")).write_text(json.dumps(info))
        return folder

    def test_same_id_alias_union_and_duplicate_season_isolation(self):
        self.folder("同名", 123, 1)
        self.folder("原名", 123, 2, kind="uniqueid", minutes=51)
        self.folder("别名", 123, 3, season=2)
        self.folder("同名续集", 456, 4)
        self.assertEqual(self.plugin._library_present_episodes(self.sub), {1, 2})
        runtime = bs.BitrateSelector._library_episode_minutes
        self.assertEqual(runtime(self.plugin, self.media, 1), {1: 44, 2: 51})
        self.plugin._seed_verify_budget = 0
        self.plugin._seed_subscription_baseline(self.sub, self.root)
        self.assertEqual(self.plugin._baselines["themoviedb:123:1"]["episodes"], {"1": 25, "2": 25})
        self.sub.media_id = "456"
        self.assertEqual(self.plugin._library_present_episodes(self.sub), {4})
        self.media.tmdb_id = 456
        self.assertEqual(runtime(self.plugin, self.media, 1), {4: 44})

    def test_conflicting_id_never_falls_back_to_name(self):
        self.folder("同名", 88)
        self.assertIsNone(self.plugin._library_present_episodes(self.sub))
        self.assertIsNone(self.plugin._match_subscribe_id("同名 (2026)", 1, [self.sub], "88"))
        self.assertIsNone(self.plugin._match_subscribe_id("同名 (2026)", 1, [self.sub], ""))
        self.assertIs(self.plugin._match_subscribe_id("曾用名", 1, [self.sub], "123"), self.sub)

    def test_non_tmdb_not_merged_and_unknown_name_fallback_limited(self):
        self.folder("同名", None)
        self.folder("原名", 123, 2)
        self.sub.media_source = "other"
        self.assertIsNone(tmdb_id(self.sub))
        self.assertEqual(self.plugin._library_present_episodes(self.sub), {1})
        self.sub.name = "同"
        self.assertIsNone(self.plugin._library_present_episodes(self.sub))
        self.assertIsNone(tmdb_id(NS(media_source="themoviedb", media_id="111", tmdb_id=222)))

    def test_ambiguous_duplicates_not_used_for_measurement(self):
        self.folder("同名", 123, 1)
        self.folder("旧名", 123, 1, minutes=71)
        self.assertEqual(self.plugin._library_present_episodes(self.sub), {1})
        self.assertEqual(bs.BitrateSelector._library_episode_minutes(self.plugin, self.media, 1), {})
        self.plugin._mediainfo_bitrate_mbps = Mock(return_value=9)
        self.plugin._seed_subscription_baseline(self.sub, self.root)
        self.plugin._mediainfo_bitrate_mbps.assert_not_called()

    def test_invalid_nfo_does_not_enable_merging(self):
        folder = self.folder("同名", 123)
        path = folder.parent / "tvshow.nfo"
        for xml in ["<tvshow><tmdbid>123</tmdbid><uniqueid type='tmdb'>124</uniqueid></tvshow>",
                    "<episodedetails><tmdbid>123</tmdbid></episodedetails>",
                    "<!DOCTYPE tvshow><tvshow/>", "<tvshow>", "x" * 2100000]:
            path.write_text(xml)
            self.assertEqual(show_id(folder.parent), "")
        path.write_text("<tvshow><id>123</id></tvshow>")
        self.assertIsNone(show_id(folder.parent))
        path.unlink()
        path.symlink_to(next(folder.glob("*.strm")))
        self.assertEqual(show_id(folder.parent), "")

    def test_wrong_season_links_and_empty_files_excluded(self):
        folder = self.folder("同名", 123)
        (folder / "S02E07.strm").write_text("x")
        (folder / "S01E05.strm").touch()
        (folder / "S01E06.strm").symlink_to(folder / "S02E07.strm")
        (folder / "S01E08.mkv").mkdir()
        self.assertEqual(self.plugin._library_present_episodes(self.sub), {1})
        self.assertFalse(episode_range("S01E12-E10", 1))
        self.assertFalse(episode_range("S01E01-E99999", 1))
        self.assertEqual(list(episode_range("S01E04E06", 1)), [4, 5, 6])

    def test_transfer_event_invalidates_alias_and_presence_cache(self):
        self.folder("旧名", 123)
        self.assertEqual(self.plugin._library_present_episodes(self.sub), {1})
        self.folder("新名", 123, 2)
        self.plugin._record_transferred_baseline = Mock()
        self.plugin._cleanup_enabled = False
        self.plugin.on_transfer_complete(NS(event_data={}))
        self.assertEqual(self.plugin._library_present_episodes(self.sub), {1, 2})

    def test_aliases_merge_in_inspection_not_across_ids(self):
        self.folder("旧名", 123)
        self.folder("新名", 123, 2)
        self.folder("同名", 456, 3)
        self.plugin._inspect_min_mbps = 30
        self.plugin._strm_remote_size = Mock(return_value=(True, None))
        groups = self.plugin._scan_low_bitrate_items(0)
        self.assertEqual(len(groups), 2)
        self.assertEqual(set(groups["tmdb:123:1"]["eps"]), {1, 2})
        self.assertEqual(set(groups["tmdb:456:1"]["eps"]), {3})

    def test_mixed_explicit_ids_do_not_leak_into_name_only_cache(self):
        self.folder("同名", None)
        self.sub.media_id = None
        self.assertEqual(self.plugin._library_present_episodes(self.sub), {1})
        self.sub.media_id = "123"
        self.sub.tmdb_id = 999
        self.assertIsNone(self.plugin._library_present_episodes(self.sub))
        for identity in (None, "123", "999"):
            self.assertIsNone(self.plugin._match_subscribe_id("同名 (2026)", 1, [self.sub], identity))
        self.media.media_source = "themoviedb"
        self.media.media_id = "999"
        self.assertEqual(bs.BitrateSelector._library_episode_minutes(self.plugin, self.media, 1), {})

    def test_same_season_alternate_spelling_and_ambiguous_labels(self):
        first = self.folder("同名", 123, 1)
        other = first.parent / "Season 1"
        other.mkdir()
        (other / "S01E02.strm").write_text("y")
        for label in ("S01E03E04E05", "S01E06-S01E10", "S01E10-E111111", "S01E12-19"):
            (other / (label + ".strm")).write_text("y")
            self.assertFalse(episode_range(label, 1))
        self.assertEqual(self.plugin._library_present_episodes(self.sub), {1, 2})
        self.assertEqual(list(episode_range("S01E12-1080p.mkv", 1)), [12])

    def test_duplicate_without_sidecar_cannot_be_used_to_demote_or_estimate(self):
        self.folder("同名", 123, 1)
        other = self.folder("别名", 123, 1)
        next(other.glob("*.json")).unlink()
        self.plugin._inspect_min_mbps = 30
        self.plugin._strm_remote_size = Mock(return_value=(True, None))
        self.assertEqual(self.plugin._scan_low_bitrate_items(0), {})
        self.assertEqual(bs.BitrateSelector._library_episode_minutes(self.plugin, self.media, 1), {})
        self.assertEqual(self.plugin._library_present_episodes(self.sub), {1})
