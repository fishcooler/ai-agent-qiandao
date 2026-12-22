import sys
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
        desktop._completed_days = lambda: set()
        desktop._weekly_rate = lambda: 100.0
        try:
            data = self.window.dashboard()
        finally:
            desktop._completed_days, desktop._weekly_rate = original_days, original_rate
        self.assertEqual(len(data["tools"]), 8)
        self.assertEqual(data["good"], 8)
        self.assertEqual(data["pending"], 0)
        self.assertEqual(data["failed"], 0)
        self.assertEqual(data["percent"], 100)
        self.assertEqual(data["reward"], 5750)
        self.assertEqual(data["settings"]["time"], "10:00")
        self.assertNotIn("token", str(data).lower())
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


if __name__ == "__main__":
    unittest.main()
