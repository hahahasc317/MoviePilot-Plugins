"""综艺正片净化单测（宿主模块以桩替代）：python3 -m unittest discover tests"""
import enum
import importlib.util
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1] / "plugins.v3" / "varietypurifier"


def _stub(name, **attrs):
    module = sys.modules.get(name) or types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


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


_types = sys.modules.get("app.schemas.types")
MediaType = getattr(_types, "MediaType", None) or enum.Enum("MediaType", {"TV": "电视剧", "MOVIE": "电影"})
for pkg in ("app", "app.sdk", "app.schemas"):
    _stub(pkg)
_stub("app.plugins", _PluginBase=_PluginBase)
_stub("app.sdk.events", Event=object, eventmanager=NS(register=lambda *a, **k: (lambda f: f)))
_stub("app.sdk.logging", logger=NS(**{n: (lambda *a, **k: None) for n in ("info", "warning", "error", "debug")}))
_stub("app.schemas.types",
      ChainEventType=NS(ResourceSelection=1, ResourceDownload=2, TransferIntercept=3),
      EventType=NS(DownloadAdded=4), MediaType=MediaType)

_pkg_spec = importlib.util.spec_from_file_location(
    "varietypurifier", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
vp = importlib.util.module_from_spec(_pkg_spec)
sys.modules["varietypurifier"] = vp
_pkg_spec.loader.exec_module(vp)
purifier = sys.modules["varietypurifier.purifier"]
KW = purifier.DEFAULT_KEYWORDS
seasons = vp.seasons


class KeywordTest(unittest.TestCase):
    def test_english_word_boundaries(self):
        self.assertIsNone(purifier.match_keyword("Impure.Water.S01E01.mkv", KW))
        self.assertIsNone(purifier.match_keyword("Purely.Variety.E03.mkv", KW))
        self.assertIsNone(purifier.match_keyword("Stopwatch.Show.S01E05.mkv", KW))
        self.assertEqual(purifier.match_keyword("Show.S01E05.Pure.Version.mkv", KW), "Pure")
        self.assertEqual(purifier.match_keyword("Show.E05.Extra Version.mkv", KW), "Extra.Version")
        self.assertEqual(purifier.match_keyword("Show.E05.Behind_The_Scenes.mkv", KW), "Behind.The.Scenes")
        self.assertEqual(purifier.match_keyword("Show.Watch.Party.E01.mkv", KW), "Watch")

    def test_chinese_substring(self):
        self.assertEqual(purifier.match_keyword("现在就出发.S04E05.加更版.mkv", KW), "加更")
        self.assertIsNone(purifier.match_keyword("现在就出发.S04E05.2160p.mkv", KW))


def _ctx(title, category="综艺"):
    return NS(torrent_info=NS(title=title, description=""),
              media_info=NS(type=MediaType.TV, category=category, library_category=category))


def make_plugin():
    plugin = vp.VarietyPurifier()
    plugin._enabled = True
    plugin._block_download = True
    plugin._exempt_manual = True
    plugin._scope_variety_only = True
    plugin._notify = False
    plugin._keywords = KW
    return plugin


class SelectionTest(unittest.TestCase):
    def test_drops_non_feature_and_keeps_clean(self):
        clean, extra = _ctx("Go.Now.S04E05.2160p"), _ctx("Go.Now.S04E05.加更.2160p")
        data = NS(contexts=[clean, extra], origin="Subscribe|1", updated=False, updated_contexts=None, source="")
        make_plugin().on_resource_selection(NS(event_data=data))
        self.assertTrue(data.updated)
        self.assertEqual(data.updated_contexts, [clean])

    def test_builds_on_previous_handler_result(self):
        a, b, c = _ctx("A.E01"), _ctx("B.E01.花絮"), _ctx("C.E01")
        data = NS(contexts=[a, b, c], origin="Subscribe|1", updated=True, updated_contexts=[a, b], source="x")
        make_plugin().on_resource_selection(NS(event_data=data))
        self.assertEqual(data.updated_contexts, [a])

    def test_manual_and_non_variety_untouched(self):
        extra = _ctx("Go.Now.S04E05.加更")
        data = NS(contexts=[extra], origin="Manual", updated=False, updated_contexts=None, source="")
        make_plugin().on_resource_selection(NS(event_data=data))
        self.assertFalse(data.updated)
        drama = _ctx("Drama.E05.花絮", category="国产剧")
        data = NS(contexts=[drama], origin="Subscribe|1", updated=False, updated_contexts=None, source="")
        make_plugin().on_resource_selection(NS(event_data=data))
        self.assertFalse(data.updated)


class _FakeHistoryOper:
    """下载历史桩：文件路径 → hash，hash → note。"""

    files = {}
    notes = {}

    def get_hash_by_fullpath(self, fullpath):
        return self.files.get(fullpath, "")

    def get_by_hash(self, download_hash):
        note = self.notes.get(download_hash)
        return NS(note=note) if note is not None else None


class SourceByHashTest(unittest.TestCase):
    def setUp(self):
        for pkg in ("app.db", "app.db.oper"):
            _stub(pkg)
        _stub("app.db.oper.downloadhistory", DownloadHistoryOper=_FakeHistoryOper)
        _FakeHistoryOper.files = {
            "/downloads/Go.Now.S04.2160p-ADWeb/Go.Now.S04E05.mkv": "ABC123",
            "/downloads/Some.Pack/Show.E01.mkv": "DEF456",
        }
        _FakeHistoryOper.notes = {"DEF456": {"source": "Manual"}}
        self.plugin = make_plugin()
        self.plugin._torrent_sources = {}
        self.plugin._history_cache = {}
        self.plugin.save_data = lambda *a: None

    def test_download_event_hash_used_even_when_title_differs_from_dir(self):
        event = NS(event_data=NS(source="Manual", hash="abc123",
                                 context=NS(torrent_info=NS(title="[综艺]现在就出发 第四季 第5期 2160p"))))
        self.plugin.on_download_added(event)
        self.assertTrue(self.plugin._is_manual_torrent("/downloads/Go.Now.S04.2160p-ADWeb/Go.Now.S04E05.mkv"))

    def test_history_note_when_no_event_record(self):
        self.assertTrue(self.plugin._is_manual_torrent("/downloads/Some.Pack/Show.E01.mkv"))

    def test_unknown_defaults_to_subscription(self):
        self.plugin._lookup_source_from_history = lambda path: None
        self.assertFalse(self.plugin._is_manual_torrent("/downloads/Unknown/x.mkv"))

    def test_download_replaces_cached_source_in_both_directions(self):
        path = "/downloads/Some.Pack/Show.E01.mkv"
        self.assertTrue(self.plugin._is_manual_torrent(path))
        for source, manual in (("Subscribe|12", False), ("Manual", True)):
            self.plugin.on_download_added(NS(event_data={"source": source, "hash": "def456"}))
            self.assertEqual(self.plugin._is_manual_torrent(path), manual)

    def test_new_download_invalidates_a_cached_miss(self):
        path = "/downloads/New.Pack/Show.加更.mkv"
        self.plugin._lookup_source_from_history = lambda path: None
        self.assertFalse(self.plugin._is_manual_torrent(path))
        _FakeHistoryOper.files[path] = "NEW"
        self.plugin.on_download_added(NS(event_data=NS(source="Manual", hash="new")))
        self.assertTrue(self.plugin._is_manual_torrent(path))

    def test_download_arriving_during_lookup_wins_over_stale_result(self):
        path = "/downloads/Some.Pack/Show.E01.mkv"

        def late_history(download_hash):
            self.plugin.on_download_added(NS(event_data={"source": "Manual", "hash": download_hash}))
            return NS(note={"source": "Subscribe|2"})

        with patch.object(_FakeHistoryOper, "get_by_hash", side_effect=late_history):
            self.assertTrue(self.plugin._is_manual_torrent(path))
        self.assertTrue(self.plugin._is_manual_torrent(path))

    def test_cache_bounded_and_ttl_preserves_directory_fallback(self):
        self.plugin._lookup_source_from_history = Mock(return_value=True)
        with patch.object(vp, "HISTORY_CACHE_CAP", 4), patch.object(vp.time, "monotonic", return_value=10) as now:
            self.assertTrue(self.plugin._is_manual_torrent("/downloads/Pack/E1.mkv"))
            self.assertTrue(self.plugin._is_manual_torrent("/downloads/Pack/E2.mkv"))
            self.assertEqual(self.plugin._lookup_source_from_history.call_count, 1)
            now.return_value += vp.HISTORY_LOOKUP_TTL
            self.plugin._lookup_source_from_history.return_value = False
            self.assertFalse(self.plugin._is_manual_torrent("/downloads/Pack/E2.mkv"))
            self.assertEqual(self.plugin._lookup_source_from_history.call_count, 2)
            for i in range(10):
                self.plugin._is_manual_torrent(f"/downloads/Pack{i}/E1.mkv")
            self.assertLessEqual(len(self.plugin._history_cache), 4)


class TransferTest(unittest.TestCase):
    def setUp(self):
        self.plugin = make_plugin()
        self.plugin._is_manual_torrent = Mock(return_value=False)

    def _transfer(self, name, category="综艺", media_type=MediaType.TV, episode=1):
        data = NS(
            cancel=False,
            fileitem=NS(name=name, path=f"/downloads/Pack/{name}"),
            mediainfo=NS(type=media_type, library_category=category),
            meta=NS(begin_episode=episode),
        )
        self.plugin.on_transfer_intercept(NS(event_data=data))
        return data

    def test_only_candidates_for_manual_exemption_need_history(self):
        self.assertFalse(self._transfer("Show.E01.mkv").cancel)
        self.assertFalse(self._transfer("Show.花絮.mkv", category="国产剧").cancel)
        self.assertFalse(self._transfer("Movie.花絮.mkv", media_type=MediaType.MOVIE).cancel)
        self.plugin._exempt_manual = False
        self.assertTrue(self._transfer("Show.花絮.mkv").cancel)
        self.plugin._is_manual_torrent.assert_not_called()

    def test_manual_exemption_still_covers_all_three_block_reasons(self):
        for name, episode in (("Show.花絮.mkv", 1), ("Show.Part2.mkv", 1), ("Show.E00.mkv", 0)):
            with self.subTest(name=name):
                self.plugin._is_manual_torrent.return_value = False
                self.assertTrue(self._transfer(name, episode=episode).cancel)
                self.plugin._is_manual_torrent.return_value = True
                self.assertFalse(self._transfer(name, episode=episode).cancel)


def _season_ctx(title="Show.S02E03.Extra", description="", mid="123456", season=2, ep=3):
    ctx = _ctx(title)
    ctx.torrent_info.description = description
    ctx.media_info.media_source = "themoviedb"
    ctx.media_info.media_id = mid
    ctx.meta_info = NS(begin_season=season, begin_episode=ep)
    return ctx


class SeasonalRulesTest(unittest.TestCase):
    def setUp(self):
        self.plugin = make_plugin()
        self.plugin._seed_sources_from_history = Mock()
        self.plugin._check_local_shadow = Mock()
        self.configure()

    def configure(self, rules="123456 2 filter extra", review=False):
        self.plugin.init_plugin({"enabled": True, "notify": False, "season_rules": rules,
                                 "segment_review": review})

    def download(self, ctx, origin='Subscribe|{"id": 1, "name": "Example"}'):
        data = NS(context=ctx, cancel=False, origin=origin)
        self.plugin.on_resource_download(NS(event_data=data))
        return data.cancel

    def test_rules_default_off_and_duplicate_ignored(self):
        defaults = self.plugin.get_form()[1]
        self.assertEqual(defaults["season_rules"], "")
        self.assertFalse(defaults["segment_review"])
        self.configure("")
        self.assertFalse(self.download(_season_ctx()))
        self.configure("123456 2 audit extra\n123456 2 filter kids\n10 3 on raw\n123 1 filter .*")
        self.assertFalse(self.plugin._season_rules)
        self.assertEqual(self.plugin._invalid_lines, [1, 2, 3, 4])
        self.assertTrue(self.download(_season_ctx("Show.S02E03.花絮")))

    def test_audit_only_and_repeated_candidate_summary(self):
        self.configure("123456 2 audit extra")
        for _ in range(2):
            self.assertFalse(self.download(_season_ctx(description="unused metadata")))
        self.assertEqual(len(self.plugin._observations), 1)
        self.assertIn("仅记录", str(self.plugin.get_page()))
        self.assertNotIn("unused metadata", str(self.plugin.get_page()))
        self.assertFalse(self.plugin.get_data(vp.DATA_BLOCKS_KEY))
        self.plugin.init_plugin(None)
        self.assertFalse(self.plugin.get_state())
        self.assertFalse(self.plugin._season_rules)
        self.assertFalse(self.plugin._observations)

    def test_single_episode_replay_and_selection_order(self):
        contexts = [_season_ctx(f"Show.S02E{n:02d}.{tag}.1080p", ep=n)
                    for n, tag in [(1, "正片"), (2, "正片"), (3, "Extra"), (3, "正片"), (5, "正片.Extra")]]
        data = NS(contexts=contexts, origin="Subscribe|1", updated=False)
        self.plugin.on_resource_selection(NS(event_data=data))
        self.assertEqual(data.updated_contexts, [contexts[i] for i in (0, 1, 3)])
        self.assertEqual([self.download(c) for c in contexts], [False, False, True, False, True])
        self.assertTrue(self.download(_season_ctx("Show.S02E03", "加碼版")))

    def test_opt_in_markers_and_boundaries(self):
        for tag in ("Extra2", "Extraordinary", "ExtrA1", "MyExtra", "萌娃版", "会员专享版", "特别行动"):
            self.assertFalse(self.download(_season_ctx(f"Example.S02E03.{tag}")), tag)
        self.configure("123456 2 filter kids，vip")
        for tag in ("萌娃版", "萌娃当家", "会员专享版", "會員專享版"):
            self.assertTrue(self.download(_season_ctx(f"Example.S02E03.{tag}")), tag)
        self.assertFalse(self.download(_season_ctx()))

    def test_identity_and_manual_exemptions(self):
        for origin in ("Manual", "", "Unknown", "RSS", None):
            self.assertFalse(self.download(_season_ctx(), origin))
        self.assertFalse(self.download(_season_ctx(mid="111")))
        self.assertFalse(self.download(_season_ctx("Show.S01E03.Extra", season=1)))
        self.assertFalse(self.download(_season_ctx(season=3)))
        for key, value in (("tmdb_id", "222"), ("type", "电影"), ("media_source", "douban"),
                           ("library_category", "国产剧")):
            ctx = _season_ctx()
            setattr(ctx.media_info, key, value)
            self.assertFalse(self.download(ctx))
        self.assertFalse(self.download(_season_ctx("Show.Extra", season=None, ep=None)))

    def test_description_links_are_not_candidate_labels(self):
        ctx = _season_ctx("Show.S02E03", '正片 https://example.test/details?extra=1')
        self.assertFalse(self.download(ctx))
        ctx.torrent_info.description = '<a class="extra">剧集</a>'
        self.assertFalse(self.download(ctx))
        ctx.torrent_info.description = 'Extra https://example.test/details?id=3'
        self.assertTrue(self.download(ctx))

    def test_bad_optional_metadata_does_not_skip_existing_filter(self):
        broken = _season_ctx()
        class Broken:
            @property
            def episode_list(self):
                raise ValueError()
        broken.meta_info = Broken()
        data = NS(contexts=[broken, _season_ctx("Show.S02E03.花絮")], origin="Subscribe|1", updated=False)
        self.plugin.on_resource_selection(NS(event_data=data))
        self.assertEqual(data.updated_contexts, [broken])

    def test_protect_multi_episode_and_mixed_releases(self):
        for tag in ("E03-E04.Extra", "E03E04.Extra", "E03-05.Extra", "E03.正片+加码版",
                    "E03.正片 & Extra", "E03.加码版+正片", "E03.不含 Extra", "E03.全10集.Extra",
                    "E03.Extra.Complete", "E03.合集.Extra", "E03.上中下.Extra", "E03.E04.Extra"):
            self.assertFalse(self.download(_season_ctx("Show.S02" + tag)), tag)
        for key, value in (("end_episode", 7), ("end_season", 4), ("episode_group", "alt"),
                           ("season_list", [1, 2]), ("episode_list", [3, 4])):
            ctx = _season_ctx()
            setattr(ctx.meta_info, key, value)
            self.assertFalse(self.download(ctx))
        ctx = _season_ctx()
        ctx.selected_episodes = {2, 3}
        self.assertFalse(self.download(ctx))
        ctx.selected_episodes = {2}
        self.assertFalse(self.download(ctx))
        ctx.selected_episodes = {3}
        self.assertTrue(self.download(ctx))

    def test_mixed_pack_checks_file_only_with_confirmed_subscription(self):
        def intercept(name, manual):
            ctx = _season_ctx()
            ctx.meta_info.org_string = "Show.S02.Extra"
            data = NS(cancel=False, fileitem=NS(name=name, path=f"/downloads/Pack.Extra/{name}"),
                      mediainfo=ctx.media_info, meta=ctx.meta_info)
            self.plugin._source_by_hash = Mock(return_value=manual)
            self.plugin._history_cache = {}
            self.plugin.on_transfer_intercept(NS(event_data=data))
            return data.cancel
        self.assertFalse(intercept("Show.S02E03.mkv", False))
        self.plugin._source_by_hash.assert_not_called()
        for manual in (None, True):
            self.assertFalse(intercept("Show.S02E03.Extra.mkv", manual))
        self.assertTrue(intercept("Show.S02E03.Extra.mkv", False))
        self.configure("123456 2 audit extra")
        self.assertFalse(intercept("Show.S02E03.Extra.mkv", False))

    def test_season_marker_does_not_confuse_exclusion_or_bonus_tracks(self):
        for tag in ("正片】【＋【加码版】", "【正片】+【Extra】", "【Extra】＆【正片】",
                    "正片附带加码版", "不包含 Extra", "不帶加碼版", "Without.Extra",
                    "No-Extra", "Extra.Subtitles", "Extra.Audio", "Extra 字幕"):
            self.assertFalse(self.download(_season_ctx("Show.S02E03." + tag)), tag)
        self.assertTrue(self.download(_season_ctx("Show.S02E03.Extra.1080p")))

    def test_unavailable_history_does_not_block_display(self):
        self.configure("123456 2 filter extra", review=True)
        with patch.object(seasons, "recent_variants", side_effect=sqlite3.OperationalError):
            self.assertIn("未能核对",str(self.plugin.get_page()))
        with patch.object(seasons, "recent_variants", return_value=["TMDB 123456 S02E03 · extra"]):
            self.assertIn("S02E03 · extra",str(self.plugin.get_page()))

    def test_latest_success_in_scope_and_not_the_largest_row_id(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dbfile = Path(tmpdir).resolve() / "db.sqlite"
            db = sqlite3.connect(dbfile)
            try:
                db.execute("""CREATE TABLE transferhistory (id INTEGER PRIMARY KEY,media_id,seasons,
                    episodes,src,dest,media_source,type,status,episode_group,category,date,episode_part,
                    episode_offset,episode_format,episode_detail)""")
                db.executemany("""INSERT INTO transferhistory VALUES(?,'123456','S02',?,?,
                    '/private','themoviedb','电视剧',?,?,'综艺',?,NULL,NULL,NULL,NULL)""", [
                    (1,"E03","/Show.S02E03.第3期上.mkv",1,None,"2030-01-05"),
                    (2,"E03","/Show.S02E03.Extra.第2期下.mkv",1,None,"2030-01-01"),
                    (3,"E04","/Show.S02E04.Extra.mkv",1,None,"2030-01-02"),
                    (4,"E04","/Show.S02E04.Main.mkv",0,None,"2030-01-03"),
                    (5,"E05","/Show.S02E05.Extra.mkv",1,"custom","2030-01-03"),
                    (6,"E06","/Show.S02E06-E09.Extra.mkv",1,None,"2030-01-03"),
                    (7,"E07","/Show.S02E08.Extra.mkv",1,None,"2030-01-03"),
                    (8,"E08","/Pack.Extra/Show.S02E08.mkv",1,None,"2030-01-03")])
                db.commit()
            finally:
                db.close()
            before = dbfile.read_bytes()
            config, _ = seasons.rules("123456 2 filter extra")
            self.assertEqual(seasons.recent_variants(config,dbfile),["TMDB 123456 S02E04 · extra"])
            self.assertEqual(seasons.history(dbfile),{("123456",2,3,"第3期上")})
            self.assertEqual(before,dbfile.read_bytes())

    def test_segment_conflict_only_shown_as_hint(self):
        self.configure("", review=True)
        self.assertIsNone(seasons.period("第2期上线预告"))
        self.assertIsNone(seasons.period("第2期上、第2期下"))
        self.assertFalse(self.download(_season_ctx("Show.S02E03.第2期（上）")))
        self.assertFalse(self.download(_season_ctx("Show.S02E03.第2期中")))
        self.assertFalse(self.download(_season_ctx("Show.S02E04.第2期中", ep=4)))
        self.assertFalse(self.download(_season_ctx("Show.S02E05.第2期中", ep=5), "Manual"))
        with patch.object(seasons, "history", side_effect=sqlite3.OperationalError):
            page = str(self.plugin.get_page())
        self.assertIn("疑似错位 2 项", page)
        self.assertIn("第2期中 对应 E03、E04", page)
        self.assertNotIn("E05", page)
        self.assertFalse(self.plugin.get_data(vp.DATA_BLOCKS_KEY))

    def test_successful_transfer_mapping_ignores_other_groups_and_multi_episode(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dbfile = Path(tmpdir) / "db.sqlite"
            db = sqlite3.connect(dbfile)
            try:
                db.execute("CREATE TABLE transferhistory (id INTEGER PRIMARY KEY, media_id, seasons, "
                           "episodes, src, dest, media_source, type, status, episode_group)")
                db.executemany("INSERT INTO transferhistory VALUES(NULL,'9','S02',?,'/Show.第3期上.mkv',"
                               "'/第4期下/Show.strm','themoviedb','电视剧',?,?)",
                               [("E03", 1, ""), ("E04", 0, ""), ("E05", 1, "alt"), ("E05-E07", 1, "")])
                db.commit()
            finally:
                db.close()
            before = dbfile.read_bytes()
            self.assertEqual(seasons.history(dbfile), {("9", 2, 3, "第3期上")})
            self.assertEqual(before, dbfile.read_bytes())


if __name__ == "__main__":
    unittest.main()
