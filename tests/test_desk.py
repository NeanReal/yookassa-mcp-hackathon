import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from fastapi.testclient import TestClient
from paydesk.model import ModelError, OpenAIPlanner, redact
from paydesk.service import Desk, DemoMCP, import_orders
from paydesk.web import create_app, from_environment

ROOT = Path(__file__).resolve().parents[1]
def demo(planner=None):
    return Desk(import_orders(ROOT/"examples/orders.csv"),DemoMCP(),planner,"demo")

class DeskTest(unittest.TestCase):
    def test_paid(self):
        r=demo().analyze("demo-1042","Заказ всё ещё не оплачен")
        self.assertIn("1290.00",r["draft"])
        self.assertIn("сверьте статус заказа",r["next_step"])
        self.assertEqual(len(r["sources"]),2)

    def test_refund(self):
        r=demo().analyze("DEMO-1043","Где мой возврат?")
        self.assertEqual(r["conclusion"],"Частичный возврат: 900.00 RUB.")
        self.assertEqual(r["refunds"][0]["amount"],"900.00")
        self.assertEqual(len(r["sources"]),3)

    def test_unknown_never_contacts_external(self):
        r=demo(Mock(side_effect=AssertionError())).analyze("DEMO-999","Где возврат?")
        self.assertFalse(r["sources"])
        self.assertEqual(r["llm"],"not_used")

    def test_intent_selects_mcp_path(self):
        d=demo(Mock())
        d.planner.plan.return_value={"intent":"duplicate","tone":"neutral"}
        with patch.object(d.mcp,"list_refunds",side_effect=AssertionError):
            r=d.analyze("DEMO-1042","Где платёж?")
        self.assertEqual(r["llm"],"used")
        self.assertIn("не подтверждено",r["conclusion"])

    def test_model_fallback_is_visible(self):
        d=demo(Mock())
        d.planner.plan.side_effect=ModelError()
        self.assertEqual(d.analyze("DEMO-1043","Где возврат?")["llm"],"fallback")

    def test_unavailable_mcp(self):
        d=demo()
        with patch.object(d.mcp,"get_payment",side_effect=RuntimeError):
            r=d.analyze("DEMO-1042","Проверь платёж")
        self.assertIsNone(r["payment"])
        self.assertIn("Не удалось",r["conclusion"])

    def test_reject_cross_payment_refund(self):
        d=demo()
        with patch.object(d.mcp,"list_refunds",return_value=[{"id":"x","payment_id":"other","status":"succeeded","amount":{"value":"1.00","currency":"RUB"}}]):
            r=d.analyze("DEMO-1043","Где возврат?")
        self.assertEqual(r["refunds"],[])
        self.assertIn("не подтверждены",r["conclusion"])

    def test_sandbox_confirmation_is_required(self):
        with patch.dict(os.environ,{"PAYDESK_MODE":"sandbox"},clear=True),self.assertRaisesRegex(ValueError,"тестового"):
            from_environment()

    def test_import_rejects_repeated_order(self):
        with tempfile.TemporaryDirectory() as t:
            p=Path(t)/"orders.csv"
            p.write_text("order_id,payment_id\nA,11111111-1111-4111-8111-111111111111\na,11111111-1111-4111-8111-111111111111\n")
            with self.assertRaisesRegex(ValueError,"повторный"):
                import_orders(p)

    def test_sensitive_data_redaction(self):
        self.assertEqual(redact("a@example.com, 79001234567"),"[скрыто], [скрыто]")

    def test_llm_transport_and_contract(self):
        import json
        llm=OpenAIPlanner("https://example.test/v1","test","secret")
        with patch("urllib.request.urlopen") as mock:
            mock.return_value.__enter__.return_value.read.return_value=json.dumps({"choices":[{"message":{"content":'{"intent":"refund","tone":"neutral"}'}}]}).encode()
            self.assertEqual(llm.plan("Почта example@test.com, возврат"),{"intent":"refund","tone":"neutral"})
            request=mock.call_args.args[0]
            self.assertEqual(request.full_url,"https://example.test/v1/chat/completions")
            self.assertNotIn("example@test.com",request.data.decode())

    def test_web(self):
        c=TestClient(create_app(demo()))
        self.assertEqual(c.get("/").status_code,200)
        self.assertEqual(c.get("/health").json()["mode"],"demo")
        self.assertEqual(c.get("/api/config").json()["orders"],["DEMO-1042","DEMO-1043"])
        r=c.post("/api/analyze",json={"order_id":"DEMO-1043","question":"Где возврат?"})
        self.assertEqual(r.json()["refunds"][0]["amount"],"900.00")
        self.assertEqual(r.headers["cache-control"],"no-store")
        self.assertEqual(c.post("/api/analyze",data="x").status_code,415)

    def test_sandbox_order_ids_are_not_enumerated(self):
        d=demo()
        d.mode="sandbox"
        self.assertEqual(TestClient(create_app(d)).get("/api/config").json()["orders"],[])
