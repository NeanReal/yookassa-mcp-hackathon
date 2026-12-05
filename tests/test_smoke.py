import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from paydesk.smoke import check_sandbox, main

ENV_EXAMPLE = str(Path(__file__).resolve().parents[1] / ".env.sandbox.example")


class SmokeTests(unittest.TestCase):
    def test_demo_checks_all_five_fixture_cases(self):
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(main(["demo"]), 0)
        self.assertEqual(out.getvalue().count("OK:"), 5)

    def test_sandbox_does_not_accept_model_fallback(self):
        desk = Mock()
        desk.analyze.return_value = {"llm": "fallback", "intent": "payment", "sources": ["MCP: get_payment"]}
        params = SimpleNamespace(env_file=ENV_EXAMPLE, order="SAMPLE", refund_order=None, receipt_order=None)
        with (
            patch.dict(os.environ, {"PAYDESK_MODE": "sandbox"}, clear=True),
            patch("paydesk.smoke.from_environment", return_value=desk),
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(check_sandbox(params), 1)

    def test_sandbox_requires_explicit_mode(self):
        with patch.dict(os.environ, {"PAYDESK_MODE": "demo"}, clear=True), redirect_stderr(StringIO()):
            self.assertEqual(main(["sandbox", "--env-file", ENV_EXAMPLE, "--order", "any"]), 2)

    def test_sandbox_checks_payment_refund_and_receipt_sources(self):
        desk = Mock()
        desk.analyze.side_effect = [
            {"llm": "used", "intent": "payment", "draft_source": "llm", "sources": ["MCP: get_payment"]},
            {"llm": "used", "intent": "refund", "draft_source": "llm", "sources": ["MCP: список возвратов"]},
            {"llm": "used", "intent": "receipt", "draft_source": "llm", "sources": ["MCP: get_receipts"]},
        ]
        params = SimpleNamespace(
            env_file=ENV_EXAMPLE,
            order="SAMPLE",
            refund_order="TESTREFUND",
            receipt_order="TESTRECEIPT",
        )
        with (
            patch.dict(os.environ, {"PAYDESK_MODE": "sandbox"}, clear=True),
            patch("paydesk.smoke.from_environment", return_value=desk),
            redirect_stdout(StringIO()) as out,
        ):
            self.assertEqual(check_sandbox(params), 0)
        self.assertEqual(desk.analyze.call_count, 3)
        self.assertNotIn("TESTREFUND", out.getvalue())
        self.assertNotIn("TESTRECEIPT", out.getvalue())


if __name__ == "__main__":
    unittest.main()
