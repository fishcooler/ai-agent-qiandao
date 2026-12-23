from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core"))

from core import checkin
from core import doubao_signin as doubao


class _JsonOutput:
    def __init__(self):
        self.buffer = io.StringIO()
        self._redirect = contextlib.redirect_stdout(self.buffer)

    def __enter__(self):
        self._redirect.__enter__()
        return self

    def __exit__(self, *exc):
        return self._redirect.__exit__(*exc)

    def payload(self):
        return json.loads(self.buffer.getvalue().strip().splitlines()[-1])


class DoubaoAdapterTests(unittest.TestCase):
    def _run(self, adapter):
        with _JsonOutput() as output:
            code = adapter.auto()
        return code, output.payload()

    def test_risk_block_from_checkin_is_a_handled_skip(self):
        class Adapter(doubao.DoubaoSignin):
            def load_cookie(self):
                return "sessionid=test", 1

            def _detail(self, cookie):
                return {"checked_in_today": False, "continuous_days": 2}

            def _post(self, cookie, path, body):
                return {"code": 710010702, "msg": "系统错误"}

        code, payload = self._run(Adapter())
        self.assertEqual(code, 0)
        self.assertEqual(payload["result"], "RISK_BLOCKED")
        self.assertIn("710010702", payload["report"])
        self.assertIn("临时风控", payload["report"])
        self.assertFalse(payload["needs_attention"])
        self.assertIn("RISK_BLOCKED", checkin.SKIPPED_RESULTS)
        self.assertNotIn("RISK_BLOCKED", checkin.WAKE_TRIGGERS)
        self.assertNotIn("RISK_BLOCKED", checkin.GOOD_RESULTS)

    def test_risk_block_while_reading_detail_does_not_become_an_exception(self):
        class Adapter(doubao.DoubaoSignin):
            def load_cookie(self):
                return "sessionid=test", 1

            def _post(self, cookie, path, body):
                return {"code": 710010702, "msg": "系统错误"}

        code, payload = self._run(Adapter())
        self.assertEqual(code, 0)
        self.assertEqual(payload["result"], "RISK_BLOCKED")

    def test_successful_checkin_still_reports_claimed(self):
        class Adapter(doubao.DoubaoSignin):
            def load_cookie(self):
                return "sessionid=test", 1

            def _detail(self, cookie):
                return {"checked_in_today": False, "continuous_days": 2,
                        "reward": {"reward_amount": 200}}

            def _post(self, cookie, path, body):
                return {"code": 0, "data": {"reward": {"reward_amount": 400},
                                            "continuous_days": 3}}

        code, payload = self._run(Adapter())
        self.assertEqual(code, 0)
        self.assertEqual(payload["result"], "CLAIMED")
        self.assertIn("400", payload["report"])


if __name__ == "__main__":
    unittest.main()
