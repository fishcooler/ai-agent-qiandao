from __future__ import annotations

import copy
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
TEST_DATA = Path(tempfile.mkdtemp(prefix="ai-checkin-tests-"))
os.environ["AI_CHECKIN_DATA_DIR"] = str(TEST_DATA)
sys.path.insert(0, str(ROOT))

import engine
from engine import CheckinEngine


class CoreTests(unittest.TestCase):
    def test_all_enabled_platforms_and_scripts_exist(self):
        config = engine.checkin.load_config()
        enabled = {name for name, spec in config["platforms"].items() if spec.get("enabled")}
        self.assertEqual(enabled, set(engine.TOOL_INFO))
        for name in enabled:
            spec = config["platforms"][name]
            script = engine.CORE_DIR / spec["dir"] / spec["script"]
            self.assertTrue(script.is_file(), f"{name}: {script}")
        self.assertEqual(config["platforms"]["trae"]["env"]["TRAE_ALLOW_REFRESH"], "0")

    def test_last_json_accepts_noise(self):
        payload = {"result": "ALREADY", "report": "today"}
        raw = "noise\n" + json.dumps(payload) + "\n"
        self.assertEqual(engine.checkin.last_json(raw, ""), payload)

    def test_redaction(self):
        token = "a" * 48
        text = "Bearer abcdefghijklmnopqrstuvwxyz token=" + token
        redacted = engine.checkin.redact(text)
        self.assertNotIn(token, redacted)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", redacted)

    def test_frozen_python_runner_uses_hidden_entry(self):
        spec = {"runner": "python", "script": "x.py"}
        with mock.patch.object(engine.checkin.sys, "frozen", True, create=True), \
                mock.patch.object(engine.checkin.sys, "executable", r"C:\App\AI签到助手.exe"):
            command = engine.checkin.resolve_runner(spec)
        self.assertEqual(command, [r"C:\App\AI签到助手.exe", "--run-adapter"])

    def test_bundled_node_exists(self):
        self.assertTrue(engine.NODE_EXE.is_file())
        self.assertTrue((engine.NODE_EXE.parent / "NODE-LICENSE.txt").is_file())


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.instance = CheckinEngine()

    def test_scan_does_not_require_auth_file_for_installed_tool(self):
        def fake_first(patterns):
            patterns = list(patterns)
            if any("WorkBuddy" in item for item in patterns):
                return r"C:\Apps\WorkBuddy\WorkBuddy-app.exe"
            return ""

        with mock.patch.object(engine, "_first_existing", side_effect=fake_first), \
                mock.patch.object(CheckinEngine, "_registry_candidates", return_value=[]):
            tools = self.instance.scan_tools()
        self.assertTrue(tools["workbuddy"]["installed"])
        self.assertTrue(tools["workbuddy"]["available"])
        self.assertFalse(tools["workbuddy"]["auth_found"])
        self.assertFalse(tools["loomy"]["available"])
        self.assertFalse(tools["teleagent"]["available"])

    def test_reward_limits_match_platform_products(self):
        self.assertEqual(engine.TOOL_INFO["trae"]["daily_points"], 150)
        self.assertIn("非会员", engine.TOOL_INFO["trae"]["reward"])
        self.assertEqual(engine.TOOL_INFO["codearts"]["daily_points"], 50)
        self.assertEqual(engine.TOOL_INFO["doubao"]["daily_points"], 200)
        self.assertEqual(engine.TOOL_INFO["raccoon"]["daily_points"], 300)
        self.assertEqual(engine.TOOL_INFO["scnet"]["daily_points"], 0)
        self.assertEqual(engine.TOOL_INFO["autoclaw"]["daily_points"], 0)
        self.assertEqual(sum(item["daily_points"] for item in engine.TOOL_INFO.values()), 6450)

    def test_explicit_unavailable_tool_is_not_run(self):
        self.instance.tools = {"teleagent": {"available": False}}
        with mock.patch.object(engine.checkin, "run_platform") as run:
            self.instance.run_checkin(["teleagent"], "manual")
        run.assert_not_called()

    def test_auto_schedule_and_single_retry(self):
        now = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
        self.instance.settings["time"] = "10:00"
        self.instance.settings["auto_enabled"] = True
        self.assertEqual(self.instance.should_auto_run(now - timedelta(minutes=1)), "")
        self.assertEqual(self.instance.should_auto_run(now), "auto")
        self.instance.state["auto"]["last_attempt"] = now.strftime("%Y-%m-%d")
        self.assertEqual(self.instance.should_auto_run(now), "")
        self.instance.state["auto"]["retry_at"] = now.timestamp() - 1
        self.assertEqual(self.instance.should_auto_run(now), "retry")
        self.instance.state["auto"]["retry_attempt"] = now.strftime("%Y-%m-%d")
        self.assertEqual(self.instance.should_auto_run(now), "")

    def test_run_records_success_and_pending(self):
        self.instance.tools = {
            "workbuddy": {"available": True, "auto_enabled": True},
            "loomy": {"available": True, "auto_enabled": True},
        }

        def fake_wake(name, _spec, _row, _lines):
            if name == "workbuddy":
                return {"platform": name, "result": "ALREADY", "report": "已签到", "seconds": 0.1}
            return {"platform": name, "result": "AUTH_REJECTED", "report": "需要登录", "seconds": 0.2}

        with mock.patch.object(engine.checkin, "run_platform", return_value={}), \
                mock.patch.object(engine.checkin, "run_with_wake", side_effect=fake_wake), \
                mock.patch.object(engine.checkin, "write_log"):
            ok = self.instance.run_checkin(["workbuddy", "loomy"], "manual")
        self.assertTrue(ok)
        self.assertEqual(self.instance.state["tools"]["workbuddy"]["result"], "ALREADY")
        self.assertEqual(self.instance.state["tools"]["loomy"]["result"], "AUTH_REJECTED")
        self.assertEqual(self.instance.settings["retry_minutes"], 40)

    def test_writable_paths_are_injected(self):
        self.instance.tools = {"workbuddy": {"available": True, "auto_enabled": True}}
        captured = {}

        def fake_wake(name, spec, _row, _lines):
            captured[name] = spec
            return {"platform": name, "result": "ALREADY", "report": "ok", "seconds": 0.1}

        with mock.patch.object(engine.checkin, "run_platform", return_value={}), \
                mock.patch.object(engine.checkin, "run_with_wake", side_effect=fake_wake), \
                mock.patch.object(engine.checkin, "write_log"):
            self.instance.run_checkin(["workbuddy"], "manual")
        spec = captured["workbuddy"]
        self.assertEqual(spec["env"]["WORKBUDDY_ACCOUNTS_DIR"], str(engine.DATA_DIR / "workbuddy-accounts"))
        self.assertEqual(spec["env"]["WORKBUDDY_SIGNIN_LOG"], str(engine.LOG_DIR / "workbuddy-signin.log"))

    def test_disabled_and_unknown_platforms_do_not_run(self):
        self.instance.tools = {"workbuddy": {"available": True}}
        self.instance.config["platforms"]["workbuddy"]["enabled"] = False
        with mock.patch.object(engine.checkin, "run_platform") as run:
            self.instance.run_checkin(["workbuddy", "unknown"], "manual")
        run.assert_not_called()

    def test_risk_block_is_skipped_and_schedules_no_retry(self):
        self.instance.tools = {"doubao": {"available": True, "auto_enabled": True}}
        self.instance.state["auto"] = {}

        def fake_run(_name, _spec):
            return {"platform": "doubao", "result": "RISK_BLOCKED", "report": "官方临时风控",
                    "seconds": 0.1, "needs_attention": False}

        with mock.patch.object(engine.checkin, "run_platform", side_effect=fake_run), \
                mock.patch.object(engine.checkin, "run_with_wake",
                                  side_effect=lambda _name, _spec, row, _lines: row), \
                mock.patch.object(engine.checkin, "write_log"):
            ok = self.instance.run_checkin(["doubao"], "auto")
        self.assertTrue(ok)
        self.assertEqual(self.instance.state["tools"]["doubao"]["result"], "RISK_BLOCKED")
        self.assertEqual(self.instance.state["auto"]["retry_at"], 0)
        self.assertEqual(engine.result_text("RISK_BLOCKED"), "临时风控")
        self.assertEqual(engine.result_text("UPGRADE_REQUIRED"), "需要升级客户端")
        self.assertEqual(engine.result_text("ACCOUNT_RESTRICTED"), "账号异常")


if __name__ == "__main__":
    unittest.main()
