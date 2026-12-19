"""整季估算高于已入库单集的回归测试。全部使用合成记录和临时文件。"""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_bitrateselector import make_pack, make_plugin, make_subscribe
from bitrateselector import samepack


class SamePackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = Path(tmp.name).resolve()
        change = patch.object(samepack, "_CONFIG", config)
        change.start()
        self.addCleanup(change.stop)
        self.main = config / "user.db"
        self.index = config / "plugins/P115StrmHelper/plugin.db"
        self.index.parent.mkdir(parents=True)
        self.root = config / "media"
        self.show = self.root / "TV/Sample"
        self.folder = self.show / "Season 1"
        self.folder.mkdir(parents=True)
        self.sub = make_subscribe()
        self.nfo = self.show / "tvshow.nfo"
        self.nfo.write_text("<tvshow><tmdbid>299276</tmdbid></tvshow>", encoding="utf-8")
        self.ctx = make_pack(90, title="Sample S01 2160p 全25集 [90.00 GB]")
        self.t = self.ctx.torrent_info
        self.t.site_name = "demo"
        self.t.site = 42
        self.t.page_url = "https://example.org/details.php?id=234"
        self.t.description = self.t.title + " " + self.t.page_url
        self.t.enclosure = "https://example.org/download.php?id=234"
        self.digest = "a" * 40
        self.links = {}
        with closing(sqlite3.connect(self.main)) as db, closing(sqlite3.connect(self.index)) as ix:
            db.executescript("""
                CREATE TABLE site (id, name, url, is_active);
                INSERT INTO site VALUES (42, 'demo', 'https://example.org/', 1);
                CREATE TABLE downloadhistory (id INTEGER PRIMARY KEY, media_source, media_id, type,
                    seasons, torrent_site, torrent_name, torrent_description, episode_group,
                    download_hash, downloader, note);
                CREATE TABLE transferhistory (id INTEGER PRIMARY KEY, media_source, media_id, type,
                    status, seasons, episodes, download_hash, downloader, episode_group, dest,
                    dest_storage, src_fileitem, dest_fileitem);
            """)
            ix.execute("CREATE TABLE files (id, path, size, pickcode)")
            note = json.dumps({"subscription_download": {"subscription_id": self.sub.id}})
            db.execute("""INSERT INTO downloadhistory VALUES
                (1,'themoviedb','299276','电视剧','S01','demo',?,?,'',?,'client',?)""",
                       (self.t.title, self.t.description, self.digest, note))
            for ep in (5, 8):
                name = f"Sample S01E{ep:02d}"
                dest = f"/最近接收/TV/Sample/Season 1/{name}.mkv"
                code = f"test{ep:013d}"
                link = self.folder / (name + ".strm")
                link.write_text("http://localhost/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=" + code)
                self.links[ep] = link
                size = 2_000_000_000 + ep
                ix.execute("INSERT INTO files VALUES (?,?,?,?)", (ep, dest, size, code))
                saved = dict(size=size, path=dest, fileid=str(ep), pickcode=code, storage="disk")
                db.execute("""INSERT INTO transferhistory VALUES
                    (?,'themoviedb','299276','电视剧',1,'S01',?,?,'client',NULL,?,'disk',?,?)""",
                           (ep, f"E{ep:02d}", self.digest, dest, json.dumps({"size": size}), json.dumps(saved)))
            db.commit()
            ix.commit()

    def found(self):
        return samepack.already_imported(self.sub, self.ctx, {3, 5, 8}, self.root)

    def update(self, sql, *args, index=False):
        with closing(sqlite3.connect(self.index if index else self.main)) as db:
            db.execute(sql, args)
            db.commit()

    def plugin(self):
        baselines = {str(ep): 7 if ep in (5, 8) else 14 for ep in range(1, 26)}
        return make_plugin(_library_root=str(self.root),
                           _baselines={"themoviedb:299276:1": {"episodes": baselines}})

    def test_repeat_does_not_replace_measured_baseline(self):
        self.assertEqual(self.found(), {5, 8})
        plugin = self.plugin()
        before = json.dumps(plugin._baselines)
        self.assertEqual(plugin._wash_interested_episodes(self.sub, self.ctx, 0.15), [])
        self.assertEqual(json.dumps(plugin._baselines), before)
        self.t.page_url = None
        self.assertEqual(self.found(), {5, 8})

    def test_new_episode_and_other_version_stay_eligible(self):
        plugin = self.plugin()
        self.sub.episode_priority.pop("3")
        plugin._library_present_episodes = lambda _: {5, 8}
        self.assertEqual(plugin._wash_interested_episodes(self.sub, self.ctx, 0.15), [3])
        self.ctx.selected_episodes = [3, 5]
        self.assertEqual(plugin._wash_interested_episodes(self.sub, self.ctx, 0.15), [3])
        self.t.description = self.t.description.replace("234", "235")
        self.t.page_url = self.t.page_url.replace("234", "235")
        self.t.enclosure = self.t.enclosure.replace("234", "235")
        self.assertEqual(plugin._wash_interested_episodes(self.sub, self.ctx, 0.15), [3, 5])

    def test_conflicting_candidate_identifiers(self):
        for obj, key, val in [
            (self.t, "size", self.t.size + 100_000_000), (self.t, "site", 41),
            (self.t, "title", self.t.title + " V2"), (self.t, "info_hash", "b" * 40),
            (self.t, "page_url", "https://example.org/details.php?id=2"),
            (self.t, "enclosure", "https://example.org/download.php?id=99"),
            (self.ctx.media_info, "tmdb_id", 2), (self.sub, "id", 777),
            (self.sub, "episode_group", "group"), (self.sub, "best_version_full", True),
            (self.ctx.meta_info, "begin_season", 0), (self.ctx.meta_info, "end_season", 2),
        ]:
            with self.subTest(key=key), patch.object(obj, key, val, create=True):
                self.assertFalse(self.found())

    def test_ambiguous_site(self):
        self.update("INSERT INTO site SELECT * FROM site")
        self.assertFalse(self.found())

    def test_multiple_records_must_identify_one_torrent(self):
        self.update("UPDATE downloadhistory SET id=2")
        self.update("""INSERT INTO downloadhistory SELECT 1, media_source, media_id, type,
                     seasons, torrent_site, torrent_name, torrent_description, episode_group,
                     download_hash, downloader, note FROM downloadhistory""")
        self.assertEqual(self.found(), {5, 8})
        self.update("UPDATE downloadhistory SET download_hash=? WHERE id=1", "b" * 40)
        self.assertFalse(self.found())

    def test_later_transfer_takes_precedence_including_unknown_episode_range(self):
        self.update("""INSERT INTO transferhistory SELECT 10, media_source, media_id, type, status,
                     seasons, episodes, ?, downloader, episode_group, dest, dest_storage,
                     src_fileitem, dest_fileitem FROM transferhistory WHERE id=5""", "b" * 40)
        self.assertEqual(self.found(), {8})
        self.update("UPDATE transferhistory SET episodes='E05-E08' WHERE id=10")
        self.assertFalse(self.found())
        self.update("UPDATE transferhistory SET episodes=NULL WHERE id=10")
        self.assertFalse(self.found())
        self.update("UPDATE transferhistory SET seasons='S02' WHERE id=10")
        self.assertEqual(self.found(), {5, 8})

    def test_missing_or_wrong_link_does_not_hide_other_episode(self):
        self.links[5].unlink()
        self.assertEqual(self.found(), {8})
        self.links[5].symlink_to(self.links[8])
        self.assertEqual(self.found(), {8})
        self.links[5].unlink()
        self.links[5].write_bytes(self.links[8].read_bytes())
        self.assertEqual(self.found(), {8})
        self.nfo.write_text("<tvshow><tmdbid>1</tmdbid></tvshow>")
        self.assertFalse(self.found())

    def test_outdated_index(self):
        self.update("UPDATE files SET id=6 WHERE id=5", index=True)
        self.assertEqual(self.found(), {8})
        self.update("UPDATE files SET size=size+1 WHERE id=8", index=True)
        self.assertFalse(self.found())

    def test_bad_records_or_absent_index_fail_open(self):
        self.update("UPDATE transferhistory SET dest_fileitem='[' WHERE id=5")
        self.assertEqual(self.found(), {8})
        self.index.unlink()
        self.assertFalse(self.found())
        self.assertFalse(self.index.exists())
        self.assertEqual(self.plugin()._wash_interested_episodes(self.sub, self.ctx, 0.15), [5, 8])

    def test_no_database_for_unidentifiable_pack_or_empty_set(self):
        with patch.object(samepack, "readonly", side_effect=AssertionError):
            self.assertFalse(samepack.already_imported(self.sub, self.ctx, set(), self.root))
            self.t.description = ""
            self.assertFalse(self.found())
