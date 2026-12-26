"""仅用模拟 qB、Emby 和临时数据库回放下载对账。"""

from contextlib import contextmanager
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import Mock, patch

from test_mpstagefixer_schedule import load_plugin
from test_mpstagefixer_stagefix import stagefix


@contextmanager
def modules():
    root = Path(__file__).resolve().parents[1] / "plugins.v3" / "mpstagefixer"
    pkg = ModuleType("sample_stage")
    pkg.__path__ = [str(root)]
    pkg.stagefix = stagefix
    with patch.dict(sys.modules, {"sample_stage": pkg, "sample_stage.stagefix": stagefix}):
        for name in ("linkreview", "completion", "receipts"):
            key = f"sample_stage.{name}"
            spec = spec_from_file_location(key, root / (name + ".py"))
            mod = module_from_spec(spec)
            sys.modules[key] = mod
            setattr(pkg, name, mod)
            spec.loader.exec_module(mod)
        yield pkg


NOW = 2000000000
TASK = dict(hash="a" * 40, completion_on=NOW - 1800, added_on=NOW - 4000, size=50, progress=1)
FILES = [dict(name=f"Test S02/Test.S02E{i:02d}.mkv", priority=1, size=25, progress=1) for i in (2, 3)]
URL = "https://example.invalid"
TITLE = "测试节目 (2030) - S02E02 - 第 2 集 - "


