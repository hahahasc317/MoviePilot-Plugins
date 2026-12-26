"""洗版证据、同名提示和巡检节流。仅使用合成订阅、临时库和下载器桩。"""

from contextlib import closing
import json
import sqlite3
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, call, patch

from test_bitrateselector import make_plugin, make_pack, make_subscribe, bs_library
import test_samepack
from bitrateselector import decision, duplicates


class DuplicateAudit(unittest.TestCase):
    def setUp(self):
        # 同源回归测试中的一份整包、两个已入库的分集及临时 115 索引。
        fx = self.fx = test_samepack.SamePackTest()
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.sub, self.ctx, self.t = fx.sub, fx.ctx, fx.t
        self.plugin = fx.plugin()
        self.audit = self.plugin._decisions = decision.Decisions()
        self.probe = self.plugin._duplicate_probe = Mock()
        self.t.info_hash = fx.digest
        self.t.description = "alternative title"
        self.items = [NS(name=f"directory/Fixture S01E{ep:02d}.mkv", priority=1,
                         size=2_000_000_000 + ep, progress=1.0) for ep in (5, 8)]
        self.task = NS(downloader="client", hash=fx.digest, state="completed", dlspeed=0)
        self.probe.fetch.return_value = self.task, self.items
        with closing(sqlite3.connect(fx.main)) as db:
            db.executescript("""
                ALTER TABLE downloadhistory ADD COLUMN owner_identity DEFAULT 'owner';
                ALTER TABLE downloadhistory ADD COLUMN episodes DEFAULT 'E05、E08';
                ALTER TABLE downloadhistory ADD COLUMN date DEFAULT '2025-01-02';
                ALTER TABLE transferhistory ADD COLUMN src;
                UPDATE transferhistory SET src='/source/Fixture S01'||episodes||'.mkv';
                CREATE TABLE subscribe (id,media_source,media_id,season,owner_identity,state,
                    best_version,best_version_full,episode_group,date);
                INSERT INTO subscribe VALUES (124,'themoviedb','299276',1,'owner','R',1,0,NULL,'2025-01-01');
                CREATE TABLE downloadtask(history_id, downloader, download_hash, owner_identity);
                INSERT INTO downloadtask SELECT id,downloader,download_hash,owner_identity FROM downloadhistory;
                CREATE TABLE systemconfig(key, value);
                INSERT INTO systemconfig VALUES ('Downloaders',
                    '[{"name":"client","enabled":true,"type":"qbittorrent"}]');
            """)
            note = dict(source="Subscribe|{}", subscription_download={"subscription_id": self.sub.id})
            db.execute("UPDATE downloadhistory SET note=?", (json.dumps(note),))
            db.commit()

    def found(self):
        return duplicates.check(self.probe, self.sub, self.ctx, {5, 8}, self.fx.root)[0]

    def wash(self):
        return self.plugin._wash_interested_episodes(self.sub, self.ctx, 0.15)

    def test_shadow_then_enable_without_changing_baselines(self):
        before = json.dumps(self.plugin._baselines)
        self.assertEqual(self.wash(), [5, 8])
        self.assertIn("已入库 2 集", str(self.audit.page()))
        self.assertIn("保留原判定", str(self.audit.page()))
        self.plugin._skip_verified_duplicates = True
        self.assertEqual(self.wash(), [])
        self.assertEqual(json.dumps(self.plugin._baselines), before)
        self.assertFalse(self.plugin._wash_mark_for(self.ctx))

    def test_another_site_with_exact_hash_and_changed_title(self):
        self.t.site_name = "other"
        self.t.title = "a different spelling"
        self.assertEqual(self.found(), {5, 8})
        self.t.info_hash = "b"*40
        self.assertFalse(self.found())
        self.t.info_hash = ""
        self.assertFalse(self.found())

    def event_data(self):
        origin = 'Subscribe|' + json.dumps({"id": self.sub.id})
        note = dict(source=origin, subscription_download={"subscription_id":self.sub.id})
        with closing(sqlite3.connect(self.fx.main)) as db:
            db.execute("UPDATE downloadhistory SET note=?", (json.dumps(note),))
            db.commit()
        self.t.info_hash = None
        return NS(origin=origin, context=self.ctx, user_specified=False, cancel=False,
                  downloader="client", hashes=[self.fx.digest.upper()], episodes={5,8})

    def test_just_before_submit_only_reports_proven_episodes(self):
        data = self.event_data()
        self.plugin._enabled = self.plugin._wash_enabled = True
        self.plugin._skip_verified_duplicates = True
        self.plugin.on_resource_submit(NS(event_data=data))
        self.assertFalse(data.cancel)
        self.assertIn("全部目标集已有证据", self.audit.digest())
        data.episodes.add(11)
        self.plugin.on_resource_submit(NS(event_data=data))
        self.assertIn("部分重合 2/3 集", self.audit.digest())
        self.assertEqual(data.episodes, {5,8,11})
        self.assertNotIn(self.fx.digest, self.audit.digest().lower())
        self.assertNotIn("example.org", self.audit.digest())
        self.assertIsNone(self.t.info_hash)

    def guarded_submit(self, data):
        self.plugin._enabled = self.plugin._wash_enabled = True
        self.plugin._skip_imported_submissions = True
        self.plugin.on_resource_submit(NS(event_data=data))

    def test_only_the_current_submit_is_skipped_for_a_complete_match(self):
        data = self.event_data()
        before = json.dumps(self.plugin._baselines)
        self.guarded_submit(data)
        self.assertTrue(data.cancel)
        self.assertEqual(data.source, "码率优选")
        self.assertIn("2 集全部已入库", data.reason)
        self.assertEqual(data.episodes, {5, 8})
        self.assertIn("已跳过重复提交", self.audit.digest())
        self.assertNotIn(self.fx.digest, self.audit.digest().lower())
        self.assertEqual(json.dumps(self.plugin._baselines), before)
        self.assertEqual(self.probe.method_calls, [call.fetch("client", self.fx.digest)])
        self.assertTrue(all(p.is_file() for p in self.fx.links.values()))

    def test_guard_does_not_depend_on_logging_or_candidate_filter(self):
        self.plugin._skip_verified_duplicates = False
        self.plugin._decisions = None
        data = self.event_data()
        data.episodes = {5}
        self.guarded_submit(data)
        self.assertTrue(data.cancel)
        self.assertEqual(data.episodes, {5})

    def test_submitted_whole_selection_including_any_new_episode_is_preserved(self):
        data = self.event_data()
        data.episodes.add(11)
        self.guarded_submit(data)
        self.assertFalse(data.cancel)
        self.assertEqual(data.episodes, {5, 8, 11})
        self.assertIn("部分重合 2/3 集", self.audit.digest())
        data.episodes.remove(11)
        self.items[0].priority = 0
        self.guarded_submit(data)
        self.assertFalse(data.cancel)
        self.assertEqual(data.episodes, {5, 8})

    def test_submit_skips_neither_downloading_nor_paused_tasks(self):
        for state, speed, complete in (("downloading", "3.8M", .6), ("downloading", "0.0B", .6),
                                       ("downloading", 123, 1), ("paused", 0, 1),
                                       ("unknown", 0, 1), ("completed", 0, .9)):
            data = self.event_data()
            self.task.state, self.task.dlspeed = state, speed
            self.items[0].progress = complete
            with self.subTest(state=state, speed=speed, complete=complete):
                self.guarded_submit(data)
                self.assertFalse(data.cancel)

    def test_no_cancel_for_replacement_failed_receipt_or_missing_file(self):
        data = self.event_data()
        self.fx.update("UPDATE transferhistory SET download_hash=? WHERE id=5", "b" * 40)
        self.guarded_submit(data)
        self.assertFalse(data.cancel)
        self.fx.update("UPDATE transferhistory SET download_hash=? WHERE id=5", self.fx.digest)
        self.fx.update("INSERT INTO transferhistory SELECT 12,media_source,media_id,type,0,seasons,episodes,"
                       "download_hash,downloader,episode_group,dest,dest_storage,src_fileitem,dest_fileitem,src "
                       "FROM transferhistory WHERE id=8")
        self.guarded_submit(data)
        self.assertFalse(data.cancel)
        self.fx.update("DELETE FROM transferhistory WHERE id=12")
        self.fx.links[8].unlink()
        self.guarded_submit(data)
        self.assertFalse(data.cancel)

    def test_manual_or_mixed_identity_is_never_skipped_even_with_switch_enabled(self):
        data = self.event_data()
        for key, value in (("origin", "Manual"), ("user_specified", True), ("user_specified", None),
                           ("hashes", ["b"*40]), ("hashes", [self.fx.digest, "c"*64]),
                           ("downloader", "other"), ("episodes", set()), ("episodes", {True})):
            candidate = NS(**{**vars(data), key:value})
            self.guarded_submit(candidate)
            self.assertFalse(candidate.cancel, key)
        self.fx.update("UPDATE subscribe SET owner_identity='different'")
        self.guarded_submit(data)
        self.assertFalse(data.cancel)

    def test_submit_does_not_cancel_when_selection_changes_during_probe_or_downloader_fails(self):
        data = self.event_data()
        def concurrent_selection(*args):
            data.episodes.add(11)
            return self.task, self.items
        self.probe.fetch.side_effect = concurrent_selection
        self.guarded_submit(data)
        self.assertFalse(data.cancel)
        data.episodes.remove(11)
        self.probe.fetch.side_effect = TimeoutError("unavailable")
        self.guarded_submit(data)
        self.assertFalse(data.cancel)
        self.assertNotIn("unavailable", self.audit.digest())

    def test_guard_is_opt_in_and_inactive_when_wash_is_off(self):
        data = self.event_data()
        self.plugin._enabled = self.plugin._wash_enabled = True
        self.assertFalse(self.plugin._skip_imported_submissions)
        self.plugin.on_resource_submit(NS(event_data=data))
        self.assertFalse(data.cancel)
        self.plugin._skip_imported_submissions = True
        self.plugin._wash_enabled = False
        self.plugin.on_resource_submit(NS(event_data=data))
        self.assertFalse(data.cancel)

    def test_submit_excludes_manual_mixed_and_bad_identities(self):
        data = self.event_data()
        for key, value in (("origin","Manual"), ("user_specified",True), ("cancel", True),
                           ("hashes", []), ("hashes",[self.fx.digest,"c"*64]), ("hashes",["bad"]),
                           ("episodes",set()), ("episodes",{True}), ("episodes",{0})):
            event = NS(**{**vars(data), key:value})
            self.assertIsNone(duplicates.submitted(self.probe,event,self.fx.root), key)
        self.t.info_hash = "c"*40
        self.assertIsNone(duplicates.submitted(self.probe,data,self.fx.root))
        self.probe.fetch.assert_not_called()

    def test_submit_rechecks_owner_and_episode_selection(self):
        data = self.event_data()
        data.episodes = {23}
        sub, text = duplicates.submitted(self.probe,data,self.fx.root)
        self.assertIn("不能确认重复", text)
        self.probe.fetch.assert_not_called()
        data.episodes = {5}
        data.origin = 'Subscribe|{"id":98765}'
        self.assertIn("不能确认重复",duplicates.submitted(self.probe,data,self.fx.root)[1])
        self.probe.fetch.assert_not_called()

    def test_submit_unavailable_never_cancels(self):
        data = self.event_data()
        self.plugin._enabled = self.plugin._wash_enabled = True
        self.probe.fetch.side_effect = RuntimeError("credential")
        self.plugin.on_resource_submit(NS(event_data=data))
        self.assertIn("不能确认重复", self.audit.digest())
        self.assertNotIn("credential", self.audit.digest())
        data.origin = "Subscribe|bad"
        self.plugin.on_resource_submit(NS(event_data=data))
        self.assertFalse(data.cancel)

    def test_incomplete_same_title_evidence_only(self):
        self.t.info_hash = ""
        self.plugin._skip_verified_duplicates = True
        self.assertEqual(self.wash(), [5, 8])
        self.assertIn("仅同站同标题", str(self.audit.page()))
        self.t.enclosure = "magnet:?xt=urn:btih:" + self.fx.digest.upper()
        self.assertEqual(self.found(), {5, 8})
        self.t.info_hash = "c"*40
        self.assertFalse(self.found())
        self.t.enclosure += "&xt=urn:btih:" + self.t.info_hash
        self.assertFalse(self.found())

    def test_original_rss_rule_retained_but_active_rows_also_need_whole_size(self):
        self.t.info_hash = None
        self.t.description = self.t.title + " " + self.t.page_url
        self.assertEqual(self.wash(), [])
        self.probe.fetch.assert_not_called()
        self.task.state, self.task.dlspeed = "downloading", 1000
        self.items[0].progress = .5
        self.fx.update("DELETE FROM transferhistory WHERE id=5")
        self.plugin._skip_verified_duplicates = True
        self.assertEqual(self.wash(), [5])
        self.items.append(NS(name="unrelated.mkv", size=self.t.size - sum(v.size for v in self.items)))
        self.assertEqual(self.wash(), [])
        self.t.page_url = self.t.page_url.replace("234", "991")
        self.assertEqual(self.wash(), [5, 8])

    def test_disabled_probe_and_ambiguous_tasks(self):
        self.plugin._duplicate_probe = None
        self.assertEqual(self.wash(), [5, 8])
        self.fx.update("INSERT INTO downloadtask SELECT * FROM downloadtask")
        self.assertFalse(self.found())
        self.probe.fetch.assert_not_called()

    def test_downloader_requires_unambiguous_active_qb(self):
        self.sub.downloader = "other"
        self.assertFalse(self.found())
        self.sub.downloader = None
        self.fx.update("""UPDATE systemconfig SET value=?
                    """, json.dumps([dict(name=n, type="qbittorrent", enabled=True) for n in ("client", "alt")]))
        self.assertFalse(self.found())
        self.sub.downloader = "client"
        self.assertEqual(self.found(), {5, 8})
        self.fx.update("UPDATE systemconfig SET value=replace(value,'qbittorrent','transmission')")
        self.assertFalse(self.found())

    def test_active_transfers_require_selected_and_nonzero_speed(self):
        self.task.state = "downloading"
        self.task.dlspeed = 5000
        self.items[0].progress = .25
        self.items[1].priority = 0
        self.fx.update("DELETE FROM transferhistory")
        self.assertEqual(self.found(), {5})
        self.task.dlspeed = 0
        self.assertFalse(self.found())
        self.task.dlspeed = 100
        self.items[0].progress = 0
        self.assertFalse(self.found())
        self.task.state = "paused"
        self.items[0].progress = .25
        self.assertFalse(self.found())

    def test_compact_speed_with_both_completed_and_downloading_items(self):
        self.task.state = "downloading"
        self.items[0].progress = .3
        for speed in ["1.0B", "1023.0B", "1.0K", "51.25M", "1.32G", "1.0T", 1, .2]:
            with self.subTest(speed=speed):
                self.task.dlspeed = speed
                self.assertEqual(self.found(), {5, 8})
        self.items[0].progress = 0
        self.assertEqual(self.found(), {8})

    def test_zero_speed_does_not_hide_completed_files_or_cancel_a_submission(self):
        self.task.state, self.task.dlspeed = "downloading", "0.0B"
        self.items[0].progress = .5
        self.assertEqual(self.found(), {8})
        data = self.event_data()
        message = duplicates.submitted(self.probe, data, self.fx.root)[1]
        self.assertIn("部分重合 1/2 集", message)
        self.assertIn("任务当前零速且未完成 1 集", message)
        self.assertFalse(data.cancel)
        self.assertEqual(data.episodes, {5, 8})
        self.t.info_hash = self.fx.digest
        self.items[1].progress = .3
        self.plugin._skip_verified_duplicates = True
        self.assertEqual(self.wash(), [5, 8])
        self.assertIn("任务当前零速且未完成 2 集", str(self.audit.page()))

    def test_unknown_speeds_never_promote_unfinished_files(self):
        self.task.state = "downloading"
        self.items[0].progress = .5
        for speed in ["", " ", "2", "1.2 MB/s", "2.0B\n", "1.0B unexpected", "1e3K", "-3B",
                      "1"*1000+"K", "NaN", float("inf"), float("nan"), True, -2, None]:
            with self.subTest(speed=speed):
                self.task.dlspeed = speed
                self.assertIsNone(duplicates._moving(speed))
                self.assertEqual(self.found(), {8})
        del self.task.dlspeed
        self.assertEqual(self.found(), {8})

    def test_compact_speed_never_overrides_pause_or_unselected_priority(self):
        self.task.state, self.task.dlspeed = "paused", "3.0M"
        self.items[0].progress = self.items[1].progress = .25
        self.assertFalse(self.found())
        self.task.state = "downloading"
        self.items[0].priority = 0
        self.assertEqual(self.found(), {8})

    def test_mixed_pack_preserves_new_missing_episode_and_unselected_file(self):
        self.plugin._skip_verified_duplicates = True
        self.sub.episode_priority.pop("3")
        self.plugin._library_present_episodes = lambda _: {5, 8}
        self.items[0].priority = 0
        self.assertEqual(self.wash(), [3, 5])
        self.assertEqual(self.plugin._wash_mark_for(self.ctx), {5})
        self.fx.update("UPDATE downloadhistory SET episodes='E03-E05'")
        self.assertEqual(self.wash(), [3, 5, 8])

    def test_new_version_or_different_file_or_missing_link(self):
        self.fx.update("UPDATE transferhistory SET download_hash=? WHERE id=5", "b"*40)
        self.assertEqual(self.found(), {8})
        self.items[1].size += 1
        self.assertFalse(self.found())
        self.items[1].size -= 1
        self.fx.links[8].unlink()
        self.assertFalse(self.found())

    def test_complete_but_not_imported_still_eligible(self):
        self.fx.update("DELETE FROM transferhistory")
        self.plugin._skip_verified_duplicates = True
        self.assertEqual(self.wash(), [5, 8])
        self.assertIn("当前入库版本未核实 2 集", str(self.audit.page()))

    def test_wrong_owner_manual_unknown_or_grouped_fail_open(self):
        for obj, key, value in [(self.sub, "id", 999), (self.sub, "season", 2),
                                (self.sub, "episode_group", "x"), (self.sub, "best_version_full", True),
                                (self.ctx.media_info, "tmdb_id", 111)]:
            with self.subTest(key=key), patch.object(obj, key, value, create=True):
                self.assertFalse(self.found())
        self.fx.update("UPDATE downloadhistory SET episodes='E05、unknown'")
        self.assertFalse(self.found())
        self.fx.update("UPDATE downloadhistory SET episodes='E05', note=replace(note,'Subscribe','Manual')")
        self.assertFalse(self.found())
        self.fx.update("UPDATE downloadhistory SET owner_identity='other',note=replace(note,'Manual','Subscribe')")
        self.assertFalse(self.found())
        self.probe.fetch.assert_not_called()

    def test_no_database_or_download_client_does_not_impact_original_rules(self):
        self.plugin._skip_verified_duplicates = True
        self.probe.fetch.side_effect = RuntimeError("client not ready")
        self.assertEqual(self.wash(), [5, 8])
        self.fx.main.unlink()
        self.assertEqual(self.wash(), [5, 8])
        self.assertFalse(self.fx.main.exists())

    def test_reselect_or_ambiguous_file(self):
        self.items.append(NS(name="second/Fixture S01E05.mp4"))
        self.assertEqual(self.found(), {8})
        self.items[1].name = "S01E08-E09.mkv"
        self.assertFalse(self.found())

    def test_extra_and_bad_priority_do_not_establish_selection(self):
        self.task.state, self.task.dlspeed = "downloading", 1000
        self.items[0].name = "Fixture_S01E05_Extra.mkv"
        self.items[0].progress = 0.25
        self.items[1].priority = 100
        self.assertFalse(self.found())
        self.items[0].name = "S01E05_E06.mkv"
        self.assertFalse(self.found())

    def test_probe_budget_bindings_and_lock(self):
        probe = duplicates.ProbeBudget()
        chain = Mock()
        chain.list_torrents.return_value = [self.task]
        chain.torrent_files.return_value = self.items
        with patch.dict(sys.modules, {"app.chain.download": NS(DownloadChain=lambda: chain)}):
            with probe._lock:
                self.assertIsNone(probe.fetch("client", self.fx.digest))
            self.assertIsNone(probe.fetch("other", self.fx.digest))
            self.assertIsNone(probe.fetch("client", "c"*40))
            chain.torrent_files.assert_not_called()
            for _ in range(10):
                self.assertEqual(probe.fetch("client", self.fx.digest), (self.task, self.items))
            self.assertIsNone(probe.fetch("client", self.fx.digest))
            self.assertEqual(chain.list_torrents.call_count, 12)
            self.assertFalse(chain.list_torrents.call_args.kwargs["include_all_tags"])


