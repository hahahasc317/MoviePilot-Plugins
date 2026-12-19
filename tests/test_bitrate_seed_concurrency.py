"""离线模拟目录扫描、远端核验和入库事件并发。"""

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from test_bitrateselector import bs_library, make_plugin, make_subscribe


class SeedConcurrencyTest(unittest.TestCase):
    key = "themoviedb:299276:1"

    def setUp(self):
        self.plugin = make_plugin(
            _library_root=str(Path(__file__).parent),
            _baseline_lock=threading.Lock(),
            _seed_lock=threading.Lock(),
        )
        self.plugin._safe_repair_missing_records = Mock()
        self.plugin._find_show_dir = Mock(return_value=Path("模拟剧集"))
        self.files = [Path("S01E01-mediainfo.json")]
        self.plugin._find_season_dirs = Mock(return_value=[Path("模拟剧集/Season 1")])
        self.plugin._active_sidecars = Mock(return_value=self.files)
        self.plugin._mediainfo_bitrate_mbps = Mock(return_value=4.0)
        self.plugin._verified_library_bitrate = Mock(return_value=(12.0, "ok"))
        self.plugin._retire_stale_sidecar = Mock()
        oper = patch.object(bs_library, "SubscribeOper")
        self.subscriptions = oper.start().return_value.list
        self.addCleanup(oper.stop)
        self.subscriptions.return_value = [make_subscribe()]

    def test_concurrent_transfer_and_floor_win_while_other_episodes_still_merge(self):
        plugin = self.plugin
        self.files.extend(Path(f"S01E0{ep}-mediainfo.json") for ep in (2, 3, 4))
        entry = {"episodes": {"1": 4.0, "2": 4.0, "3": 4.0}, "ep_floors": {}}
        plugin._baselines = {self.key: entry}
        checking, resume = threading.Event(), threading.Event()

        def verify(_):
            checking.set()
            if not resume.wait(5):
                raise TimeoutError("核验未能恢复")
            return 12.0, "ok"

        plugin._verified_library_bitrate.side_effect = verify
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(plugin._safe_seed_baselines)
            try:
                self.assertTrue(checking.wait(2))
                self.assertFalse(plugin._safe_seed_baselines()["success"])
                self.assertTrue(plugin._baseline_lock.acquire(timeout=1))
                try:
                    # 入库后码率恰好相同，只有实测时间新增。另一集刚设置了下限。
                    entry["ep_actual"] = {"1": int(time.time())}
                    entry["ep_floors"]["2"] = [18.0, time.time()]
                finally:
                    plugin._baseline_lock.release()
            finally:
                resume.set()
            result = future.result(timeout=2)
        self.assertTrue(result["success"], result)
        self.assertEqual((result["seeded"], result["corrected"]), (1, 1))
        self.assertEqual(entry["episodes"], {"1": 4.0, "2": 4.0, "3": 12.0, "4": 12.0})
        self.assertEqual(entry["ep_floors"]["2"][0], 18.0)
        self.assertIn("1", entry["ep_actual"])
        self.assertEqual(plugin.get_data("wash_baselines")[self.key], entry)
        self.assertEqual([c.args[0] for c in plugin._retire_stale_sidecar.call_args_list], self.files[2:])

    def test_disk_io_is_unlocked_and_later_subscriptions_keep_new_writes(self):
        plugin = self.plugin
        second = "themoviedb:299276:2"
        self.subscriptions.return_value.append(make_subscribe(season=2))

        def read_sidecar(_):
            self.assertFalse(plugin._baseline_lock.locked())
            plugin._baselines[second] = {"episodes": {"1": 20.0}}
            return 4.0

        plugin._mediainfo_bitrate_mbps.side_effect = read_sidecar
        plugin._retire_stale_sidecar.side_effect = lambda *_: self.assertFalse(plugin._baseline_lock.locked())
        result = plugin._safe_seed_baselines()
        self.assertTrue(result["success"], result)
        self.assertEqual(result["seeded"], 1)
        self.assertEqual(plugin._baselines[self.key]["episodes"]["1"], 12.0)
        self.assertEqual(plugin._baselines[second]["episodes"]["1"], 20.0)

    def test_config_reload_does_not_write_into_new_baselines(self):
        plugin = self.plugin

        def reload_during_check(_):
            plugin._baselines = {}
            return 12.0, "ok"

        plugin._verified_library_bitrate.side_effect = reload_during_check
        result = plugin._safe_seed_baselines()
        self.assertFalse(result["success"])
        self.assertEqual(plugin._baselines, {})
        self.assertIsNone(plugin.get_data("wash_baselines"))
        plugin._retire_stale_sidecar.assert_not_called()
        self.assertFalse(plugin._seed_lock.locked())
