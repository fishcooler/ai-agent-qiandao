from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core"))

import codearts_signin as codearts


def daily_item(status="ELIGIBLE", claimable=True):
    return {
        "id": 34,
        "type": "USER_LOGIN",
        "title": "每日签到领积分",
        "status": status,
        "claimable": claimable,
        "pendingTotalAmount": 50.0,
    }


class CodeArtsTests(unittest.TestCase):
    def test_claim_succeeds_even_when_confirm_fails(self):
        calls = []

        def request(method, path, query, body, sess):
            calls.append(path)
            if path.endswith("/delivery"):
                return 200, {"code": 0, "data": {"items": [daily_item()]}}
            if path.endswith("/claim"):
                return 200, {"code": 0}
            if path.endswith("/confirm"):
                return 502, {"code": None}
            raise AssertionError(path)

        with mock.patch.object(codearts, "load_session", return_value={"token": "x"}), \
                mock.patch.object(codearts, "session_state",
                                  return_value={"expired": False, "expires_at": "2099-01-01"}), \
                mock.patch.object(codearts, "signed_request", side_effect=request):
            code, out = codearts.run("auto")
        self.assertEqual(code, 0)
        self.assertEqual(out["result"], "CLAIMED")
        self.assertIn("确认暂未完成", out["report"])
        self.assertTrue(any(path.endswith("/confirm") for path in calls))

    def test_already_claimed_does_not_confirm_again(self):
        calls = []

        def request(method, path, query, body, sess):
            calls.append(path)
            return 200, {"code": 0, "data": {"items": [daily_item("CLAIMED", False)]}}

        with mock.patch.object(codearts, "load_session", return_value={"token": "x"}), \
                mock.patch.object(codearts, "session_state",
                                  return_value={"expired": False, "expires_at": "2099-01-01"}), \
                mock.patch.object(codearts, "signed_request", side_effect=request):
            code, out = codearts.run("auto")
        self.assertEqual(code, 0)
        self.assertEqual(out["result"], "ALREADY")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
