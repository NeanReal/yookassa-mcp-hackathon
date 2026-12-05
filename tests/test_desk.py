import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from paydesk.model import GigaChatPlanner, ModelError, OpenAIPlanner, redact, validate_draft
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
        self.assertEqual(len(r["sources"]), 3)

    def test_refund_and_receipt_combined_investigation(self):
        r = demo().analyze("DEMO-1043", "Почему вернулась только часть и где квитанция?")
        self.assertIn("Частичный возврат: 900.00 RUB.", r["conclusion"])
        self.assertIn("ФД №40830", r["conclusion"])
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

    def test_hidden_full_refund_detected_even_on_plain_payment_question(self):
        mcp = DemoMCP()
        d = Desk(
            {"FULL-1": {"payment_id": "11111111-1111-4111-8111-111111111111", "order_status": "paid", "order_amount": "1290.00"}},
            mcp,
            None,
            "demo",
        )
        with patch.object(
            mcp,
            "list_refunds",
            return_value=[
                {
                    "id": "ref-full-1",
                    "payment_id": "11111111-1111-4111-8111-111111111111",
                    "test": True,
                    "status": "succeeded",
                    "amount": {"value": "1290.00", "currency": "RUB"},
                }
            ],
        ):
            r = d.analyze("FULL-1", "Что сейчас с моим заказом? Оплата прошла?")
        self.assertEqual(r["verdict"], "mismatch")
        self.assertIn("полный возврат", r["conclusion"])
        self.assertIn("полный возврат", r["draft"])

    def test_canceled_refund_reported_as_rejected_not_missing(self):
        mcp = DemoMCP()
        d = Desk(
            {"CREF-1": {"payment_id": "11111111-1111-4111-8111-111111111111", "order_status": "refunded", "order_amount": "1290.00"}},
            mcp,
            None,
            "demo",
        )
        with patch.object(
            mcp,
            "list_refunds",
            return_value=[
                {
                    "id": "ref-canc-1",
                    "payment_id": "11111111-1111-4111-8111-111111111111",
                    "test": True,
                    "status": "canceled",
                    "amount": {"value": "1290.00", "currency": "RUB"},
                }
            ],
        ):
            r = d.analyze("CREF-1", "Где мой возврат денег?")
        self.assertEqual(r["verdict"], "mismatch")
        self.assertIn("отклонена (canceled)", r["conclusion"])
        self.assertIn("причину отказа", r["next_step"])

    def test_canceled_order_with_succeeded_payment_and_no_refund_is_mismatch(self):
        d = Desk(
            {"CORD-1": {"payment_id": "11111111-1111-4111-8111-111111111111", "order_status": "canceled", "order_amount": "1290.00"}},
            DemoMCP(),
            None,
            "demo",
        )
        r_ref = d.analyze("CORD-1", "Заказ отменили, когда придут деньги обратно?")
        self.assertEqual(r_ref["verdict"], "mismatch")
        self.assertIn("возврат в ЮKassa не оформлен", r_ref["next_step"])

        r_pay = d.analyze("CORD-1", "Почему заказ отменён, если оплата прошла?")
        self.assertEqual(r_pay["verdict"], "mismatch")
        self.assertIn("восстановления заказа либо оформите возврат", r_pay["next_step"])

    def test_refund_question_on_hold_or_canceled_payment_explains_mechanics(self):
        r_hold = demo().analyze("DEMO-1044", "Верните замороженные деньги!")
        self.assertIn("в холде", r_hold["conclusion"])
        self.assertIn("waiting_for_capture", r_hold["next_step"])

        r_canc = demo().analyze("DEMO-1046", "Платёж отменился, где возврат?")
        self.assertIn("списания не произошло", r_canc["conclusion"])

    def test_invoice_detects_crm_paid_or_amount_mismatch(self):
        d = Desk(
            {"INV-M": {"payment_id": None, "invoice_id": "inv-demo-55555555-5555-4555-8555-555555555555", "order_status": "paid", "order_amount": "2000.00"}},
            DemoMCP(),
            None,
            "demo",
        )
        r = d.analyze("INV-M", "Проверьте счёт на оплату")
        self.assertEqual(r["verdict"], "mismatch")
        self.assertIn("2000.00", r["conclusion"])
        self.assertIn("«оплачен»", r["conclusion"])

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
        self.assertTrue(
            validate_draft(
                "Здравствуйте! Платёж на 3000.00 RUB успешен, фискальный чек зарегистрирован (ФД №FD-105).",
                allowed_numbers={"3000.00", "FD-105"},
            )
        )
        self.assertFalse(
            validate_draft(
                "Здравствуйте! Платёж на 105 RUB успешен.",
                allowed_numbers={"3000.00", "FD-105"},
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

    def test_sensitive_data_redaction_including_card_pan_and_bank_account(self):
        self.assertEqual(
            redact("Почта a@example.com, тел 79001234567, карта 4276 3800 1234 5678, счёт 40817810099910004312"),
            "Почта [скрыто], тел [скрыто], карта [скрыто], счёт [скрыто]",
        )

    def test_duplicate_claim_surfaces_list_payments_failure(self):
        d = demo()
        with patch.object(d.mcp, "list_payments", side_effect=RuntimeError("mcp down")):
            r = d.analyze("DEMO-1042", "Списали деньги два раза!")
        self.assertEqual(r["verdict"], "incomplete")
        self.assertIn("прочитать не удалось", r["conclusion"])
        self.assertIn("get_payments вернул ошибку", r["next_step"])

    def test_llm_transport_contract_and_redirect_blocking(self):
        import httpx

        captured: list[httpx.Request] = []
        real_client = httpx.Client

        def ok_handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"intent":"refund","tone":"neutral"}'}}]},
            )

        llm = OpenAIPlanner("https://example.test/v1", "test", "secret")
        with patch(
            "paydesk.model.httpx.Client",
            side_effect=lambda **kw: real_client(transport=httpx.MockTransport(ok_handler), **kw),
        ):
            self.assertEqual(
                llm.plan("Почта example@test.com, возврат и квитанция"),
                {"intent": "refund", "tone": "neutral", "checks": ["refunds", "receipts"]},
            )
        self.assertEqual(str(captured[0].url), "https://example.test/v1/chat/completions")
        self.assertNotIn("example@test.com", captured[0].content.decode("utf-8"))

        def redirect_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"Location": "http://internal.test/steal"})

        with patch(
            "paydesk.model.httpx.Client",
            side_effect=lambda **kw: real_client(transport=httpx.MockTransport(redirect_handler), **kw),
        ):
            with self.assertRaises(ModelError):
                llm.plan("Где возврат?")

    def test_gigachat_oauth_caching_refresh_and_question_context(self):
        import httpx

        oauth_calls = 0
        chat_payloads: list[dict] = []
        real_client = httpx.Client

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal oauth_calls
            if request.url.host == "ngw.devices.sberbank.ru":
                oauth_calls += 1
                self.assertEqual(request.headers["authorization"], "Basic dGVzdC1rZXktMTIzNDU2Nzg5MA==")
                return httpx.Response(200, json={"access_token": f"tok-{oauth_calls}", "expires_at": 9999999999000})
            self.assertEqual(request.url.host, "api.giga.chat")
            body = json.loads(request.content.decode("utf-8"))
            chat_payloads.append(body)
            if request.headers["authorization"] == "Bearer tok-1" and len(chat_payloads) == 2:
                return httpx.Response(401, json={"message": "expired"})
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": "Здравствуйте! По заказу DEMO-1042 платёж на 1290.00 RUB прошёл успешно, повторно оплачивать не нужно."
                            }
                        }
                    ]
                },
            )

        gc = GigaChatPlanner("dGVzdC1rZXktMTIzNDU2Nzg5MA==", "GigaChat-3-Ultra")
        with patch(
            "paydesk.model.httpx.Client",
            side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        ):
            first = gc.compose_draft(
                tone="empathetic",
                question="Нужно ли мне оплачивать заказ повторно?",
                facts=["Платёж 1290.00 RUB успешен."],
                allowed_numbers={"DEMO-1042", "1290.00"},
            )
            second = gc.compose_draft(
                tone="neutral",
                question="Прошла ли оплата?",
                facts=["Платёж 1290.00 RUB успешен."],
                allowed_numbers={"DEMO-1042", "1290.00"},
            )
        self.assertIn("DEMO-1042", first)
        self.assertIn("1290.00 RUB", second)
        self.assertEqual(oauth_calls, 2)  # Cached on first call, refreshed once on 401
        self.assertIn("customer_question", chat_payloads[0]["messages"][1]["content"])
        with self.assertRaises(ValueError):
            GigaChatPlanner("dGVzdC1rZXktMTIzNDU2Nzg5MA==", base_url="https://evil.example/v1")

    def test_web_including_chunked_limit_and_case_insensitive_json(self):
        c = TestClient(create_app(demo()))
        self.assertEqual(c.get("/").status_code, 200)
        self.assertEqual(c.get("/health").json()["mode"], "demo")
        self.assertEqual(
            c.get("/api/config").json()["orders"],
            ["DEMO-1042", "DEMO-1043", "DEMO-1044", "DEMO-1045", "DEMO-1046"],
        )
        r = c.post(
            "/api/analyze",
            content=json.dumps({"order_id": "DEMO-1043", "question": "Где возврат?"}).encode("utf-8"),
            headers={"Content-Type": "Application/JSON ; charset=utf-8"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["refunds"][0]["amount"], "900.00")
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertEqual(c.post("/api/analyze", content=b"x").status_code, 415)

        def oversized_chunks():
            yield b'{"order_id":"DEMO-1042","question":"'
            for _ in range(20):
                yield b"A" * 1024
            yield b'"}'

        too_big = c.post(
            "/api/analyze",
            content=oversized_chunks(),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(too_big.status_code, 413)
        self.assertEqual(too_big.headers["cache-control"], "no-store")

    def test_sandbox_order_ids_are_not_enumerated(self):
        d = demo()
        d.mode = "sandbox"
        self.assertEqual(TestClient(create_app(d)).get("/api/config").json()["orders"], [])


if __name__ == "__main__":
    unittest.main()
