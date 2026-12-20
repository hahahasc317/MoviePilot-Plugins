"""MPStageFixer stagefix 纯逻辑单测（宿主模块以桩替代）：python3 -m unittest discover tests"""
import os
import sys
import tempfile
import time
import types
import unittest
import importlib.util
from pathlib import Path
from unittest.mock import Mock, patch

for name in ("p115client", "app", "app.sdk", "app.sdk.logging"):
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["p115client"].P115Client = object
sys.modules["app.sdk.logging"].logger = types.SimpleNamespace(
    info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None)
sys.modules.setdefault("requests", types.ModuleType("requests"))

_PATH = Path(__file__).resolve().parents[1] / "plugins.v3" / "mpstagefixer" / "stagefix.py"
_spec = importlib.util.spec_from_file_location("stagefix", _PATH)
stagefix = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stagefix)

SHA = "a" * 40


class ParseLogSha1Test(unittest.TestCase):
    def test_extracts_matching_event(self):
        line = f"INFO {{'id': 1, 'file_id': 123, 'file_name': 'x.mkv', 'sha1': '{SHA}'}}"
        self.assertEqual(stagefix.parse_log_sha1(line, 123), SHA.upper())

    def test_quoted_file_id(self):
        line = f"{{'id': '1', 'file_id': '123', 'sha1': '{SHA}'}}"
        self.assertEqual(stagefix.parse_log_sha1(line, 123), SHA.upper())

    def test_other_fid_ignored(self):
        line = f"{{'id': 1, 'file_id': 1234, 'sha1': '{SHA}'}}"
        self.assertIsNone(stagefix.parse_log_sha1(line, 123))

    def test_never_evaluates(self):
        marker = os.path.join(tempfile.gettempdir(), "mpstage_eval_marker")
        if os.path.exists(marker):
            os.remove(marker)
        payload = ("{'id': [c for c in ().__class__.__base__.__subclasses__() "
                   f"if c.__name__=='x'], 'file_id': 1, 'sha1': '{SHA}'}}")
        stagefix.parse_log_sha1(payload, 1)
        self.assertFalse(os.path.exists(marker))
        self.assertNotIn("eval(", _PATH.read_text(encoding="utf-8"))


class FreshnessTest(unittest.TestCase):
    def test_item_mtime_picks_latest(self):
        self.assertEqual(stagefix._item_mtime({"tp": "100", "te": "200", "t": "2026-11-17 20:00"}), 200)
        self.assertIsNone(stagefix._item_mtime({"t": "2026-11-17 20:00"}))

    def test_is_fresh(self):
        now = 10_000
        self.assertTrue(stagefix.is_fresh({"mtime": now - 60}, now))
        self.assertFalse(stagefix.is_fresh({"mtime": now - 3600}, now))
        self.assertFalse(stagefix.is_fresh({"mtime": None}, now))

    def test_fix_one_skips_fresh(self):
        finding = {"name": "a.mkv**.mp-stage-ab", "mtime": int(time.time())}
        result, _ = stagefix.fix_one(None, finding)
        self.assertEqual(result, "fresh")


class RepairIdentityTest(unittest.TestCase):
    def setUp(self):
        self.source = {"n": "a.mkv**.mp-stage-ab", "fid": "20", "s": "100", "sha": SHA}
        self.target = {"n": "a.mkv", "fid": "21", "s": "100", "sha": SHA.upper()}
        self.finding = stagefix._finding_from_item("a", 5, self.source)
        self.client = Mock()
        self.client.fs_delete.return_value = {"state": True}
        self.client.download_url.return_value = "unused"
        self.client.upload_file_init.return_value = {"status": 2}

    def repair(self, *listings):
        with patch.object(stagefix, "list_dir", side_effect=listings), \
                patch.object(stagefix.time, "sleep"), patch.object(stagefix, "requests"):
            return stagefix.fix_one(self.client, self.finding)[0]

    def test_already_promoted_is_never_deleted_or_rebuilt(self):
        promoted = dict(self.target, fid="20")
        self.assertEqual(self.repair([promoted]), "manual")
        self.client.fs_delete.assert_not_called()
        self.client.upload_file_init.assert_not_called()

    def test_equal_size_hash_conflict_or_ambiguous_target(self):
        for targets in ([dict(self.target, sha="b" * 40)], [self.target, dict(self.target, fid=22)],
                        [dict(self.target, fid="020")], [dict(self.target, fid=None)]):
            with self.subTest(targets=targets):
                self.assertEqual(self.repair([self.source, *targets]), "manual")
        self.client.fs_delete.assert_not_called()
        self.client.upload_file_init.assert_not_called()

    def test_final_recheck_guards_both_objects(self):
        first = [self.source, self.target]
        for last, status in (([self.source], "failed"), ([self.target], "manual"),
                             ([dict(self.source, n="changed"), self.target], "manual"),
                             ([dict(self.source, tu=int(time.time())), self.target], "fresh"),
                             ([self.source, dict(self.target, s=101)], "manual")):
            with self.subTest(last=last):
                self.assertEqual(self.repair(first, last), status)
        self.client.fs_delete.assert_not_called()

    def test_successful_upload_still_requires_an_independent_target(self):
        self.assertEqual(self.repair([self.source], [dict(self.target, fid="20")]), "manual")
        self.client.upload_file_init.assert_called_once()
        self.client.fs_delete.assert_not_called()

    def test_rebuild_and_dedup_delete_only_staging_fid(self):
        pair = [self.source, self.target]
        self.assertEqual(self.repair([self.source], pair), "fixed")
        self.client.fs_delete.assert_called_once_with({"fid": 20})
        self.client.reset_mock()
        self.assertEqual(self.repair(pair, pair), "dedup")
        self.client.upload_file_init.assert_not_called()
        self.client.fs_delete.assert_called_once_with({"fid": 20})


class OrphanSidecarTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "media")
        self.quarantine = Path(self.tmp.name) / "quarantine"
        roots = patch.multiple(stagefix, ORPHAN_MEDIA_ROOT=self.root,
                               ORPHAN_QUARANTINE_ROOT=str(self.quarantine))
        roots.start()
        self.addCleanup(roots.stop)
        self.old = time.time() - 3 * 86400

    def tearDown(self):
        self.tmp.cleanup()

    def _touch(self, rel, old=True, data="x"):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Path(path).write_text(data)
        if old:
            os.utime(path, (self.old, self.old))
        return path

    def test_thumb_kept_and_real_orphan_found(self):
        self._touch("Show/Season 1/S01E01.strm")
        self._touch("Show/Season 1/S01E01-thumb.jpg")
        self._touch("Show/Season 1/S01E01-mediainfo.json")
        self._touch("Show/Season 1/poster.jpg")
        orphan = self._touch("Show/Season 1/S01E02-mediainfo.json")
        candidates, _ = stagefix.find_orphan_sidecars(self.root)
        self.assertEqual(candidates, [orphan])

    def test_dir_without_any_strm_is_skipped(self):
        self._touch("Show/Season 2/S02E01-mediainfo.json")
        self._touch("Show/Season 2/S02E01.nfo")
        candidates, guard = stagefix.find_orphan_sidecars(self.root)
        self.assertEqual(candidates, [])
        self.assertEqual(guard, 2)

    def test_fresh_orphan_guarded(self):
        self._touch("Show/Season 1/S01E01.strm")
        self._touch("Show/Season 1/S01E09.nfo", old=False)
        candidates, guard = stagefix.find_orphan_sidecars(self.root)
        self.assertEqual((candidates, guard), ([], 1))

    def _prefix(self, n=1):
        return f"剧名 (2026)/Season 1/剧名 (2026) - S01E{n:02d} - 第 {n} 集 - "

    def _pair(self, n=1, suffix=".nfo", live="4k Vivid HDR"):
        prefix = self._prefix(n)
        old = self._touch(prefix + "2160p HDR" + suffix)
        media = self._touch(prefix + live + ".strm", data="local-media")
        peer = self._touch(prefix + live + suffix)
        return Path(old), Path(media), Path(peer)

    def test_missing_episode_kept_even_within_limit(self):
        self._touch("Show/Season 1/S01E01.strm")
        orphan = self._touch("Show/Season 1/S01E05.nfo")
        self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 1, False))
        self.assertTrue(os.path.exists(orphan))

    def test_dry_run_and_quarantine_preserve_media_and_relative_paths(self):
        pairs = [self._pair(1), self._pair(2, ".jpg"), self._pair(3, "-thumb.png", "2160p DoVi HQ")]
        self.assertEqual(stagefix.clean_orphan_sidecars(apply=False), (3, 0, False))
        self.assertFalse(self.quarantine.exists())
        self.assertTrue(all(old.exists() for old, _, _ in pairs))
        self.assertEqual(stagefix.clean_orphan_sidecars(), (3, 0, False))
        batch, = self.quarantine.iterdir()
        for old, media, peer in pairs:
            self.assertFalse(old.exists())
            self.assertEqual((batch / old.relative_to(self.root)).read_bytes(), peer.read_bytes())
            self.assertEqual(media.read_text(), "local-media")
        self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 0, False))

    def test_batch_limit_counts_only_verified_duplicates(self):
        pairs = [self._pair(n) for n in range(1, 52)]
        self.assertEqual(stagefix.clean_orphan_sidecars(max_delete=100), (0, 51, True))
        self.assertFalse(self.quarantine.exists())
        self.assertTrue(all(old.exists() for old, _, _ in pairs))
        self._touch(self._prefix(51) + "4k Vivid HDR.nfo", data="y")
        self.assertEqual(stagefix.clean_orphan_sidecars(apply=False), (50, 1, False))
        self.assertEqual(stagefix.clean_orphan_sidecars(max_delete=49), (0, 51, True))
        # 原始候选仍有 51 个，唯一符合的重复件不被其余 50 个不确定项阻挡。
        for n in range(2, 51):
            self._touch(self._prefix(n) + "4k Vivid HDR.nfo", data="y")
        self.assertEqual(stagefix.clean_orphan_sidecars(), (1, 50, False))
        self.assertTrue(all(old.exists() for old, _, _ in pairs[1:]))

    def test_different_or_missing_content_and_image_role_are_kept(self):
        nfo, _, _ = self._pair(1)
        self._touch(self._prefix(1) + "4k Vivid HDR.nfo", data="y")
        thumb, _, peer = self._pair(2, "-thumb.jpg")
        peer.rename(peer.with_name(peer.name.replace("-thumb", "-poster")))
        image, _, peer = self._pair(3, ".jpg")
        peer.unlink()
        differing, _, _ = self._pair(4, ".jpg")
        self._touch(self._prefix(4) + "4k Vivid HDR.jpg", data="y")
        empty, _, _ = self._pair(5)
        for quality in ("4k Vivid HDR", "2160p HDR"):
            self._touch(self._prefix(5) + quality + ".nfo", data="")
        blank, _, _ = self._pair(6)
        self._touch(self._prefix(6) + "4k Vivid HDR.strm", data=" \n")
        self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 6, False))
        self.assertTrue(all(f.exists() for f in (nfo, thumb, image, differing, empty, blank)))

    def test_other_series_season_or_ambiguous_media_are_kept(self):
        name = "剧名 (2026) - S01E01 - 第 1 集 - 2160p HDR.nfo"
        live = "剧名 (2026) - S01E01 - 第 1 集 - 2160p"
        for other in (live.replace("剧名", "另一剧"), live.replace("S01", "S02"),
                      live.replace("第 1 集", "第 2 集"), live.replace("E01", "E01-E02")):
            self.assertIsNone(stagefix._episode_owner([name, other + ".mkv", other + ".nfo"], name))
        old, _, _ = self._pair()
        self._touch(self._prefix() + "1080p.mkv")
        self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 1, False))
        self.assertTrue(old.exists())

    def test_fresh_sidecar_or_new_owner_blocks_quarantine(self):
        pairs = [self._pair(i) for i in (1, 2, 3)]
        for i, pair in enumerate(pairs):
            os.utime(pair[i], None)
        self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 3, False))
        self.assertTrue(all(old.exists() for old, _, _ in pairs))

    def test_links_are_never_quarantined_or_followed(self):
        target = Path(self._touch("other/file.bin"))
        for index in range(3):
            path = self._pair(index + 1)[index]
            path.unlink()
            path.symlink_to(target)
        old, _, _ = self._pair(4)
        os.link(old, Path(self.root) / "other/linked")
        self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 4, False))
        self.assertFalse(self.quarantine.exists())
        self.assertEqual(target.read_text(), "x")

    def test_backup_failure_or_symlink_root_leaves_source_untouched(self):
        old, _, _ = self._pair()
        self.quarantine.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 1, False))
        self.quarantine.unlink()
        with patch.object(stagefix.os, "fsync", side_effect=OSError("full")):
            self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 1, False))
        self.assertTrue(old.exists())

    def test_bad_backup_is_not_published_or_removed_from_media(self):
        old, _, _ = self._pair()
        read = stagefix._read_sidecar

        def corrupt_backup(fd, name):
            return b"corrupt" if name.endswith(".partial") else read(fd, name)

        with patch.object(stagefix, "_read_sidecar", side_effect=corrupt_backup):
            self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 1, False))
        self.assertTrue(old.exists())
        self.assertFalse(list(self.quarantine.rglob("*.nfo")))

    def test_replaced_original_during_backup_is_kept_even_if_bytes_match(self):
        old, _, _ = self._pair()
        publish = stagefix.os.link

        def swap_and_publish(*args, **kwargs):
            newer = old.with_suffix(".tmp")
            newer.write_bytes(old.read_bytes())
            os.utime(newer, (self.old, self.old))
            newer.replace(old)
            return publish(*args, **kwargs)

        with patch.object(stagefix.os, "link", side_effect=swap_and_publish):
            self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 1, False))
        self.assertTrue(old.exists())

    def test_changed_file_or_new_owner_during_backup_keeps_original(self):
        old, _, _ = self._pair()
        read = stagefix._read_sidecar

        def change_during_verification(fd, name):
            data = read(fd, name)
            if self.quarantine.exists() and list(self.quarantine.rglob("*.nfo")):
                self._touch(self._prefix() + "1080p.mkv")
            return data

        with patch.object(stagefix, "_read_sidecar", side_effect=change_during_verification):
            self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 1, False))
        self.assertTrue(old.exists())

    def test_snapshot_gets_fresh_view_of_pinned_directory(self):
        old, _, _ = self._pair()
        with stagefix._sidecar_dir(self.root, str(old.parent.relative_to(self.root))) as fd:
            stale = os.listdir(fd)
            listing = os.listdir

            def cached(view):
                return stale if view == fd else listing(view)

            with patch.object(stagefix.os, "listdir", side_effect=cached):
                self.assertIsNotNone(stagefix._sidecar_snapshot(fd, old.name))
                self._touch(self._prefix() + "1080p.mkv")
                self.assertIsNone(stagefix._sidecar_snapshot(fd, old.name))
        self.assertTrue(old.exists())

    def test_source_directory_changed_during_publication_keeps_original(self):
        old, _, _ = self._pair()
        publish = stagefix.os.link

        def change_and_publish(*args, **kwargs):
            (old.parent / "new.txt").write_text("other")
            stamp = old.parent.stat().st_mtime - 12
            os.utime(old.parent, (stamp, stamp))
            return publish(*args, **kwargs)

        with patch.object(stagefix.os, "link", side_effect=change_and_publish):
            self.assertEqual(stagefix.clean_orphan_sidecars(), (0, 1, False))
        self.assertTrue(old.exists())


