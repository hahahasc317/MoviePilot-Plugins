"""使用合成数据检查日报口径、隐私边界与调度。"""
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import sys

from test_mpstagefixer_schedule import load_plugin

SPEC = importlib.util.spec_from_file_location(
    "stage_daily", Path(__file__).resolve().parents[1] / "plugins.v3" / "mpstagefixer" / "daily.py"
)
daily = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(daily)


class DailyTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.path = root / "user.db"
        self.folder = root / "logs"
        (self.folder / "plugins").mkdir(parents=True)
        db = sqlite3.connect(self.path)
        db.executescript("""
            CREATE TABLE subscribe(id);
            INSERT INTO subscribe VALUES(9);
            CREATE TABLE site(id,rss,is_active);
            INSERT INTO site VALUES (8,'https://feed.invalid/secret',1);
            CREATE TABLE subscriptionsitebudget(site_id,consecutive_failures,last_error,next_allowed_at);
            INSERT INTO subscriptionsitebudget VALUES(8,11,'登录失败 secret',NULL);
            CREATE TABLE transferhistory(date,status);
            INSERT INTO transferhistory VALUES('2025-01-20 13:00:00',1),('2025-01-20 14:00:00',0);
            CREATE TABLE downloadhistory(id,downloader,download_hash,media_source,media_id,seasons,episodes,date,note);
        """)
        for i, (date, ep, sid) in enumerate([(18, 1, 9), (20, 1, 9), (20, 2, 9), (20, 1, 10), (20, 1, None)]):
            note = json.dumps({"subscription_download": {"subscription_id": sid}}) if sid else "?"
            db.execute("INSERT INTO downloadhistory VALUES(?,?,?,?,?,?,?,?,?)",
                       (i, "local", "a"*40, "tmdb", "7", "S01", str(ep), f"2025-01-{date} 13:00:00", note))
        db.commit()
        db.close()
        self.now = datetime(2025, 1, 20, 21)

    def test_retries_not_new_selections(self):
        info = daily.collect(self.path, self.now)
        self.assertEqual((info["downloads"], info["repeated"]), (4, 1))
        self.assertEqual((info["same_as_last"], info["changed"]), (1, 1))
        self.assertEqual((info["success"], info["transfers"]), (1, 2))
        self.assertEqual(info["budget"], [[8, 11, "登录或权限提示", ""]])
        self.assertNotIn("secret", str(info))

    def test_distinguish_previous_selection_from_earlier_retry(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO downloadhistory SELECT 7,downloader,upper(download_hash),"
                       "media_source,media_id,seasons,episodes,date,note FROM downloadhistory WHERE id=1")
            db.execute("INSERT INTO downloadhistory SELECT 8,downloader,download_hash,"
                       "media_source,media_id,'S02',episodes,date,note FROM downloadhistory WHERE id=1")
        db.close()
        info = daily.collect(self.path, self.now)
        self.assertEqual((info["repeated"], info["same_as_last"], info["changed"]), (2, 1, 2))
        self.assertIn("集号有变化 2 次", daily.summary(info, {}, {}, {}))
        self.assertEqual(daily.collect(self.path, datetime(2025, 2, 20))["changed"], 0)

    def test_conflict_is_explicit_and_never_prints_error_details(self):
        (self.folder / "moviepilot.log").write_text(
            "【ERROR】2025-01-20 15:00:01 qbittorrent.py 添加种子出错：Conflict\n"
            "【ERROR】2025-01-20 15:00:02 qbittorrent.py 添加种子出错: conflict  \n"
            "【ERROR】2025-01-20 15:00:03 qbittorrent.py 添加种子出错：Conflict.2025.secret\n"
            "【ERROR】2025-01-20 15:00:04 qbittorrent.py 添加种子出错：409\n"
            "【ERROR】2025-01-20 15:00:05 qbittorrent.py 添加种子出错：Conflict" + " "*4096 + "secret\n",
            encoding="utf8")
        info = daily.collect(self.path, self.now)
        self.assertEqual(info["errors"], {"add_error": 5, "add_conflict": 2})
        output = daily.summary(info, {}, {}, {})
        self.assertIn("Conflict 2 次，其他添加错误 3 次", output)
        self.assertNotIn("secret", output)
        self.assertNotIn("secret", str(info))

    def test_incomplete_window_and_no_leaks(self):
        (self.folder / "moviepilot.log").write_text(
            "【ERROR】2025-01-20 15:00:00 rss.py 获取 RSS 失败 https://feed.invalid/?secret\n"
            "【ERROR】2025-01-20 15:00:00 torrents.py 返回 RSS 格式无效\n"
            "【ERROR】2025-01-20 15:00:01 submission.py 限流\n"
            "【ERROR】2025-01-20 15:00:02 qbittorrent.py 添加种子出错\n"
            "【ERROR】2025-01-20 21:00:00 rss.py 获取 RSS 失败\n", encoding="utf8")
        data = daily.collect(self.path, self.now)
        self.assertEqual(data["errors"], {"rss": 1, "limited": 1, "add_error": 1})
        self.assertEqual(data["rss"], {8: 1})
        output = daily.summary(data, data, {"source": "quick"}, {"alerts": 2, "details": ["secret"]})
        self.assertIn("覆盖不足", output)
        self.assertIn("未解除提醒 2", output)
        self.assertNotIn("最近全量扫描", output)
        self.assertNotIn("secret", output)
        self.assertNotIn("feed.invalid", output)

    def test_missing_optional_table_and_symlink(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("DROP TABLE subscriptionsitebudget")
        conn.close()
        (self.folder / "moviepilot.log").symlink_to(self.path)
        info = daily.collect(self.path, self.now)
        self.assertIsNone(info["budget"])
        self.assertFalse(info["covered"])

    def test_private_site_labels_and_separate_issue_counts(self):
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE site ADD COLUMN name")
            db.execute("UPDATE site SET name='示例站'")
            db.execute("INSERT INTO site VALUES (9,'https://feed2.invalid',1,'https://unsafe.invalid/token')")
            self.assertEqual(daily._site_labels(db,{8,9}), {"8": "示例站"})
        info = daily.collect(self.path, self.now)
        self.assertEqual(info["site_names"], {"8": "示例站"})
        output = daily.summary(info, {}, {}, dict(video_alerts=2, metadata_alerts=3, other_versions=4))
        self.assertNotIn("示例站", output)
        self.assertIn("入库链路待核 2", output)
        self.assertIn("仅资料 3", output)
        self.assertIn("4 个文件", output)
        info["source_problems"] = dict(missing=1, error=2, limited=False, details=["private"])
        summary = daily.summary(info, {}, {}, {})
        self.assertIn("源文件缺失 1 个", summary)
        self.assertNotIn("private", summary)
        info["source_problems"] = None
        self.assertIn("查询未完成", daily.summary(info, {}, {}, {}))
        self.assertFalse(info["errors"])

    def test_two_monitors_one_path(self):
        lines = ["【INFO】2025-01-20 13:"+clock+" 【"+origin+"】生成 STRM 文件成功：/private/"+title+".strm"
                 for clock,origin,title in (
                     ("00:00", "监控生活事件", "secret"), ("01:00", "监控整理STRM生成", "secret"),
                     ("02:00", "监控生活事件", "other"), ("05:00", "监控整理STRM生成", "other"))]
        (self.folder/"plugins"/"p115strmhelper.log").write_text("\n".join(lines), encoding="utf8")
        report = daily.collect(self.path, self.now)
        self.assertEqual(report["generation"], {"events": 4, "pairs": 1})
        self.assertNotIn("private", str(report))

    def site_rows(self):
        future = self.now + timedelta(minutes=17, seconds=9)
        stamp = future.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        with sqlite3.connect(self.path) as db:
            db.execute("ALTER TABLE site ADD COLUMN name")
            db.execute("ALTER TABLE subscriptionsitebudget ADD COLUMN last_outcome")
            db.execute("UPDATE site SET name='原站'")
            db.execute("UPDATE subscriptionsitebudget SET next_allowed_at=?,last_outcome='deferred'", (stamp,))
            for number, name, active, status, until in (
                (9, "流控示例", 1, "deferred", stamp),
                (10, "正常访问", 1, "success", stamp),
                (11, "已过期", 1, "deferred", self.now.isoformat()),
                (12, "已关闭", 0, "deferred", stamp),
                (13, "时间无效", 1, "deferred", "invalid"),
                (14, "http://test.invalid/private", 1, "deferred", future.isoformat()),
            ):
                db.execute("INSERT INTO site VALUES (?,NULL,?,?)", (number, active, name))
                detail = "触发流控规则 secret" if number == 9 else "private"
                db.execute("INSERT INTO subscriptionsitebudget VALUES (?,0,?,?,?)", (number, detail, until, status))
        db.close()
        return future

    def test_live_waiting_sites_rechecked_on_open_and_never_requested(self):
        future = self.site_rows()
        with patch.object(daily, "logs", side_effect=AssertionError("no log scans on page")):
            lines = daily.current_sites(self.path, self.now)
            self.assertEqual(len(lines), 3)
            self.assertIn("原站 · 连续失败 11 次", lines[0])
            self.assertEqual(lines[1], "流控示例 · 触发流控，最早可重试 01-20 21:17:09")
            self.assertEqual(lines[2], "站点 14 · 暂缓访问，最早可重试 01-20 21:17:09")
            self.assertNotIn("secret", str(lines))
            self.assertNotIn("private", str(lines))
            self.assertEqual(daily.current_sites(self.path, future), ["原站 · 连续失败 11 次，登录或权限提示"])

    def test_deferred_sites_do_not_count_as_failures_or_disclose_names(self):
        self.site_rows()
        info = daily.collect(self.path, self.now)
        self.assertEqual([r[0] for r in info["deferred_sites"]], [9, 14])
        self.assertEqual(len(info["budget"]), 1)
        self.assertEqual(info["site_names"], {"8": "原站", "9": "流控示例"})
        body = daily.summary(info, {}, {}, {})
        self.assertIn("站点 9 触发流控，最早可重试 01-20 21:17:09", body)
        self.assertNotIn("站点 9 连续失败", body)
        self.assertNotIn("流控示例", body)
        self.assertNotIn("private", str(info))
        self.assertNotIn("secret", str(info))

    def test_readonly_status_rejects_missing_and_linked_database(self):
        other = self.path.with_name("other.db")
        self.assertEqual(daily.current_sites(other), [])
        self.assertFalse(other.exists())
        other.symlink_to(self.path)
        self.assertEqual(daily.current_sites(other), [])
        self.assertEqual(daily.current_sites(self.path, self.now), ["站点 8 · 连续失败 11 次，登录或权限提示"])
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE subscriptionsitebudget")
        db.close()
        self.assertEqual(daily.current_sites(self.path, self.now), [])

    def test_site_panel_switch_and_empty_result(self):
        module = load_plugin()
        module.daily = daily
        plugin = module.MPStageFixer()
        plugin.get_data = Mock(return_value={})
        plugin._scan_page_content = lambda: []
        plugin._review_page_content = lambda: []
        with patch.dict(sys.modules, {"mpstagefixer": module}), patch.object(
                daily, "current_sites", return_value=["示例站 · 触发流控"]) as current:
            plugin.get_page()
            current.assert_not_called()
            plugin._daily_report = True
            self.assertIn("示例站 · 触发流控", str(plugin.get_page()))
            current.return_value = []
            self.assertNotIn("当前站点状态", str(plugin.get_page()))

    def test_notification_once_and_switches(self):
        module = load_plugin()
        plugin = module.MPStageFixer()
        plugin._enabled = True
        plugin.post_message = Mock()
        state = {}
        plugin.get_data = state.get
        plugin.save_data = state.__setitem__
        plugin._now = lambda: "2025-01-20 20:45:00"
        module.daily = daily
        sample = daily.collect(self.path, self.now)
        with patch.dict(sys.modules, {"mpstagefixer": module}), patch.object(daily, "collect", return_value=sample) as get:
            plugin._safe_health()
            get.assert_not_called()
            plugin._daily_report = True
            plugin._safe_health()
            plugin._safe_health()
            get.assert_called_once()
            plugin.post_message.assert_called_once()
            plugin._notify = False
            state.clear()
            plugin._safe_health()
            self.assertIn("summary", state[module.DAILY_KEY])
            plugin.post_message.assert_called_once()
