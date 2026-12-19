"""隔离宿主与网盘，检查定向复查的排队、覆盖与重试。"""
import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


def load_plugin():
    names = (
        "apscheduler", "apscheduler.triggers", "apscheduler.triggers.cron",
        "app", "app.plugins", "app.sdk", "app.sdk.events", "app.sdk.logging",
        "app.sdk.scheduler", "app.schemas", "app.schemas.types",
    )
    modules = {name: ModuleType(name) for name in names}
    modules["apscheduler.triggers.cron"].CronTrigger = object
    modules["app.plugins"]._PluginBase = object
    modules["app.sdk.events"].Event = object
    modules["app.sdk.events"].eventmanager = SimpleNamespace(register=lambda _: lambda fn: fn)
    modules["app.sdk.logging"].logger = Mock()
    modules["app.sdk.scheduler"].add_plugin_once_job = Mock(return_value=True)
    modules["app.schemas.types"].EventType = SimpleNamespace(TransferComplete=1, PluginAction=2)
    path = Path(__file__).resolve().parents[1] / "plugins.v3" / "mpstagefixer" / "__init__.py"
    spec = importlib.util.spec_from_file_location("mpstagefixer", path)
    plugin = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(plugin)
    return plugin


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.module = load_plugin()
        self.plugin = self.module.MPStageFixer()
        self.plugin._enabled = True
        self.schedule = self.module.add_plugin_once_job

    def send(self, path):
        self.plugin.on_transfer_complete(SimpleNamespace(event_data={
            "transferinfo": {"success": True, "target_diritem": {"path": path}},
        }))

    def test_equivalent_paths_share_job_id_and_wait_seven_minutes(self):
        self.send("/115open/最近接收/电视剧/Season 1/")
        self.send("/最近接收/电视剧/Season 1")
        self.send("/最近接收/电视剧/Season 2")
        a, b, c = self.schedule.call_args_list
        self.assertEqual(a.args[1], b.args[1])
        self.assertNotEqual(a.args[1], c.args[1])
        self.assertEqual(a.kwargs["delay_seconds"], 420)
        self.assertEqual(a.kwargs["func_kwargs"], {"dir_path": "/最近接收/电视剧/Season 1"})

    def test_unrelated_directory_does_not_schedule(self):
        self.send("/最近接收旧/电影")
        self.send("/115open/最近接收2")
        self.schedule.assert_not_called()

    def test_scheduler_rejection_is_not_reported_as_success(self):
        self.schedule.return_value = False
        self.send("/最近接收/电影")
        self.module.logger.warning.assert_called_once()
        self.module.logger.info.assert_not_called()

    def test_busy_scan_retries_and_respects_limit_and_switch(self):
        with self.module.RUN_LOCK:
            self.plugin._run_quick_check("/最近接收/电影", retries=2)
            self.plugin._run_quick_check("/最近接收/电影", retries=3)
            self.plugin._quick_check = False
            self.plugin._run_quick_check("/最近接收/电影")
        self.schedule.assert_called_once()
        job = self.schedule.call_args
        self.assertTrue(job.args[1].endswith("-r3"))
        self.assertEqual(job.kwargs["delay_seconds"], 300)
        self.assertEqual(job.kwargs["func_kwargs"]["retries"], 3)
