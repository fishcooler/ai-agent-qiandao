import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import app as desktop
from engine import ROOT, TOOL_INFO


class FakeEngine:
    def __init__(self, callback):
        self.callback = callback
        self.settings = {
            "auto_enabled": True, "time": "10:00", "startup": True, "retry": True,
            "retry_minutes": 40, "tools": {name: True for name in TOOL_INFO},
        }
        self.tools = {}
        self.is_running = False
        self.scanned = False

    def save_settings(self, settings):
        self.settings = settings

    def scan_tools(self):
        self.scanned = True


class UiTests(unittest.TestCase):
    def setUp(self):
        self.original = desktop.CheckinEngine
        desktop.CheckinEngine = lambda callback: FakeEngine(callback)
        self.window = desktop.CheckinApp()

    def tearDown(self):
        self.window.closing = True
        self.window._push_event.set()
        desktop.CheckinEngine = self.original

    def test_dashboard_uses_real_tool_results_and_exposes_all_pages(self):
        today = datetime.now().strftime("%Y-%m-%d")
        self.window.engine.tools = {
            name: {
                "name": name, "label": info["label"], "reward": info["reward"],
                "installed": True, "auth_found": True, "available": True, "exe": "fake.exe",
                "last": {"date": today, "result": "ALREADY", "report": "今日已签到", "at": "2026-12-22 10:00:00"},
            }
            for name, info in TOOL_INFO.items()
        }
        original_days, original_rate = desktop._completed_days, desktop._weekly_rate
        desktop._completed_days = lambda: {}
        desktop._weekly_rate = lambda: 100.0
        try:
            data = self.window.dashboard()
        finally:
            desktop._completed_days, desktop._weekly_rate = original_days, original_rate
        self.assertEqual(len(data["tools"]), len(TOOL_INFO))
        self.assertEqual(data["good"], len(TOOL_INFO))
        self.assertEqual(data["pending"], 0)
        self.assertEqual(data["failed"], 0)
        self.assertEqual(data["percent"], 100)
        self.assertEqual(data["reward"], sum(info["daily_points"] for info in TOOL_INFO.values()))
        self.assertEqual(data["settings"]["time"], "10:00")
        # 奖励文案里允许出现 “Tokens”，但任何真实凭据/令牌都不能进入 dashboard。
        self.assertNotIn("bearer", str(data).lower())
        self.assertNotIn("access_token", str(data).lower())
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        for page in ("overview", "tools", "auto", "logs"):
            self.assertIn(f'id="page-{page}"', html)
        self.assertTrue((ROOT / "ui" / "styles.css").is_file())
        self.assertTrue((ROOT / "ui" / "app.js").is_file())

    def test_streak_calculation_uses_consecutive_calendar_days(self):
        today = datetime.now().date()
        days = {(today - timedelta(days=offset)).strftime("%Y-%m-%d") for offset in (0, 1, 2, 5)}
        streak, longest = desktop._streaks(days)
        self.assertEqual(streak, 3)
        self.assertEqual(longest, 3)

    def test_completed_days_keeps_partial_when_later_manual_retry_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "checkin-20261222.log").write_text(
                "[x] 结束：8 正常 / 0 待登录 / 0 跳过 / 0 失败\n", encoding="utf-8")
            (root / "checkin-20261223.log").write_text(
                "[x] 结束：7 正常 / 0 待登录 / 0 跳过 / 1 失败\n"
                "[x] 结束：0 正常 / 0 待登录 / 0 跳过 / 1 失败\n", encoding="utf-8")
            (root / "checkin-20261224.log").write_text(
                "[x] 结束：5 正常 / 0 待登录 / 0 跳过 / 2 失败\n", encoding="utf-8")
            original = desktop.LOG_DIR
            desktop.LOG_DIR = root
            try:
                days = desktop._completed_days()
            finally:
                desktop.LOG_DIR = original
        self.assertEqual(days["2026-12-22"], "full")
        self.assertEqual(days["2026-12-23"], "partial")
        self.assertEqual(days["2026-12-24"], "partial")

    def test_uninstalled_tool_is_gray_and_not_counted(self):
        today = datetime.now().strftime("%Y-%m-%d")
        self.window.engine.tools = {
            name: {
                "name": name, "label": info["label"], "reward": info["reward"],
                "installed": name != "teleagent", "auth_found": True,
                "available": name != "teleagent", "exe": "fake.exe",
                "last": {"date": today, "result": "ALREADY", "report": "今日已签到", "at": "x"},
            }
            for name, info in TOOL_INFO.items()
        }
        original_days, original_rate = desktop._completed_days, desktop._weekly_rate
        desktop._completed_days = lambda: {}
        desktop._weekly_rate = lambda: 100.0
        try:
            data = self.window.dashboard()
        finally:
            desktop._completed_days, desktop._weekly_rate = original_days, original_rate
        tele = next(tool for tool in data["tools"] if tool["name"] == "teleagent")
        self.assertFalse(tele["available"])
        self.assertEqual(tele["display"], "未安装")
        self.assertEqual(data["total"], len(TOOL_INFO) - 1)
        self.assertEqual(data["good"], len(TOOL_INFO) - 1)
        self.assertEqual(data["unavailable"], 1)

    def test_desktop_icon_extracts_png_from_real_exe(self):
        icon = desktop._desktop_icon(sys.executable)
        self.assertTrue(icon.startswith("data:image/png;base64,"))
        self.assertGreater(len(icon), 200)

    def test_auto_validation_rejects_invalid_time(self):
        result = self.window.api.save_auto({"time": "25:99"})
        self.assertFalse(result["ok"])
        self.assertIn("HH:MM", result["message"])

    def test_js_api_exposes_only_callable_members(self):
        # pywebview 会递归遍历 js_api 的公开属性；任何公开子对象都会把
        # Window.native 带进遍历，导致 WebView2 卡死。
        for name in dir(self.window.api):
            if not name.startswith("_"):
                self.assertTrue(callable(getattr(self.window.api, name)), name)
        self.assertFalse(hasattr(self.window.api, "app"))
        self.assertIs(self.window.api._app, self.window)

    def test_push_dashboard_is_non_blocking(self):
        started = time.monotonic()
        for _ in range(5):
            self.window.push_dashboard()
        self.assertLess(time.monotonic() - started, 0.2)

    def test_scan_api_returns_without_waiting_for_ui(self):
        started = time.monotonic()
        result = self.window.api.scan_tools()
        self.assertLess(time.monotonic() - started, 0.2)
        self.assertTrue(result["ok"])
        for _ in range(100):
            if not self.window.scanning:
                break
            time.sleep(0.01)
        self.assertTrue(self.window.engine.scanned)
        self.assertFalse(self.window.scanning)

    def test_report_points_prefers_primary_claim_over_incidental_bonus(self):
        report = ("成功领取 100 积分（连续 61 天，累计 6100 积分）；"
                  "领旅行礼物 +6 积分；派 Buddy 去演播厅")
        self.assertEqual(desktop._report_points(report, 100), 100)
        self.assertEqual(desktop._report_points("每日签到成功 +5000 积分", 5000), 5000)
        self.assertEqual(desktop._report_points("签到成功，积分 +500", 500), 500)
        self.assertEqual(desktop._report_points("今日奖励200积分", 200), 200)


if __name__ == "__main__":
    unittest.main()
