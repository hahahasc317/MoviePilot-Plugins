"""综艺正片净化单测（宿主模块以桩替代）：python3 -m unittest discover tests"""
import enum
import importlib.util
import sys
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


if __name__ == "__main__":
    unittest.main()
