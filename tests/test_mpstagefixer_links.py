"""网盘链接核验只读，不向媒体文件中的 URL 发起请求。"""

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from test_mpstagefixer_stagefix import stagefix, _FakeClient

_PATH = Path(__file__).resolve().parents[1] / "plugins.v3" / "mpstagefixer" / "linkreview.py"
_spec = importlib.util.spec_from_file_location("stage_linkreview", _PATH)
links = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = links
_spec.loader.exec_module(links)


class LinkReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.url = "https://example.invalid"
        self.src = self.root / "Series S01E01.strm"
        self.old, self.new = "a" * 17, "b" * 17
        self.ids = {self.old: 1, self.new: 2}
        self.stamp = int(time.time() - 2 * 86400)
        self.raw = (self.url + links._API + "?pickcode=" + self.old).encode()
        self.src.write_bytes(self.raw)
        os.utime(self.src, (self.stamp, self.stamp))
        self.video = dict(fid="2", cid="3", s="100000000", n="Series S01E01.mkv", pc=self.new,
                          tp=self.stamp, tu=self.stamp)
        self.reviewer = links.Reviewer(self.root, self.url, self.ids.get)

    def review(self, rows=None, replies=()):
        self.reviewer.observe("/", 3, rows or [self.video])
        self.lookup = Mock(side_effect=replies)
        return self.reviewer.finish(self.lookup)

    def test_confirmed_only_with_two_old_errors_and_valid_new(self):
        res = self.review(replies=["missing", "ok", "missing"])
        self.assertEqual(res["confirmed"], 1)
        self.assertEqual([v.args[0] for v in self.lookup.call_args_list], [self.old, self.new, self.old])
        self.assertNotIn(self.old, str(res))
        self.assertNotIn(self.new, str(res))
        self.assertEqual(res["samples"], [self.src.name])
        self.assertEqual(self.src.read_bytes(), self.raw)
        self.assertEqual(self.src.stat().st_mtime, self.stamp)

    def test_user_change_during_second_probe_is_preserved(self):
        def change(_):
            self.src.write_bytes(b"changed")
            return "missing"
        self.reviewer.observe("/", 3, [self.video])
        calls = Mock(side_effect=["missing", "ok", "missing"])
        def checker(code):
            answer = calls(code)
            if calls.call_count == 3:
                change(code)
            return answer
        res = self.reviewer.finish(checker)
        self.assertEqual(res["confirmed"], 0)
        self.assertEqual(self.src.read_bytes(), b"changed")

    def test_same_file_id_different_token_is_not_an_error(self):
        self.ids[self.old] = 2
        result = self.review()
        self.assertEqual((result["matched"], result["aliases"]), (1, 1))
        self.lookup.assert_not_called()

    def test_uppercase_extension_is_covered_without_rewriting(self):
        self.src.rename(self.src.with_suffix(".STRM"))
        result = self.review()
        self.assertEqual((result["scanned"], result["unmatched"]), (1, 1))
        self.lookup.assert_not_called()

    def test_replaced_during_working_probe_is_held(self):
        def change(_):
            self.src.write_bytes(b"new")
            return "ok"
        self.reviewer.observe("/", 3, [self.video])
        result = self.reviewer.finish(change)
        self.assertEqual((result["working"], result["held"]), (0, 1))

    def test_iso_double_suffix(self):
        self.src.rename(self.root / "Series S01E01.iso.strm")
        self.ids[self.old] = 2
        data = self.review([dict(self.video, n="Series S01E01.iso")])
        self.assertEqual((data["matched"], data["unlinked"]), (1, 0))

    def test_reverse_inventory_requires_stable_uncovered_id_and_counts_iso_once(self):
        self.ids[self.old] = 2
        self.ids.update({"c" * 17: 3, "d" * 17: 4})
        data = self.review([dict(self.video, n="different.mkv"),
                            dict(self.video, n="Missing.iso", fid="3", pc="c" * 17),
                            dict(self.video, n="Fresh.mkv", fid="4", pc="d" * 17, tu=int(time.time()))])
        self.assertEqual(data["unlinked"], 1)
        self.assertEqual(data["unlinked_samples"], ["Missing.strm"])
        self.assertIn("未见同路径", links.summary(data))
        self.lookup.assert_not_called()

    def test_unreadable_existing_link_is_not_also_reported_missing(self):
        self.src.write_text("unknown")
        data = self.review()
        self.assertEqual((data["unmatched"], data["unlinked"]), (1, 0))
        self.lookup.assert_not_called()

    def test_unsupported_or_malicious_url(self):
        for data in [self.raw.replace(b"example.invalid", b"example.invalid.attacker.invalid"),
                     self.raw + b"&extra=1", b"file:/etc/hosts", self.raw + b"\n" + self.raw]:
            with self.assertRaises(ValueError):
                links.parse(data, self.url)
        self.src.write_bytes(b"file:///tmp/test")
        self.assertEqual(self.review()["unmatched"], 1)
        self.lookup.assert_not_called()

    def test_unknown_response_stops_and_preserves(self):
        res = self.review(replies=["unknown"])
        self.assertEqual(res["held"], 1)
        self.assertTrue(res["incomplete"])
        self.assertEqual(res["confirmed"], 0)

    def test_transient_missing_and_working_old(self):
        for seq in [["ok"], ["missing", "ok", "ok"], ["missing", "unknown"]]:
            self.reviewer = links.Reviewer(self.root, self.url, self.ids.get)
            self.assertFalse(self.review(replies=seq)["confirmed"])

    def test_multiple_cloud_targets_and_duplicate_local_files(self):
        self.assertEqual(self.review([self.video, self.video])["unmatched"], 1)
        self.lookup.assert_not_called()
        self.reviewer = links.Reviewer(self.root, self.url, self.ids.get)
        (self.root / "second.strm").write_bytes(self.raw)
        self.assertEqual(self.review()["duplicate"], 1)
        self.lookup.assert_not_called()

    def test_fresh_source_and_target_skipped(self):
        os.utime(self.src, None)
        self.assertEqual(self.review()["held"], 1)
        os.utime(self.src, (self.stamp, self.stamp))
        self.reviewer = links.Reviewer(self.root, self.url, self.ids.get)
        self.assertEqual(self.review([dict(self.video, tu=time.time())])["held"], 1)
        self.lookup.assert_not_called()

    def test_bad_parent_or_symlink(self):
        self.assertTrue(self.review([dict(self.video, cid=6)])["incomplete"])
        self.src.rename(self.root / "real")
        self.src.symlink_to(self.root / "real")
        self.reviewer = links.Reviewer(self.root, self.url, self.ids.get)
        self.assertEqual(self.review()["unmatched"], 1)
        self.lookup.assert_not_called()

    def test_batch_limit(self):
        with patch.object(links, "_MAX_CHECKS", 0):
            self.assertTrue(self.review()["incomplete"])
            self.lookup.assert_not_called()

    def test_api_classification(self):
        error = "获取 115 下载地址失败 50015 文件不存在或已删除"
        self.assertEqual(links.classify(500, "", error), "missing")
        self.assertEqual(links.classify(302, "https://v.115cdn.net/x", ""), "ok")
        for status, url, text in [(302, "https://v.115cdn.net.attacker.invalid/file", ""),
                                  (302, "https://v.115cdn.net@host.invalid/file", ""),
                                  (500, "", error + " 限流"), (500, "", "50015"),
                                  (500, "", error.replace("50015", "500150")), (401, "", error)]:
            self.assertEqual(links.classify(status, url, text), "unknown")

    def test_requires_same_account_and_profile(self):
        db = self.root / "test.db"
        con = sqlite3.connect(db)
        self.addCleanup(con.close)
        con.execute("CREATE TABLE plugininstance(instance_id,config_data,is_enabled)")
        con.execute("INSERT INTO plugininstance VALUES('P115Disk',?,1)",
                    (json.dumps(dict(enabled=True, cookie="UID=123")),))
        settings = dict(enabled=True, cookies="UID=123", moviepilot_address=self.url,
                        link_redirect_mode="cookie", transfer_monitor_paths=f"{self.root}#/最近接收#")
        con.execute("INSERT INTO plugininstance VALUES('P115StrmHelper',?,1)", (json.dumps(settings),))
        con.commit()
        self.assertEqual(links.configured_address(db, self.root), self.url)
        settings["cookies"] = "UID=321"
        con.execute("UPDATE plugininstance SET config_data=? WHERE instance_id='P115StrmHelper'",
                    (json.dumps(settings),))
        con.commit()
        self.assertIsNone(links.configured_address(db, self.root))


