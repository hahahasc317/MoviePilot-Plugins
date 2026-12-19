"""首次订阅单集上传失败。SQLite 合成案例只用本地虚拟数据。"""

import json
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from test_bitrateselector import make_plugin, make_subscribe
from bitrateselector import recovery as rc


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.db = db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("""
        CREATE TABLE transferpending(terminal_history_id, task_id, execution_state, retry_count, retry_due_at,
            review_decision, lease_owner, src_path, updated_at, planning_input, checkpoint_payload);
        CREATE TABLE transferhistory(id, src, date, media_id, title, year, seasons, episodes, download_hash,
            downloader, transfer_task_id, status, failure_stage, src_storage, dest, media_source, type,
            auto_paused, episode_group);
        CREATE TABLE downloadhistory(id, note, download_hash, downloader, media_source, media_id, type,
            seasons, episodes, year, title, date, owner_identity, episode_group);
        CREATE TABLE downloadtask(history_id, download_hash, downloader);
        CREATE TABLE subscribe(id, season, media_source, media_id, state, best_version, best_version_full,
            owner_identity, year, name, type, date, episode_group);
        CREATE TABLE transferexecutionstep(task_id, kind, state, attempt_count);
        CREATE TABLE downloadpending(media_source, media_id);
        CREATE TABLE folders(id, path);
        CREATE TABLE files(parent_id, name);
        INSERT INTO subscribe VALUES(7,1,'themoviedb','123','R',1,0,'owner','2025','测试剧','电视剧','2025-01-01',NULL);
        INSERT INTO downloadtask VALUES(8,'abc','client');
        INSERT INTO transferexecutionstep VALUES(4,'materialize_target','failed',4);
        INSERT INTO transferhistory VALUES(9,'/downloads/S01E02.mkv','2025-01-03 10:00:00','123','测试剧',
            '2025','S01','E02','abc','client',4,0,'transfer','local',NULL,'themoviedb','电视剧',0,NULL);
        """)
        self.now = time.mktime(time.strptime("2025-01-05", "%Y-%m-%d"))
        self.note = {
            "source": "Subscribe|" + json.dumps(dict(id=7, media_id="123", media_source="themoviedb", season=1)),
            "subscription_download": dict(subscription_id=7, submission_type="initial", best_version_full=False,
                                          initial_episodes=[2], upgrade_episodes=[]),
        }
        source = dict(media_id="123", media_source="themoviedb", media_type="电视剧",
                      options=dict(manual=False, download_hash="abc", _storage_identity={"types": {"dest": "115网盘Plus"}}))
        target = "/最近接收/测试剧 (2025)/Season 1/S01E02.mkv"
        checkpoint = dict(target_storage="dest", final_target_path=target,
                          resolved_transfer_type="copy", items=[{"target_path": target}])
        db.execute("""INSERT INTO transferpending VALUES(9,4,'failed',3,NULL,NULL,NULL,'/downloads/S01E02.mkv',
                   '2025-01-03 10:00:05',?,?)""", (json.dumps(source), json.dumps(checkpoint)))
        db.execute("""INSERT INTO downloadhistory VALUES(8,?,'abc','client','themoviedb','123','电视剧',
                   'S01','E02','2025','测试剧','2025-01-02','owner',NULL)""", (json.dumps(self.note),))
        self.item, = rc.failures(db, self.now)
        self.sub = make_subscribe(id=7, media_id="123", episode_priority={"1": 99, "2": 80, "3": 92},
                                  state="R", total_episode=3, start_episode=1, note=[1, 2, 3],
                                  episode_group=None, lack_episode=0)
        self.priority = NS(compute_lack_episode=lambda s: 3 - len(s.note),
                           get_best_version_current_priority=lambda s, values: 0)

    def test_history_only_and_time_gate(self):
        self.assertEqual(self.item.episode, 2)
        self.assertEqual(rc.failures(self.db, self.now - 86400), [])
        self.assertEqual(rc.failures(self.db, self.now + 30 * 86400), [])
        self.db.execute("INSERT INTO downloadpending VALUES('themoviedb','123')")
        self.assertEqual(rc.failures(self.db, self.now), [])

    def test_requires_terminal_failure_and_matching_owner(self):
        for stmt in ["transferpending SET retry_count=1", "transferpending SET retry_due_at='soon'",
                     "transferpending SET execution_state='running'", "transferpending SET lease_owner='active'",
                     "transferpending SET review_decision='manual'", "transferhistory SET status=1",
                     "transferhistory SET src_storage='remote'", "transferhistory SET episode_group='alt'",
                     "transferexecutionstep SET state='pending'", "subscribe SET owner_identity='other'",
                     "subscribe SET best_version_full=1", "subscribe SET state='S'",
                     "downloadtask SET downloader='second'", "downloadtask SET history_id=99", "transferpending SET planning_input='{'"]:
            with self.subTest(stmt=stmt):
                self.db.execute("SAVEPOINT test")
                self.db.execute("UPDATE " + stmt)
                self.assertEqual(rc.failures(self.db, self.now), [])
                self.db.execute("ROLLBACK TO test")
                self.db.execute("RELEASE test")

    def test_upgrade_manual_multi_episode_never_undone(self):
        for bad in [dict(submission_type="upgrade"), dict(subscription_id=8),
                    dict(initial_episodes=[1, 2]), dict(upgrade_episodes=[2])]:
            data = {**self.note, "subscription_download": {**self.note["subscription_download"], **bad}}
            self.db.execute("UPDATE downloadhistory SET note=?", (json.dumps(data),))
            self.assertFalse(rc.failures(self.db, self.now))
        self.db.execute("UPDATE downloadhistory SET note=?", (json.dumps({**self.note, "source": "manual"}),))
        self.assertFalse(rc.failures(self.db, self.now))

    def test_new_download_even_same_hash_blocks_recovery(self):
        self.db.execute("""INSERT INTO downloadhistory(id, media_source,media_id,seasons,episodes,type,download_hash)
                           VALUES(11,'themoviedb','123','S01','E02','电视剧','abc')""")
        self.assertFalse(rc.failures(self.db, self.now))

    def test_other_file_already_transferred_and_ambiguous_ranges(self):
        self.assertFalse(rc._overlap("E01、E03-E08", 2))
        self.db.execute("""INSERT INTO transferhistory(id,media_source,media_id,seasons,episodes,type,status)
                           VALUES(12,'themoviedb','123','S01','E01、E03-E05','电视剧',1)""")
        self.assertEqual(rc.failures(self.db, self.now), [self.item])
        for code in ["E02", "E01-E03", "E01、E02-E06", "", "全部", "E04-E01", None]:
            self.db.execute("UPDATE transferhistory SET episodes=? WHERE id=12", (code,))
            self.assertFalse(rc.failures(self.db, self.now))

    def test_only_one_episode_changes_and_counters_recomputed(self):
        self.assertEqual(rc.plan_repair(self.sub, self.item, self.priority), {
            "note": [1, 3], "episode_priority": {"1": 99, "3": 92}, "lack_episode": 1, "current_priority": 0})
        self.assertEqual(self.sub.note, [1, 2, 3])
        self.assertEqual(self.sub.episode_priority["2"], 80)
        for bad in [dict(lack_episode=1), dict(start_episode=3), dict(state="S"), dict(best_version_full=True),
                    dict(episode_group="alt"), dict(note=[1, 3]), dict(note=[1, 2, 2]),
                    dict(episode_priority={"2": 0}), dict(media_id="321")]:
            current = NS(**{**vars(self.sub), **bad})
            self.assertIsNone(rc.plan_repair(current, self.item, self.priority))

    def test_revalidation_observes_same_episode_concurrent_writes(self):
        before = rc._revision(self.sub)
        plan = rc.plan_repair(self.sub, self.item, self.priority)
        self.sub.episode_priority["2"] = 99
        self.assertEqual(rc.plan_repair(self.sub, self.item, self.priority), plan)
        self.assertNotEqual(rc._revision(self.sub), before)
        tx = Mock()
        tx.connection.return_value = NS(dialect=NS(name="sqlite"), engine=NS(url=NS(database="/config/user.db")),
                                        exec_driver_sql=Mock())
        from contextlib import nullcontext
        service = Mock()
        service.get.return_value = self.sub
        with patch.object(rc, "failures", return_value=[self.item]):
            self.assertFalse(rc._apply(self.item, plan, before, self.priority, self.db,
                                       lambda: nullcontext(tx), lambda _: service))
        tx.commit.assert_not_called()
        service.update.assert_not_called()

    def test_downloader_requires_affirmative_connection(self):
        other = NS(hash="DEF", downloader="client")
        same = NS(hash="ABC", downloader="client")
        for answers, ok in [([None], False), ([[same]], False), ([[], []], False),
                            ([[], [same, other]], False), ([[], [NS(hash="D", downloader="second")]], False),
                            ([[], [other]], True)]:
            chain = Mock()
            chain.list_torrents.side_effect = answers
            self.assertEqual(rc._downloader_absent(chain, self.item), ok)
            self.assertTrue(all(c.kwargs["include_all_tags"] for c in chain.list_torrents.call_args_list))

    def test_unknown_or_multiple_seasons_hold_recovery(self):
        self.db.execute("""INSERT INTO transferhistory(id,media_source,media_id,seasons,episodes,type,status)
                           VALUES(12,'themoviedb','123','S02','E02','电视剧',1)""")
        self.assertEqual(rc.failures(self.db, self.now), [self.item])
        for code in ["S1", "S01-S02", "", None]:
            self.db.execute("UPDATE transferhistory SET seasons=? WHERE id=12", (code,))
            self.assertEqual(rc.failures(self.db, self.now), [])

    def test_transaction_rechecks_history_and_readback(self):
        from contextlib import nullcontext
        before = rc._revision(self.sub)
        plan = rc.plan_repair(self.sub, self.item, self.priority)
        for present, written in ((False, False), (True, False), (True, True)):
            tx = Mock()
            tx.connection.return_value = NS(dialect=NS(name="sqlite"), engine=NS(url=NS(database="/config/user.db")),
                                            exec_driver_sql=Mock())
            service = Mock()
            service.get.side_effect = [self.sub, NS(**plan) if written else self.sub]
            with patch.object(rc, "failures", return_value=[self.item] if present else []):
                self.assertEqual(rc._apply(self.item, plan, before, self.priority, self.db,
                                           lambda: nullcontext(tx), lambda _: service), written)
            self.assertEqual(service.update.call_count, int(present))
            self.assertEqual(tx.commit.call_count, int(written))
            tx.connection.return_value.exec_driver_sql.assert_called_once_with("BEGIN IMMEDIATE")

    def test_not_a_mounted_source_never_counts_as_missing(self):
        with patch.object(Path, "is_mount", return_value=False):
            self.assertFalse(rc._source_absent(self.item.source))

    def test_local_nfo_and_neighbors_required(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            folder = root / "测试剧 (2025)" / "Season 1"
            folder.mkdir(parents=True)
            (folder.parent / "tvshow.nfo").write_text("<tvshow><tmdbid>123</tmdbid></tvshow>")
            self.assertIsNone(rc.local_directory(root, self.item))
            (folder / "S01E01.strm").write_text("ok")
            self.assertEqual(rc.local_directory(root, self.item), {1})
            (folder / "S01E02.mp4").write_text("ok")
            self.assertIsNone(rc.local_directory(root, self.item))
            (folder / "S01E02.mp4").rename(folder / "unlabelled.mp4")
            self.assertIsNone(rc.local_directory(root, self.item))

    def test_cloud_must_match_full_directory_and_index(self):
        self.db.execute("INSERT INTO folders VALUES(10,?)", (str(self.item.target.parent),))
        self.db.execute("INSERT INTO files VALUES(10,'S01E01.mkv')")
        client = Mock()
        path = [{"cid": i, "name": name} for i, name in enumerate(self.item.target.parent.parts)]
        path[-1]["cid"] = 10
        good = dict(cid=10, state=True, count=1, offset=0, path=path, data=[dict(fid=1, cid=10, n="S01E01.mkv")])
        client.fs_files.return_value = good
        self.assertTrue(rc.remote_absent(client, self.db, self.item, {1}))
        for patch_data in [dict(count=2), dict(state=False), dict(path=path[:-1]), dict(offset=1),
                           dict(data=[dict(fid=2, cid=10, n="S01E02.mkv")])]:
            client.fs_files.return_value = {**good, **patch_data}
            self.assertFalse(rc.remote_absent(client, self.db, self.item, {1}))

    def test_opt_in_does_not_add_scheduler_or_block_original_seed_on_error(self):
        plugin = make_plugin(_notify=False)
        plugin._safe_repair_missing_records = Mock()
        plugin.seed_baselines_from_library = Mock(return_value={"success": True})
        with patch.object(rc, "recover", side_effect=RuntimeError("offline")) as recover:
            plugin._safe_seed_baselines()
            recover.assert_not_called()
            plugin._recover_failed_episodes = True
            self.assertTrue(plugin._safe_seed_baselines()["success"])
            recover.assert_called_once()