if __name__ == "__main__":
    unittest.main()


class _FakeClient:
    """按 offset 分页返回目录项的 115 客户端桩。"""

    def __init__(self, tree, fail=None):
        self.tree = tree
        self.fail = fail or {}
        self.calls = []

    def fs_files(self, params):
        self.calls.append(params)
        cid = params["cid"]
        if cid in self.fail:
            error = self.fail[cid]
            if isinstance(error, Exception):
                raise error
            return error
        items = self.tree.get(cid, [])
        offset, limit = params.get("offset", 0), params["limit"]
        return {"state": True, "count": len(items), "data": items[offset:offset + limit]}


class ListDirTest(unittest.TestCase):
    def setUp(self):
        self._sleep = stagefix.time.sleep
        stagefix.time.sleep = lambda *_: None

    def tearDown(self):
        stagefix.time.sleep = self._sleep

    def test_paginates_large_dir(self):
        items = [{"n": f"f{i}.mkv", "fid": i} for i in range(2500)]
        client = _FakeClient({1: items})
        self.assertEqual(len(stagefix.list_dir(client, 1)), 2500)
        self.assertEqual([c["offset"] for c in client.calls], [0, 1000, 2000])

    def test_rate_limit_detected(self):
        client = _FakeClient({}, fail={1: {"state": False, "errno": 770004, "error": "访问频繁"}})
        with self.assertRaises(stagefix.StageRateLimited):
            stagefix.list_dir(client, 1)

    def test_walk_aborts_on_rate_limit(self):
        tree = {1: [{"n": "A", "cid": 2}, {"n": "x.mkv**.mp-stage-ab", "fid": 9, "s": 1}], 2: []}
        client = _FakeClient(tree, fail={2: RuntimeError("errno 770004")})
        findings, visited, aborted = stagefix.walk(client, 1)
        self.assertEqual(len(findings), 1)
        self.assertEqual(aborted, "115 限流")

    def test_walk_aborts_after_consecutive_failures(self):
        tree = {1: [{"n": d, "cid": c} for d, c in (("A", 2), ("B", 3), ("C", 4), ("D", 5))]}
        client = _FakeClient(tree, fail={c: RuntimeError("boom") for c in (2, 3, 4)})
        _, visited, aborted = stagefix.walk(client, 1)
        self.assertEqual(visited, 4)
        self.assertIn("连续 3 次", aborted)