class WalkTest(unittest.TestCase):
    @patch.object(stagefix.time, "sleep")
    def test_short_page_does_not_lose_following_files(self, _):
        client = Mock()
        client.fs_files.side_effect = [dict(state=True, count=2, offset=i, data=[dict(fid=i+1)]) for i in range(2)]
        self.assertEqual(len(stagefix.list_dir(client, 5)), 2)
        self.assertEqual(client.fs_files.call_args.args[0]["offset"], 1)

    @patch.object(stagefix.time, "sleep")
    def test_invalid_pagination_stops(self, _):
        for final in [dict(count=3, data=[]), dict(count=2, data=[]),
                      dict(count=2, data=[dict(fid=1)]), dict(count=2, data=[dict(fid=2)], offset=0)]:
            client = Mock()
            client.fs_files.side_effect = [dict(state=True, count=2, data=[dict(fid=1)]), dict(final, state=True)]
            with self.assertRaises(RuntimeError):
                stagefix.list_dir(client, 1)

    @patch.object(stagefix.time, "sleep")
    def test_parent_mismatch_and_malformed_page_cannot_be_complete(self, _):
        for item in (dict(cid=3, fid=1), dict(pid=4, cid=5), {}, None):
            client = Mock()
            client.fs_files.return_value = dict(state=True, count=1, data=[item])
            with self.assertRaises(RuntimeError):
                stagefix.list_dir(client, 1)

    @patch.object(stagefix.time, "sleep")
    def test_remote_error_details_are_not_forwarded(self, _):
        client = Mock()
        client.fs_files.return_value = {"state": False, "message": "private-value"}
        with self.assertRaises(RuntimeError) as cm:
            stagefix.list_dir(client, 1)
        self.assertNotIn("private-value", str(cm.exception))

    @patch.object(stagefix.time, "sleep")
    def test_single_traversal_and_partial_reporting(self, _):
        observer = Mock()
        client = _FakeClient({1: [{"n": "folder", "cid": 2}], 2: []})
        self.assertIsNone(stagefix.walk(client, 1, observer=observer)[2])
        self.assertEqual(observer.call_count, 2)
        self.assertEqual(len(client.calls), 2)
        self.assertTrue(stagefix.walk(client, 1, max_dirs=1)[2])
        failed = _FakeClient({1: [{"n": "folder", "cid": 2}]}, fail={2: RuntimeError("offline")})
        self.assertTrue(stagefix.walk(failed, 1)[2])
