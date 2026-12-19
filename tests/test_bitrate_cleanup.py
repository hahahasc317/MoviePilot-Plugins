"""用内存中的下载任务、历史和入库记录验证停滞任务清理。"""

import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import test_bitrateselector as fixtures


class CleanupSafetyTest(unittest.TestCase):
    def setUp(self):
        self.plugin = fixtures.make_plugin(_notify=False, _cleanup_enabled=True)
        self.samples = fixtures.CleanupSupersededTest()
        self.history = self.samples._history(48)
        self.now = self.samples.NOW

    def plan(self, torrent, replaced=(10, 11, 12)):
        return self.plugin._plan_superseded(
            [torrent], {torrent.hash: self.history}, self.samples._marks(replaced, 1), self.now
        )

    def test_requires_explicit_zero(self):
        torrent = self.samples._torrent("a")
        del torrent.progress
        self.assertFalse(self.plan(torrent))
        for value in (None, "", " ", False, -1, "unknown", "1e-400", float("nan"), 0.001):
            with self.subTest(progress=value):
                torrent.progress = value
                self.assertFalse(self.plan(torrent))
        for value in (0, 0.0, "0", " 0.00 "):
            with self.subTest(progress=value):
                torrent.progress = value
                self.assertTrue(self.plan(torrent))

    def test_only_unambiguous_single_season(self):
        for season in (True, None, 0, -1, "S01?", "E01", "S01-S02", [1, 2], [1, None]):
            with self.subTest(season=season):
                self.assertFalse(self.plan(self.samples._torrent("a", season=season)))
        for season in (1, "01", "S01", "Season 01", [1]):
            with self.subTest(season=season):
                self.assertTrue(self.plan(self.samples._torrent("a", season=season)))

    def test_invalid_episode_never_reduces_task_to_a_partial_match(self):
        for episodes in (
            "E10 and extras", "E10-", "E12-E10", "E10-E511", "E10,,E12", "E10+",
            [10, "bad"], [10, None], [10, False], [10, 0], [10, "E12-E11"], [10, []],
        ):
            with self.subTest(episodes=episodes):
                self.assertFalse(self.plan(self.samples._torrent("a", eps=episodes)))

    def test_every_episode_in_a_range_requires_its_own_replacement(self):
        for episodes in ("E10~E12", "EP10-12", "10至12", "E10, E11-E12", [10, "E11～12"]):
            with self.subTest(episodes=episodes):
                torrent = self.samples._torrent("a", eps=episodes)
                self.assertFalse(self.plan(torrent, replaced=(10, 12)))
                self.assertTrue(self.plan(torrent))

    def test_malformed_transfer_does_not_create_evidence_for_removal(self):
        event = NS(
            transferinfo=NS(success=True),
            mediainfo=NS(type="电视剧", media_source="themoviedb", media_id="288328"),
        )
        for season, end, episodes in (
            (None, None, [12]), (0, None, [12]), (1, 2, [12]), (1, None, [12, "bad"]),
        ):
            with self.subTest(season=season, end=end, episodes=episodes):
                event.meta = NS(begin_season=season, end_season=end, episode_list=episodes, begin_episode=12)
                self.assertIsNone(self.plugin._note_transfer_marks(event))
                self.assertIsNone(self.plugin.get_data("transfer_marks"))
        event.meta = NS(begin_season=1, episode_list=[], begin_episode=12)
        self.assertEqual(self.plugin._note_transfer_marks(event), ("themoviedb:288328:1", [12]))

    def test_suspicious_marks_cannot_authorize_removal(self):
        for evidence in (["12"], {"12": None}, {"12": "invalid"}, {"12": self.now + 1}):
            with self.subTest(evidence=evidence):
                self.assertFalse(self.plugin._plan_superseded(
                    [self.samples._torrent("a")], {"a": self.history},
                    {"themoviedb:288328:1": evidence}, self.now,
                ))

    def test_bad_progress_cannot_abort_cleanup_or_trigger_a_history_lookup(self):
        chain = Mock()
        chain.downloading.return_value = [
            self.samples._torrent("bad", progress="unknown"),
            self.samples._torrent("missing", progress=None),
            self.samples._torrent("valid", progress="0.0"),
            self.samples._torrent("manual"),
        ]
        history = Mock()
        history.get_by_hashes.return_value = {
            "valid": self.history, "manual": self.samples._history(48, source="Manual|web"),
        }
        self.plugin.save_data("transfer_marks", self.samples._marks([12], 1))
        modules = {
            "app.chain.download": NS(DownloadChain=lambda: chain),
            "app.db.oper.downloadhistory": NS(DownloadHistoryOper=lambda: history),
        }
        with patch.dict(sys.modules, modules), patch("time.time", return_value=self.now):
            result = self.plugin._cleanup_superseded()
        self.assertEqual(result, {"success": True, "removed": 1})
        history.get_by_hashes.assert_called_once_with(["valid", "manual"])
        chain.remove_downloading.assert_called_once_with("valid", "qb")