class DecisionsTest(unittest.TestCase):
    def test_routine_log_suppression_cannot_hide_identity_or_submit_checks(self):
        audit = decision.Decisions()
        sub = make_subscribe()
        with patch.object(decision.logger, "info") as log, patch.object(decision.time,"monotonic",return_value=0) as clock:
            for n in range(15):
                audit.record(sub, f"候选 {n}", routine=True)
            self.assertEqual(log.call_count,1)
            self.assertIn("候选 14",audit.page()[0])
            audit.record(sub,"疑似同名冲突")
            audit.record(sub,"提交复核 部分重合")
            self.assertEqual(log.call_count,3)
            clock.return_value = 901
            audit.record(sub,"候选 14", routine=True)
            self.assertEqual(log.call_count,4)
            self.assertIn("疑似同名",audit.digest())
            self.assertIn("提交复核 部分重合",audit.digest())
            self.assertIn("合并普通日志 14",audit.digest())

    def test_configuration_defaults_and_reloading(self):
        plugin = make_plugin()
        form, defaults = plugin.get_form()
        for k in ("decision_audit", "skip_verified_duplicates", "inspect_spacing"):
            self.assertFalse(defaults[k])
            self.assertIn(k, str(form))
        plugin.init_plugin(dict(enabled=True, decision_audit=True, inspect_spacing=120))
        self.assertEqual(plugin._inspect_spacing, 30)
        self.assertFalse(plugin._skip_verified_duplicates)
        self.assertIsNotNone(plugin._duplicate_probe)
        self.assertIn("暂无判定记录", str(plugin.get_page()))
        plugin.init_plugin(dict(enabled=True, inspect_spacing="broken", decision_audit="false"))
        self.assertEqual(plugin._inspect_spacing, 0)
        self.assertIsNone(plugin._duplicate_probe)
        self.assertIsNone(plugin._decisions)

    def test_identity_log_is_read_only_and_omits_source_fields(self):
        p = make_plugin(_decisions=decision.Decisions())
        ctx = make_pack(90, title="Sample 2019 全39集")
        ctx.media_info.genre_ids = [16]
        ctx.torrent_info.description = "主演：甲、乙\nhttps://example.invalid/private/path"
        sub = make_subscribe()
        self.assertIn("首播年不符", decision.identity_alerts(sub, ctx))
        self.assertIn("标注全集数超出订阅", decision.identity_alerts(sub, ctx))
        original = Mock(return_value=True)
        self.assertTrue(p._wash_admit(sub, ctx, 50, original))
        self.assertIn("疑似同名冲突", str(p._decisions.page()))
        self.assertNotIn("example", str(p._decisions.page()))
        self.assertNotIn("Sample", str(p._decisions.page()))
        self.assertIsNone(ctx.allowed_episodes)
        original.assert_called_once()

    def test_ambiguous_signals_are_not_alerts(self):
        ctx, sub = make_pack(90, title="Sample 2019 S01"), make_subscribe()
        self.assertEqual(decision.identity_alerts(sub, ctx), [])
        ctx.media_info.tmdb_id = 999
        self.assertIn("TMDB 编号冲突", decision.identity_alerts(sub, ctx))
        ctx.media_info.tmdb_id = 299276
        ctx.media_info.genres = [{"name": "动画"}]
        ctx.torrent_info.title = "Sample 真人剧"
        self.assertIn("动画与真人版冲突", decision.identity_alerts(sub, ctx))
        sub.season = 2
        ctx.torrent_info.title = "Sample 2019 全39集"
        self.assertFalse(decision.identity_alerts(sub, ctx))

    def test_bounded_explanations_and_thresholds(self):
        msg = decision.describe({1, 2}, {1}, set(), set(), set(), set(), {"1": 10, "2": 10},
                                {"2": "median"}, 12, "measured", .15)
        self.assertIn("+20.0%", msg)
        self.assertIn("超过 15%", msg)
        self.assertIn("超过 30%", msg)
        log = decision.Decisions()
        for _ in range(3):
            log.record(make_subscribe(), msg)
        self.assertEqual(len(log.page()), 1)
        for i in range(300):
            log.record(make_subscribe(id=i), "sample")
        self.assertEqual(len(log._recent), 256)
        self.assertEqual(len(log.page()), 10)

    def test_cast_and_english_title_mismatch_require_corroboration(self):
        ctx, sub = make_pack(90, title="Fixture"), make_subscribe()
        ctx.media_info.original_title = "Blue Water"
        ctx.media_info.actors = [{"name": "One"}, {"name": "Two"}]
        ctx.torrent_info.description = "英文名：Green Forest"
        self.assertFalse(decision.identity_alerts(sub, ctx))
        ctx.torrent_info.description += "\n主演：Three、Four"
        self.assertEqual(set(decision.identity_alerts(sub, ctx)), {"主演不符", "英文片名不符"})

    def test_bad_diagnostics_do_not_break_wash(self):
        p = make_plugin(_decisions=decision.Decisions())
        with patch.object(decision, "identity_alerts", side_effect=RuntimeError):
            self.assertTrue(p._wash_admit(make_subscribe(), make_pack(90), 50, lambda *args: True))

    def test_merge_and_pace_only_inspection_searches(self):
        event = Mock()
        event.is_set.return_value = event.wait.return_value = False
        p = make_plugin(_inspect_enabled=True, _inspect_spacing=10, _inspect_stop=event)
        p._safe_seed_baselines = Mock()
        p._write_episode_priority = Mock()
        p._wash_baseline_entry = lambda _: {"episodes": {"1": 4, "2": 4}}
        subs = [make_subscribe(id=i, name=f"Sample{i}") for i in (11, 22)]
        groups = {k: dict(label=f"Sample{sid}", season=1, eps={ep: [4.2]})
                  for k, (sid, ep) in enumerate([(11, 1), (11, 2), (22, 2)])}
        p._scan_low_bitrate_items = lambda _: groups
        search = Mock()
        with patch.object(bs_library, "SubscribeOper", lambda: NS(list=lambda: subs)), \
                patch.object(bs_library, "SubscribeChain", lambda: NS(search=search)):
            p._low_bitrate_inspect()
        self.assertEqual(search.call_args_list, [call(sid=11, manual=True), call(sid=22, manual=True)])
        self.assertEqual(p._write_episode_priority.call_args_list,
                         [call("11", {"1": 99, "2": 99}), call("22", {"2": 99})])
        event.wait.assert_called_once()
        self.assertTrue(0 < event.wait.call_args.args[0] <= 10)
        self.assertEqual(groups[0]["eps"], {1: [4.2]})

    def test_stop_while_waiting_does_not_demote_following_subscription(self):
        event = Mock()
        event.is_set.return_value = False
        event.wait.return_value = True
        p = make_plugin(_inspect_enabled=True, _inspect_spacing=10, _inspect_stop=event)
        p._safe_seed_baselines = Mock()
        p._write_episode_priority = Mock()
        p._wash_baseline_entry = lambda _: {"episodes": {"1": 4}}
        subs = [make_subscribe(id=i, name=f"Fixture{i}") for i in (21, 32)]
        p._scan_low_bitrate_items = lambda _: {
            s.id: dict(label=s.name, season=1, eps={1: [4.2]}) for s in subs
        }
        search = Mock()
        with patch.object(bs_library, "SubscribeOper", lambda: NS(list=lambda: subs)), \
                patch.object(bs_library, "SubscribeChain", lambda: NS(search=search)):
            p._low_bitrate_inspect()
        event.wait.assert_called_once()
        p._write_episode_priority.assert_called_once_with("21", {"1": 99})
        search.assert_called_once_with(sid=21, manual=True)
