import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from paydesk.model import ModelError, OpenAIPlanner, redact, validate_draft
from paydesk.service import DemoMCP, Desk, import_orders
from paydesk.web import create_app, from_environment

ROOT = Path(__file__).resolve().parents[1]


def demo(planner=None):
    return Desk(import_orders(ROOT / "examples/orders.csv"), DemoMCP(), planner, "demo")


class DeskTest(unittest.TestCase):
    def test_paid_order_detects_crm_mismatch(self):
        r = demo().analyze("demo-1042", "Заказ всё ещё не оплачен, хотя деньги списали")
        self.assertEqual(r["verdict"], "mismatch")
        self.assertIn("1290.00", r["draft"])
        self.assertIn("сверьте статус заказа", r["next_step"])
        self.assertEqual(len(r["sources"]), 2)

    def test_refund_and_receipt_combined_investigation(self):
        r = demo().analyze("DEMO-1043", "Почему вернулась только часть и где чек?")
        self.assertIn("Частичный возврат: 900.00 RUB.", r["conclusion"])
        self.assertIn("ФД №40855", r["conclusion"])
        self.assertEqual(r["refunds"][0]["amount"], "900.00")
        self.assertEqual(len(r["sources"]), 4)

    def test_hybrid_payment_and_refund_includes_both_next_steps(self):
        d = Desk(
            {"HYB-1": {"payment_id": "22222222-2222-4222-8222-222222222222", "order_status": "unpaid", "order_amount": "3000.00"}},
            DemoMCP(),
            Mock(),
            "demo",
        )
        d.planner.plan.return_value = {"intent": "payment", "tone": "empathetic", "checks": ["refunds"]}
        d.planner.compose_draft.side_effect = ModelError()
        r = d.analyze("HYB-1", "Деньги списались потом вернулись")
        self.assertEqual(r["verdict"], "mismatch")
        self.assertIn("webhook", r["next_step"])
        self.assertIn("возвращённые позиции", r["next_step"])
        self.assertIn("900.00 RUB", r["draft"])

    def test_receipt_only_investigation(self):
        r = demo().analyze("DEMO-1042", "Пришлите фискальный чек об оплате заказа")
        self.assertEqual(r["intent"], "receipt")
        self.assertEqual(len(r["receipts"]), 1)
        self.assertIn("ФД №40821", r["conclusion"])
        self.assertIn("Демо-данные: get_receipts", r["sources"])

    def test_waiting_for_capture_hold_guidance(self):
        r = demo().analyze("DEMO-1044", "Деньги заморозили, почему заказ не оплачен?")
        self.assertEqual(r["payment"]["status"], "waiting_for_capture")
        self.assertIn("capture", r["next_step"])

    def test_invoice_pending_without_payment(self):
        r = demo().analyze("DEMO-1045", "Проверьте счёт по заказу")
        self.assertEqual(r["invoice"], {"status": "pending", "amount": "1800.00", "currency": "RUB"})
        self.assertIsNone(r["payment"])
        self.assertIn("Демо-данные: get_invoice", r["sources"])

    def test_canceled_payment_autonomously_finds_retry_via_get_payments(self):
        r = demo().analyze("DEMO-1046", "Первая оплата отменилась, я оплатил со второй попытки, заказ отменён!")
        self.assertEqual(r["payment"]["status"], "canceled")
        self.assertEqual(r["verdict"], "mismatch")
        self.assertIn("Демо-данные: get_payments", r["sources"])
        self.assertIn("1990.00 RUB", r["conclusion"])

    def test_duplicate_claim_finds_nearby_second_charge_when_present(self):
        d = Desk(
            {"DUP-1": {"payment_id": "77777777-7777-4777-8777-777777777777"}},
            DemoMCP(),
            None,
            "demo",
        )
        with patch.object(
            d.mcp,
            "list_payments",
            return_value=[
                {
                    "id": "77777777-7777-4777-8777-777777777777",
                    "status": "succeeded",
                    "test": True,
                    "amount": {"value": "1990.00", "currency": "RUB"},
                    "created_at": "2026-12-05T12:14:00.000Z",
                },
                {
                    "id": "88888888-8888-4888-8888-888888888888",
                    "status": "succeeded",
                    "test": True,
                    "amount": {"value": "1990.00", "currency": "RUB"},
                    "created_at": "2026-12-05T12:16:00.000Z",
                },
            ],
        ):
            r = d.analyze("DUP-1", "Списали деньги два раза!")
        self.assertEqual(r["verdict"], "mismatch")
        self.assertIn("Демо-данные: get_payments", r["sources"])
        self.assertIn("найдено ещё активных операций на ту же сумму: 1", r["conclusion"])

    def test_invoice_resolves_linked_payment_when_paid(self):
        d = demo()
        with patch.object(
            d.mcp,
            "get_invoice",
            return_value={
                "id": "inv-demo-55555555-5555-4555-8555-555555555555",
                "status": "succeeded",
                "test": True,
                "amount": {"value": "1290.00", "currency": "RUB"},
                "payment_id": "11111111-1111-4111-8111-111111111111",
            },
        ):
            r = d.analyze("DEMO-1045", "Оплатил по счёту, проверьте статус")
        self.assertEqual(r["payment"]["status"], "succeeded")
        self.assertIn("Демо-данные: get_invoice", r["sources"])
        self.assertIn("Демо-данные: get_payment", r["sources"])

    def test_amount_mismatch_between_crm_and_yookassa(self):
        d = Desk(
            {"ORD-1": {"payment_id": "11111111-1111-4111-8111-111111111111", "order_status": "paid", "order_amount": "1500.00"}},
            DemoMCP(),
            None,
            "demo",
        )
        r = d.analyze("ORD-1", "Проверьте сумму оплаты")
        self.assertEqual(r["verdict"], "mismatch")
        self.assertIn("1500.00", r["conclusion"])
        self.assertIn("1290.00", r["conclusion"])

    def test_unknown_never_contacts_external(self):
        r = demo(Mock(side_effect=AssertionError())).analyze("DEMO-999", "Где возврат?")
        self.assertFalse(r["sources"])
        self.assertEqual(r["llm"], "not_used")
        self.assertEqual(r["verdict"], "missing_order")

    def test_intent_selects_mcp_path(self):
        d = demo(Mock())
        d.planner.plan.return_value = {"intent": "duplicate", "tone": "neutral"}
        d.planner.compose_draft.side_effect = ModelError()
        with patch.object(d.mcp, "list_refunds", side_effect=AssertionError):
            r = d.analyze("DEMO-1042", "Где платёж?")
        self.assertEqual(r["llm"], "used")
        self.assertIn("не подтверждено", r["conclusion"])

    def test_two_phase_llm_composes_fact_checked_draft_and_blocks_hallucination(self):
        planner = Mock()
        planner.plan.return_value = {"intent": "payment", "tone": "empathetic", "checks": []}
        planner.compose_draft.return_value = (
            "Здравствуйте! Платёж на сумму 1290.00 RUB прошёл успешно, повторно оплачивать заказ не нужно. "
            "Мы передали заказ на обновление статуса в магазине."
        )
        d = demo(planner)
        ok_res = d.analyze("DEMO-1042", "Деньги списались, заказ не оплачен")
        self.assertEqual(ok_res["draft_source"], "llm")
        self.assertIn("1290.00 RUB", ok_res["draft"])

        # Hallucinated amount (500.00) or promised deadline ("завтра") must be rejected
        planner.compose_draft.return_value = "Здравствуйте! Вернём вам 500.00 RUB завтра."
        guarded_res = d.analyze("DEMO-1042", "Деньги списались, заказ не оплачен")
        self.assertEqual(guarded_res["draft_source"], "verified_fallback")
        self.assertNotIn("500.00", guarded_res["draft"])
        self.assertNotIn("завтра", guarded_res["draft"])

    def test_validate_draft_guardrail_rules(self):
        self.assertTrue(
            validate_draft(
                "Здравствуйте! По данным платёжной системы, платёж на 1290.00 RUB успешен.",
                allowed_numbers={"1290.00"},
            )
        )
        self.assertFalse(
            validate_draft(
                "Здравствуйте! Деньги придут в течение 3 рабочих дней.",
                allowed_numbers={"900.00"},
            )
        )
        self.assertFalse(
            validate_draft(
                "Здравствуйте! Пришлите полный номер карты для проверки.",
                allowed_numbers=set(),
            )
        )

    def test_model_fallback_is_visible(self):
        d = demo(Mock())
        d.planner.plan.side_effect = ModelError()
        self.assertEqual(d.analyze("DEMO-1043", "Где возврат?")["llm"], "fallback")

    def test_unavailable_mcp(self):
        d = demo()
        with patch.object(d.mcp, "get_payment", side_effect=RuntimeError):
            r = d.analyze("DEMO-1042", "Проверь платёж")
        self.assertIsNone(r["payment"])
        self.assertIn("Не удалось", r["conclusion"])

    def test_reject_cross_payment_refund(self):
        d = demo()
        with patch.object(
            d.mcp,
            "list_refunds",
            return_value=[{"id": "x", "payment_id": "other", "status": "succeeded", "amount": {"value": "1.00", "currency": "RUB"}}],
        ):
            r = d.analyze("DEMO-1043", "Где возврат?")
        self.assertEqual(r["refunds"], [])
        self.assertIn("не подтверждены", r["conclusion"])

    def test_sandbox_confirmation_is_required(self):
        with patch.dict(os.environ, {"PAYDESK_MODE": "sandbox"}, clear=True), self.assertRaisesRegex(ValueError, "тестового"):
            from_environment()

    def test_import_rejects_repeated_order(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "orders.csv"
            p.write_text("order_id,payment_id\nA,11111111-1111-4111-8111-111111111111\na,11111111-1111-4111-8111-111111111111\n")
            with self.assertRaisesRegex(ValueError, "повторный"):
                import_orders(p)

    def test_sensitive_data_redaction_including_card_pan(self):
        self.assertEqual(
            redact("Почта a@example.com, тел 79001234567, карта 4276 3800 1234 5678"),
            "Почта [скрыто], тел [скрыто], карта [скрыто]",
        )

    def test_llm_transport_and_contract(self):
        llm = OpenAIPlanner("https://example.test/v1", "test", "secret")
        with patch("urllib.request.urlopen") as mock:
            mock.return_value.__enter__.return_value.read.return_value = json.dumps(
                {"choices": [{"message": {"content": '{"intent":"refund","tone":"neutral"}'}}]}
            ).encode()
            self.assertEqual(
                llm.plan("Почта example@test.com, возврат"),
                {"intent": "refund", "tone": "neutral", "checks": ["refunds"]},
            )
            request = mock.call_args.args[0]
            self.assertEqual(request.full_url, "https://example.test/v1/chat/completions")
            self.assertNotIn("example@test.com", request.data.decode())

    def test_web(self):
        c = TestClient(create_app(demo()))
        self.assertEqual(c.get("/").status_code, 200)
        self.assertEqual(c.get("/health").json()["mode"], "demo")
        self.assertEqual(
            c.get("/api/config").json()["orders"],
            ["DEMO-1042", "DEMO-1043", "DEMO-1044", "DEMO-1045", "DEMO-1046"],
        )
        r = c.post("/api/analyze", json={"order_id": "DEMO-1043", "question": "Где возврат?"})
        self.assertEqual(r.json()["refunds"][0]["amount"], "900.00")
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertEqual(c.post("/api/analyze", content=b"x").status_code, 415)

    def test_sandbox_order_ids_are_not_enumerated(self):
        d = demo()
        d.mode = "sandbox"
        self.assertEqual(TestClient(create_app(d)).get("/api/config").json()["orders"], [])


if __name__ == "__main__":
    unittest.main()