class CompletionTest(unittest.TestCase):
    def setUp(self):
        ctx = modules()
        self.pkg = ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.c = self.pkg.completion
        self.r = self.pkg.receipts
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE downloadhistory (id,downloader,download_hash,note);
            CREATE TABLE downloadtask (history_id,downloader,download_hash);
            CREATE TABLE transferpending (src_path,execution_state,retry_due_at,lease_owner);
            CREATE TABLE transferhistory (id,src,dest,src_fileitem,dest_fileitem,status,media_id,seasons,episodes,
                                          media_source,type,download_hash,downloader,date,src_storage);
        """)
        note = json.dumps(dict(source='Subscribe|{"id":77}', subscription_download={"subscription_id": 77}))
        self.db.execute("INSERT INTO downloadhistory VALUES (1,'qb',?,?)", (TASK["hash"], note))
        self.db.execute("INSERT INTO downloadtask VALUES (1,'qb',?)", (TASK["hash"],))
        self.qb = Mock()
        self.qb.name = "qb"
        self.qb.completed.return_value = [dict(TASK)]
        self.qb.files.return_value = [*FILES,
                                      dict(name="Sample/a.mkv", priority=1, size=5, progress=1),
                                      dict(name="Test/audio.flac", priority=1),
                                      dict(name="Test/trailer.mkv", priority=1),
                                      dict(name="Test/future.mp4", priority=0, progress=0)]
        self.verify = Mock(return_value="")
        self.state = {}
        self.manual = set()

    def transfer(self, name, manual=False, size=25, status=1):
        self.db.execute("""
          INSERT INTO transferhistory VALUES(1,?,'/remote',?,'{}',?,1,'S02','E02','themoviedb',
                                             '电视剧',?,'qb','2034-01-01','local')
        """, ("/downloads/" + name, json.dumps({"size": size}), status, None if manual else TASK["hash"]))

    def check(self, seconds=0):
        self.state, review, notices = self.c.collect(
            self.db, self.qb, self.verify, self.state, self.manual, NOW + seconds)
        return review, notices

    def test_repeated_lookup_errors_back_off(self):
        self.transfer(FILES[0]["name"])
        self.verify.side_effect = ValueError("unavailable")
        self.assertEqual(self.check()[0]["incomplete"], 1)
        self.assertEqual(self.check(900)[0]["incomplete"], 1)
        self.assertEqual(self.check(1800)[0]["incomplete"], 0)
        self.assertEqual(self.check(2700)[0]["incomplete"], 1)
        self.assertEqual(self.verify.call_count, 3)

    def test_emby_budget_reuses_cached_parent(self):
        client = object.__new__(self.r._Emby)
        client.cache = {i: [i] for i in range(12)}
        self.assertEqual(client.items(11), [11])
        with self.assertRaises(self.c.ReviewLimit):
            client.items(12)

    def test_budget_preserves_alert_and_does_not_back_off(self):
        self.check()
        self.assertEqual(self.check(1800)[0]["alerts"], 1)
        self.transfer(FILES[0]["name"])
        self.transfer(FILES[1]["name"])
        self.verify.side_effect = self.c.ReviewLimit("full")
        report, notices = self.check(2700)
        self.assertEqual((report["budget_deferred"], report["pending"], report["alerts"]), (1, 1, 1))
        self.assertEqual((report["incomplete"], report["unconfirmed"], notices), (0, 0, []))
        old = next(iter(self.state.values()))
        self.assertNotIn("failures", old)
        self.assertNotIn("retry_after", old)
        self.verify.side_effect = None
        self.assertEqual(self.check(3600)[0]["cleared"], 1)

    def test_single_large_task_does_not_starve_other_tasks(self):
        self.transfer(FILES[0]["name"])
        self.verify.side_effect = self.c.ReviewLimit("full")
        hashes = [f"{i:040x}" for i in range(1, self.c.MAX_TASKS + 2)]
        self.qb.completed.return_value.extend(dict(TASK, hash=h) for h in hashes)
        with patch.object(self.c, "_subscription", return_value=True):
            first, _ = self.check()
            self.assertEqual(first["pending"], len(hashes) + 1)
            self.assertEqual(first["budget_deferred"], self.c.MAX_TASKS)
            self.qb.files.reset_mock()
            second, _ = self.check(900)
            self.assertEqual(self.qb.files.call_args_list[0].args, (hashes[0],))
            self.assertEqual((second["checked"], second["pending"]), (self.c.MAX_TASKS, 2))

    def test_partial_round_prioritises_unchecked_task(self):
        self.transfer(FILES[0]["name"])
        self.verify.side_effect = self.c.ReviewLimit("full")
        self.qb.completed.return_value.insert(0, dict(TASK, hash="b" * 40))
        self.manual.add("b" * 40)
        first, _ = self.check()
        self.assertEqual((first["checked"], first["budget_deferred"], first["pending"]), (1, 1, 1))
        self.assertNotIn(self.c._key(TASK), self.state)
        self.qb.files.reset_mock()
        self.verify.side_effect = None
        self.check(900)
        self.assertEqual(self.qb.files.call_args_list[0].args, (TASK["hash"],))

    def test_series_alias_uses_only_exact_parent(self):
        client = object.__new__(self.r._Emby)
        link = Path("/media/example/Season 1/test.strm")
        show = dict(Type="Series", ProviderIds={"Tmdb": "42"})
        row = dict(type="电视剧", media_source="themoviedb", media_id="42")
        client.cache = {None: [dict(show, Id="a", Path="/media/other"),
                               dict(show, Id="b", Path="/media/example")],
                        "b": [dict(Path=str(link))]}
        self.assertEqual(client.find(row, link)["Path"], str(link))
        client.cache[None][0]["Path"] = "/media/example"
        with self.assertRaises(ValueError):
            client.find(row, link)

    def test_two_observations_once_per_task_recovered_after_single_file_imports(self):
        self.assertEqual(self.check(-1)[0]["checked"], 0)
        first, notices = self.check()
        self.assertEqual((first["files"], first["waiting"], notices), (2, 1, []))
        self.assertEqual(self.check(900)[1], [])
        second, notices = self.check(1800)
        self.assertEqual((second["alerts"], len(notices)), (1, 1))
        self.assertIn("缺少整理回执 2", notices[0])
        self.assertNotIn(TASK["hash"], json.dumps([self.state, second, notices]))
        self.transfer(FILES[0]["name"])
        self.assertEqual(self.check(2700)[1], [])
        self.transfer(FILES[1]["name"])
        final, notices = self.check(3600)
        self.assertEqual((final["alerts"], final["cleared"], notices), (0, 1, []))
        self.qb.files.reset_mock()
        self.check(4500)
        self.qb.files.assert_not_called()

    def test_late_discovery_still_requires_second_confirmation(self):
        self.assertFalse(self.check(7200)[1])
        self.assertFalse(self.check(7201)[1])
        self.assertTrue(self.check(8100)[1])

    def test_activation_excludes_historical_issues_but_allows_manual_registration(self):
        for delta in [0, 1800, 2700]:
            self.state, review, notices = self.c.collect(
                self.db, self.qb, self.verify, self.state, self.manual, NOW + delta, started=NOW)
            self.assertEqual((review["historical"], review["historical_issues"]), (1, 2))
            self.assertEqual((review["waiting"], review["alerts"], notices), (0, 0, []))
        self.assertEqual(self.qb.files.call_count, 1)
        self.manual.add(TASK["hash"])
        for delta in [3600, 4500]:
            self.state, review, notices = self.c.collect(
                self.db, self.qb, self.verify, self.state, self.manual, NOW + delta, started=NOW)
            self.assertEqual(review["historical"], 0)
        self.assertEqual(len(notices), 1)

    def test_registered_manual_backfill_and_manual_receipts(self):
        self.db.execute("DELETE FROM downloadtask")
        self.assertEqual(self.check()[0]["checked"], 0)
        self.manual = self.c.registered(TASK["hash"].upper())
        self.assertEqual(self.check()[0]["checked"], 1)
        for item in FILES:
            self.transfer(item["name"], manual=True)
        self.assertFalse(self.check(1800)[1])
        self.assertEqual(self.verify.call_count, 2)
        for token in ("*", "123", "g" * 40, ",".join([TASK["hash"]] * 21)):
            with self.assertRaises(ValueError):
                self.c.registered(token)

    def test_wrong_downloader_and_non_subscription_never_adopted(self):
        self.qb.name = "other"
        self.assertFalse(self.check()[0]["checked"])
        self.qb.name = "qb"
        self.db.execute("UPDATE downloadhistory SET note='{}'")
        self.assertFalse(self.check()[0]["checked"])
        self.assertFalse(self.qb.files.called)

    def test_cancel_manual_observation_retire_without_claiming_success(self):
        self.db.execute("DELETE FROM downloadtask")
        self.manual = {TASK["hash"]}
        self.check()
        self.assertEqual(self.check(1800)[0]["alerts"], 1)
        self.manual.clear()
        report, notices = self.check(2700)
        self.assertEqual((report["alerts"], report["cleared"], notices), (0, 0, []))

    def test_progress_to_new_stage_resets_observation_window(self):
        self.check()
        for item in FILES:
            self.transfer(item["name"])
        self.verify.return_value = "缺少 STRM"
        self.assertEqual(self.check(1800)[1], [])
        self.verify.return_value = "资料缺剧照"
        self.assertEqual(self.check(2700)[1], [])
        self.assertIn("资料缺剧照 2", self.check(3600)[1][0])

    def test_non_video_tasks_do_not_starve_the_queue(self):
        other = dict(TASK, hash="b" * 40)
        self.manual = {other["hash"]}
        self.qb.completed.return_value = [other, TASK]
        self.qb.files.side_effect = [[dict(name="a.flac")], FILES]
        with patch.object(self.c, "MAX_TASKS", 1):
            self.assertEqual(self.check()[0]["pending"], 1)
            self.assertEqual(self.check(900)[0]["files"], 2)

    def test_skip_unselected_old_active_and_incomplete(self):
        for updates in (dict(progress=0.9), dict(completion_on=NOW+60), dict(completion_on=0),
                        dict(added_on=NOW-830000, completion_on=NOW-800000)):
            self.qb.completed.return_value = [dict(TASK, **updates)]
            self.assertFalse(self.check()[0]["checked"])
        self.qb.completed.return_value = [TASK]
        for updates in (dict(priority=0), dict(progress=0), dict(name="../file.mkv"), dict(name="Preview/a.mp4")):
            self.qb.files.return_value = [dict(FILES[0], **updates)]
            self.assertFalse(self.check()[0]["checked"])

    def test_pending_folder_file_and_retry_are_not_missing(self):
        for path, state, due in (("/downloads/Test S02", "running", None),
                                 ("/downloads/" + FILES[0]["name"], "failed", "later"),
                                 ("/downloads/" + FILES[1]["name"], "queued", None)):
            self.db.execute("DELETE FROM transferpending")
            self.db.execute("INSERT INTO transferpending VALUES (?,?,?,NULL)", (path, state, due))
            self.state = {}
            self.check()
            self.assertFalse(self.check(1800)[1])
        self.db.execute("DELETE FROM transferpending")
        self.assertFalse(self.check(2700)[1])
        self.assertTrue(self.check(3600)[1])

    def test_issue_breakdown_and_verifier_unavailable_does_not_clear(self):
        self.transfer(FILES[0]["name"])
        self.transfer(FILES[1]["name"], status=0)
        self.verify.return_value = "资料缺剧照"
        self.assertEqual(self.check()[0]["metadata"], 1)
        report, _ = self.check(1800)
        self.assertIn("整理失败 1", report["details"][0])
        self.verify.side_effect = ValueError("offline")
        report, notices = self.check(2700)
        self.assertEqual((report["alerts"], report["cleared"], report["incomplete"], notices), (1, 0, 1, []))
        self.assertNotIn("offline", str(report))

    def test_ambiguous_source_size_not_considered_imported(self):
        self.transfer(FILES[0]["name"], size=90)
        self.check()
        self.assertIn("来源待核", self.check(1800)[1][0])
        self.verify.assert_not_called()

    def test_hosts_and_no_redirect(self):
        self.assertEqual(self.r._origin({"host": "127.0.0.1:9999"}), "http://127.0.0.1:9999")
        self.assertEqual(self.r._origin({"host": URL + "/"}), URL)
        for host in ("https://n@host.invalid", URL + "/path", "http://example.invalid",
                     "https://example.invalid?foo", "file:///tmp/conf"):
            with self.assertRaises(ValueError):
                self.r._origin({"host": host})

    def test_daily_missing_sources_are_not_library_alerts(self):
        self.db.execute("ALTER TABLE downloadhistory ADD COLUMN seasons TEXT DEFAULT 'S01'")
        self.db.execute("ALTER TABLE downloadhistory ADD COLUMN episodes TEXT DEFAULT 'E12'")
        client = Mock(name="client")
        client.name = "qb"
        missing = dict(hash=TASK["hash"], state="missingFiles", name="private")
        client.errored.return_value = [missing, missing, dict(hash="b"*40,state="error"),
                                       dict(hash="x", state="error")]
        with patch.object(self.c,"readonly",return_value=self.db), patch.object(self.r,"Downloader") as cls:
            cls.return_value.__enter__.return_value = client
            report = self.r.source_problems(Path("mock"))
        self.assertEqual(report,dict(missing=1,error=0,limited=False,
                                     details=["订阅 77 S01E12 · 下载源文件缺失"]))
        self.assertNotIn("private",str(report))
        self.assertNotIn(TASK["hash"],str(report))
        self.assertIsNone(self.r._NoRedirect().redirect_request(None))

    def test_clients_are_read_only_except_qb_auth_and_request_exact_emby_path(self):
        self.db.execute("CREATE TABLE systemconfig(key,value)")
        qb = dict(name="qb", type="qbittorrent", enabled=True,
                  config=dict(host=URL, username="test", password="sample"))
        em = dict(type="emby", enabled=True, config=dict(host=URL, apikey="example"))
        self.db.executemany("INSERT INTO systemconfig VALUES(?,?)", [
            ("Downloaders", json.dumps([qb])), ("MediaServers", json.dumps([em]))])
        qb_api = Mock()
        qb_api.Client.return_value.torrents_info.return_value = [TASK]
        qb_api.Client.return_value.torrents_files.return_value = FILES
        with patch.dict(sys.modules, {"qbittorrentapi": qb_api}):
            downloader = self.r.Downloader(self.db)
        with downloader as service:
            self.assertEqual(service.completed(), [TASK])
            self.assertEqual(service.files(TASK["hash"]), FILES)
        self.assertEqual([call[0] for call in downloader.client.method_calls],
                         ["auth_log_in", "torrents_info", "torrents_files", "auth_log_out"])
        self.assertFalse(qb_api.Client.call_args.kwargs["REQUESTS_ARGS"]["allow_redirects"])
        client = self.r._Emby(self.db)
        series = dict(Type="Series", Id="3", ProviderIds={"Tmdb": "111"})
        entry = dict(Type="Episode", Path="/media/show/ep.strm")
        client.call = Mock(side_effect=[{"Items": [series]}, {"Items": [entry]}])
        row = dict(type="电视剧", media_id="111", media_source="themoviedb")
        self.assertEqual(client.find(row, Path(entry["Path"])), entry)
        self.assertIsNone(client.find(row, Path("/media/other/ep.strm")))
        self.assertEqual(client.call.call_count, 2)

    def test_reject_unsafe_nfo(self):
        with tempfile.TemporaryDirectory() as temp:
            file = Path(temp).resolve() / "test.nfo"
            file.write_text("<!DOCTYPE ep><ep/>")
            with self.assertRaises(ValueError):
                self.r._nfo(file)
            link = file.with_name("link.nfo")
            link.symlink_to(file)
            with self.assertRaises(ValueError):
                self.r._nfo(link)

    def test_verifier_indexes_link_emby_and_candidate_old_metadata(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        link = root / (TITLE + "2160p.strm")
        target = "/最近接收/" + link.with_suffix(".mkv").name
        receipt = dict(fileid="123", path=target)
        row = dict(dest=target, dest_fileitem=json.dumps(receipt), media_id=1, episodes="E02",
                   type="电视剧", media_source="themoviedb", id=7, seasons="S02")
        self.db.execute("CREATE TABLE files(path,id,size,pickcode)")
        with patch.object(self.pkg.linkreview, "configured_address", return_value=URL):
            verify = self.r.Verifier(self.db, root / "db", root)
        verify.index = self.db
        verify.emby = Mock()
        verify.to_id = Mock(return_value=456)
        self.assertEqual(verify(row, 25), "115 索引待核")
        self.transfer(FILES[0]["name"])
        self.db.execute("UPDATE transferhistory SET id=8")
        with self.assertRaises(ValueError):
            verify(row, 25)
        self.db.execute("INSERT INTO files VALUES(?,123,25,?)", (target, "a" * 17))
        self.assertEqual(verify(row, 25), "缺少 STRM")
        link.write_text(URL + "/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=" + "b" * 17)
        self.assertIn("编号待核", verify(row, 25))
        verify.to_id.return_value = 123
        verify.emby.find.side_effect = ValueError("多个剧集目录")
        with self.assertRaises(ValueError):
            verify(row, 25)
        self.assertFalse(verify.offline)
        verify.emby.find.side_effect = None
        verify.emby.find.return_value = None
        self.assertIn("Emby", verify(row, 25))
        verify.emby.find.return_value = dict(Type="Episode", Name="测试集", ParentIndexNumber=2, IndexNumber=2,
                                             ProviderIds={"Tmdb": "8"})
        self.assertEqual(verify(row, 25), "资料缺 NFO")
        nfo = ("<episodedetails><season>2</season><episode>2</episode><tmdbid>8</tmdbid>"
               "<title>测试集</title><plot>示例</plot></episodedetails>")
        link.with_suffix(".nfo").write_text(nfo)
        old = root / (TITLE + "1080p.nfo")
        old.write_text(nfo.replace(">8<", ">9<"))
        old.with_suffix(".jpg").write_bytes(b"image")
        self.assertEqual(verify(row, 25), "资料缺剧照")
        old.write_text(nfo)
        self.assertIn("同集旧版", verify(row, 25))
        link.with_suffix(".jpg").write_bytes(b"image")
        self.assertEqual(verify(row, 25), "")
        self.assertTrue(old.exists())
        self.assertEqual(old.read_text(), nfo)
        verify.emby.find.side_effect = OSError("临时中断")
        with self.assertRaises(ValueError):
            verify(row, 25)
        self.assertTrue(verify.offline)
        verify.offline = False
        self.db.execute("UPDATE files SET id=456")
        with self.assertRaises(ValueError):
            verify(row, 25)

    def test_defaults_and_independent_schedule(self):
        plugin = load_plugin()
        item = plugin.MPStageFixer()
        self.assertFalse(item.get_form()[1]["completion_review"])
        plugin.CronTrigger = Mock()
        item.get_data = Mock(return_value={})
        item.save_data = Mock()
        item.init_plugin({"enabled": True})
        self.assertNotIn("MPStageFixerCompletion", [v["id"] for v in item.get_service()])
        item.init_plugin({"enabled": True, "completion_review": True})
        self.assertIn("MPStageFixerCompletion", [v["id"] for v in item.get_service()])
        item.save_data.assert_called_once_with("completion_started_at", {"at": item._activation})

    def test_metadata_rescan_and_actionable_priority(self):
        for item in FILES:
            self.transfer(item["name"])
        self.verify.return_value = "资料缺剧照"
        self.check()
        report, notices = self.check(1800)
        self.assertEqual((report["metadata_alerts"], report["video_alerts"]), (1, 0))
        self.assertTrue(notices[0].startswith("【资料】"))
        self.assertEqual(self.check(2700)[0]["checked"], 0)
        self.verify.return_value = "缺少 STRM"
        self.assertFalse(self.check(9000)[1])
        report, notices = self.check(9900)
        self.assertEqual((report["metadata_alerts"], report["video_alerts"]), (0, 1))
        self.assertTrue(notices[0].startswith("【入库】"))
        self.assertFalse(self.check(10800)[1])

    def test_disappearing_tasks_are_not_successes(self):
        self.check()
        self.check(1800)
        self.qb.completed.return_value = []
        self.assertEqual(self.check(2700)[0]["alerts"], 1)
        other = dict(TASK, hash="b" * 40)
        with patch.object(self.c, "MAX_COMPLETED", 1):
            self.qb.completed.return_value = [other]
            self.assertEqual(self.check(3600)[0]["alerts"], 1)
        self.assertEqual(self.check(4500)[0]["alerts"], 1)
        self.qb.completed.return_value = [TASK, other]
        self.assertEqual(self.check(5400)[0]["alerts"], 1)
        self.qb.completed.return_value = [other]
        self.assertEqual(self.check(6300)[0]["alerts"], 1)
        report, _ = self.check(7200)
        self.assertEqual((report["alerts"], report["retired"], report["cleared"]), (0, 1, 0))

    def test_old_alerts_expire_by_completion_not_last_scan(self):
        self.check()
        self.check(1800)
        self.assertEqual(self.check(self.c.WINDOW - 2700)[0]["alerts"], 1)
        self.assertEqual(self.check(self.c.WINDOW)[0]["alerts"], 0)

    def test_alert_retry_delay_survives_failures(self):
        self.transfer(FILES[0]["name"])
        self.check()
        self.check(1800)
        self.verify.side_effect = ValueError("offline")
        self.assertEqual(self.check(2700)[0]["unconfirmed"], 1)
        self.assertEqual(self.check(3600)[0]["incomplete"], 1)
        report, _ = self.check(4500)
        self.assertEqual((report["incomplete"], report["unconfirmed"], report["video_alerts"]), (0, 1, 0))
        self.assertIn("上次记录", report["details"][0])

    def test_first_affected_file_and_no_false_clear(self):
        self.transfer(FILES[0]["name"])
        self.check()
        _, messages = self.check(1800)
        self.assertIn("S02E03", messages[0])
        self.assertNotIn("S02E02", messages[0])
        self.assertNotIn("等 2 个文件", messages[0])

    def setup_alternate(self, failed=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        link = root / (TITLE + "2160p.strm")
        target = "/最近接收/" + link.with_suffix(".mkv").name
        receipt = dict(fileid="123", path=target, size=60, storage="drive")
        self.db.executescript("""
            ALTER TABLE downloadhistory ADD COLUMN media_id TEXT;
            ALTER TABLE downloadhistory ADD COLUMN media_source TEXT;
            ALTER TABLE downloadhistory ADD COLUMN type TEXT;
            ALTER TABLE downloadhistory ADD COLUMN episode_group;
            ALTER TABLE downloadhistory ADD COLUMN seasons TEXT;
            ALTER TABLE transferhistory ADD COLUMN episode_group;
            ALTER TABLE transferhistory ADD COLUMN episode_part;
            ALTER TABLE transferhistory ADD COLUMN episode_offset;
            ALTER TABLE transferhistory ADD COLUMN episode_detail;
            ALTER TABLE transferhistory ADD COLUMN episode_format;
            ALTER TABLE transferhistory ADD COLUMN dest_storage;
            CREATE TABLE files(path,id,size,pickcode);
        """)
        note = dict(source='Subscribe|{"id":77}',
                    subscription_download=dict(subscription_id=77, initial_episodes=[2]))
        self.db.execute("""UPDATE downloadhistory SET media_id='1',media_source='themoviedb',
                           type='电视剧',seasons='S02',note=?""", (json.dumps(note),))
        self.db.execute("""INSERT INTO transferhistory(id,src,dest,src_fileitem,dest_fileitem,status,
            media_id,seasons,episodes,media_source,type,download_hash,downloader,date,src_storage,dest_storage)
            VALUES(2,?,?,?, ?,1,'1','S02','E02','themoviedb','电视剧',?,'qb','2034-01-02','local','drive')""",
                        ("/media/alternate.S02E02.mkv", target, json.dumps({"size": 60}),
                         json.dumps(receipt), "b" * 40))
        if failed:
            self.db.execute("""INSERT INTO transferhistory(id,src,dest,src_fileitem,dest_fileitem,status,
                media_id,seasons,episodes,media_source,type,download_hash,downloader,date,src_storage)
                VALUES(5,?,'/bad','{}','{}',0,'1','S02','E02','themoviedb','电视剧',?,'qb','2034-01-03','local')""",
                            ("/downloads/" + FILES[0]["name"], TASK["hash"]))
        self.db.execute("INSERT INTO files VALUES(?,123,60,?)", (target, "a" * 17))
        link.write_text(URL + "/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=" + "a" * 17)
        link.with_suffix(".nfo").write_text(
            "<episodedetails><title>正片</title><season>2</season><episode>2</episode></episodedetails>")
        link.with_suffix(".jpg").write_bytes(b"photo")
        with patch.object(self.pkg.linkreview, "configured_address", return_value=URL):
            self.verify = self.r.Verifier(self.db, root / "db", root)
        self.verify.index = self.db
        self.verify.emby = Mock()
        self.verify.emby.find.return_value = dict(Type="Episode", Name="正片", Path=str(link),
                                                 ParentIndexNumber=2, IndexNumber=2)
        self.qb.files.return_value = [FILES[0]]
        return link

    def test_other_version_not_original_success(self):
        self.check()
        self.check(1800)
        self.setup_alternate(failed=True)
        before = self.db.total_changes
        report, notices = self.check(2700)
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual((report["alerts"], report["cleared"], report["reclassified"]), (0, 0, 1))
        self.assertEqual((report["other_versions"], notices), (1, []))
        self.assertIn("整理失败", report["version_details"][0])

    def test_missing_receipt_with_version_and_metadata(self):
        self.setup_alternate().with_suffix(".jpg").unlink()
        self.check()
        report, notices = self.check(1800)
        self.assertEqual((report["other_versions"], report["video_alerts"], report["metadata_alerts"]), (1, 0, 1))
        self.assertIn("缺少整理回执", report["version_details"][0])
        self.assertIn("资料缺剧照", notices[0])

    def test_alternate_identity_requires_exact_proof(self):
        self.setup_alternate()
        for sql in ("UPDATE downloadhistory SET media_id='3'",
                    "UPDATE downloadhistory SET seasons='S01'",
                    "UPDATE downloadhistory SET episode_group='custom'",
                    "UPDATE downloadhistory SET note=replace(note,'[2]','[3]')",
                    "UPDATE transferhistory SET episode_part='a'",
                    "UPDATE transferhistory SET src='/alt/Extra.S02E02.mkv'",
                    "UPDATE transferhistory SET src='/alt/S02E02-E04.mkv'",
                    "UPDATE transferhistory SET download_hash='" + TASK["hash"] + "'",
                    "UPDATE files SET size=61", "UPDATE files SET id=456"):
            with self.subTest(sql=sql):
                self.db.execute("SAVEPOINT alt")
                self.db.execute(sql)
                self.state = {}
                self.assertEqual(self.check()[0]["other_versions"], 0)
                self.db.execute("ROLLBACK TO alt")
                self.db.execute("RELEASE alt")

    def test_alternate_link_and_emby_must_agree(self):
        link = self.setup_alternate()
        item = self.verify.emby.find.return_value
        for changes in ({"ParentIndexNumber": 1}, {"IndexNumber": 5}, {"Path": "/another"}, {"Type": "Movie"}):
            self.verify.emby.find.return_value = dict(item, **changes)
            self.state = {}
            self.assertEqual(self.check()[0]["other_versions"], 0)
        self.verify.emby.find.return_value = item
        link.unlink()
        self.state = {}
        self.assertEqual(self.check()[0]["other_versions"], 0)

    def test_replaced_download_requires_newer_verified_receipt(self):
        self.setup_alternate(failed=True)
        self.db.execute("""UPDATE transferhistory SET status=1,date='2034-01-01',
                        src_fileitem='{"size":25}',dest='/最近接收/old.S02E02.mkv' WHERE id=5""")
        self.assertEqual(self.check()[0]["other_versions"], 1)
        self.state = {}
        self.db.execute("UPDATE transferhistory SET date='2034-01-03' WHERE id=5")
        self.assertEqual(self.check()[0]["other_versions"], 0)

    def test_metadata_backoff_does_not_suppress_manual_removal(self):
        self.manual.add(TASK["hash"])
        self.db.execute("DELETE FROM downloadtask")
        for f in FILES:
            self.transfer(f["name"], manual=True)
        self.verify.return_value = "资料缺标题"
        self.check()
        self.check(1800)
        self.manual.clear()
        self.assertEqual(self.check(2700)[0]["alerts"], 0)

    def test_container_change_can_reuse_one_link_only_if_old_index_gone(self):
        link = self.setup_alternate(failed=True)
        previous = "/最近接收/" + link.with_suffix(".mp4").name
        self.db.execute("""UPDATE transferhistory SET dest=?,status=1,date='2034-01-01',
                          src_fileitem='{"size":25}' WHERE id=5""", (previous,))
        self.assertEqual(self.check()[0]["other_versions"], 1)
        self.state = {}
        self.db.execute("INSERT INTO files VALUES(?,456,25,?)", (previous, "b" * 17))
        self.assertEqual(self.check()[0]["other_versions"], 0)

    def test_conflicting_paths_are_not_combined(self):
        link = self.setup_alternate(failed=True)
        (link.parent / "other.strm").write_bytes(link.read_bytes())
        self.db.execute("""UPDATE transferhistory SET dest='/最近接收/other.mkv',status=1,date='2034-01-01',
                           src_fileitem='{"size":25}' WHERE id=5""")
        self.assertEqual(self.check()[0]["other_versions"], 0)

    def test_platform_requires_unique_show_id_and_exact_parent(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        link = root / "season 1" / "test.s01e02.strm"
        show = root / "tvshow.nfo"
        client = object.__new__(self.r._Emby)
        series = dict(Type="Series", Id="1", ProviderIds={"Tmdb": "111"}, Path=str(root))
        item = dict(Type="Episode", Path=str(link), ParentIndexNumber=1, IndexNumber=2)
        client.cache = {None: [series], "1": [item]}
        row = dict(type="电视剧", media_id="opaque", media_source="tencentvideo")
        with self.assertRaises(ValueError):
            client.find(row, link)
        for xml in ('<movie><tmdbid>111</tmdbid></movie>',
                    '<tvshow><tmdbid>111</tmdbid><uniqueid type="tmdb">222</uniqueid></tvshow>',
                    '<tvshow><actor><tmdbid>111</tmdbid></actor></tvshow>'):
            show.write_text(xml)
            with self.assertRaises(ValueError):
                client.find(row, link)
        show.write_text('<tvshow><tmdbid>111</tmdbid><uniqueid type="tmdb">111</uniqueid></tvshow>')
        self.assertEqual(client.find(row, link), item)
        self.assertEqual(client.find(dict(row, media_source="mangguo"), link), item)
        series["Path"] = "/other"
        with self.assertRaises(ValueError):
            client.find(row, link)

    def test_platform_episode_mismatch_never_confirms_coverage(self):
        self.setup_alternate()
        row = dict(self.db.execute("SELECT * FROM transferhistory WHERE id=2").fetchone())
        row.update(media_source="mangguo", media_id="opaque")
        self.assertEqual(self.verify(row,60), "")
        self.verify.emby.find.return_value["IndexNumber"] = 3
        with self.assertRaises(ValueError):
            self.verify(row, 60)

    def test_single_file_numbers(self):
        for bad in ("x.S01E02-E03.mkv", "x.S01E02-03.mkv", "x.S01E02.E04.mkv",
                    "x.S01E02+E3.mkv", "x.S01E02.extras.ts", "x.S01E02.花絮.mkv",
                    "x.S01E02.Part1.mp4", "x.S01E02.S02E05.mkv", "x.E02.mp4"):
            self.assertIsNone(self.r._episode(bad), bad)
        for good in ("x.S01E02.1080p.mkv", "x.S01E02 - 2160p.mp4", "正片 S01E02 - 第 2 集.mkv"):
            self.assertEqual(self.r._episode(good), ("S01","E02"))
