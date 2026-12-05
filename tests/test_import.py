import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from paydesk.service import DemoMCP, Desk, import_orders
from paydesk.web import create_app, from_environment

SAMPLE = "order_id,payment_id\nTEST-1,11111111-1111-4111-8111-111111111111\n"
OTHER = "order_id;payment_id\nTEST-2;22222222-2222-4222-8222-222222222222\n"
EXTENDED = (
    "order_id,payment_id,invoice_id,order_status,order_amount\n"
    "TEST-3,11111111-1111-4111-8111-111111111111,,не оплачен,1290.00\n"
    "TEST-4,,inv_test_1234567890,unpaid,1800.00\n"
)


class ImportTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.csv = Path(self.temp.name) / "orders.csv"
        self.csv.write_text(SAMPLE, encoding="utf-8")
        self.desk = Desk(import_orders(self.csv), DemoMCP(), None, "sandbox", self.csv)
        self.client = TestClient(create_app(self.desk))

    def submit(self, s, apply=False):
        return self.client.post("/api/orders/import", json={"csv_text": s, "apply": apply})

    def test_preview_makes_no_change(self):
        self.assertEqual(self.submit(OTHER).json(), {"order_count": 1, "applied": False})
        self.assertIn("TEST-1", self.desk.snapshot_orders())
        self.assertEqual(self.csv.read_text(encoding="utf-8"), SAMPLE)

    def test_apply_persists_and_switches_order_index(self):
        self.assertEqual(self.submit(OTHER, True).json(), {"order_count": 1, "applied": True})
        self.assertEqual(set(import_orders(self.csv)), {"TEST-2"})
        self.assertEqual(set(self.desk.snapshot_orders()), {"TEST-2"})
        self.assertEqual(self.client.get("/api/config").json()["orders"], [])

    def test_extended_crm_columns_persist_and_reload(self):
        self.assertEqual(self.submit(EXTENDED, True).json(), {"order_count": 2, "applied": True})
        reloaded = import_orders(self.csv)
        self.assertEqual(reloaded["TEST-3"]["order_status"], "unpaid")
        self.assertEqual(reloaded["TEST-3"]["order_amount"], "1290.00")
        self.assertEqual(reloaded["TEST-4"]["invoice_id"], "inv_test_1234567890")

    def test_duplicate_payment_rejected_before_change(self):
        blob = SAMPLE + "TEST-2,11111111-1111-4111-8111-111111111111\n"
        self.assertEqual(self.submit(blob, True).status_code, 422)
        self.assertEqual(self.csv.read_text(encoding="utf-8"), SAMPLE)

    def test_storage_error_preserves_current_mapping(self):
        with patch("paydesk.service.os.replace", side_effect=OSError):
            self.assertEqual(self.submit(OTHER, True).status_code, 503)
        self.assertEqual(set(self.desk.snapshot_orders()), {"TEST-1"})
        self.assertEqual(self.csv.read_text(encoding="utf-8"), SAMPLE)
        self.assertEqual(len(list(self.csv.parent.iterdir())), 1)

    def test_empty_and_pii_columns_rejected(self):
        for text in (
            '"unterminated',
            "order_id,payment_id\n",
            "order_id,payment_id,card\n",
            "order_id,payment_id,customer_email\n",
            "order_id,payment_id\n-1+1,11111111-1111-4111-8111-111111111111\n",
            "order_id,payment_id\n.hidden,11111111-1111-4111-8111-111111111111\n",
            SAMPLE.replace("TEST-1", '"unterminated'),
        ):
            with self.subTest(text=text):
                self.assertEqual(self.submit(text).status_code, 422)

    def test_request_validation_does_not_echo_input(self):
        blob = "SENSITIVE_EXAMPLE" * 17_000
        response = self.client.post("/api/orders/import", json={"csv_text": blob + "X" * 200_000, "apply": False})
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("SENSITIVE_EXAMPLE", response.text)

    def test_external_host_not_allowed(self):
        response = self.client.get("/api/config", headers={"Host": "example.test"})
        self.assertEqual(response.status_code, 400)

    def test_templates_are_downloadable(self):
        basic = self.client.get("/api/orders/template")
        self.assertEqual(basic.text, "order_id,payment_id\n")
        self.assertIn("attachment", basic.headers["content-disposition"])
        ext = self.client.get("/api/orders/template?extended=true")
        self.assertEqual(ext.text, "order_id,payment_id,invoice_id,order_status,order_amount\n")

    def test_public_demo_allows_preview_but_blocks_apply_and_accepts_custom_host(self):
        import os

        demo_desk = Desk(import_orders(self.csv), DemoMCP(), None, "demo")
        with patch.dict(
            os.environ,
            {"PAYDESK_PUBLIC_DEMO": "true", "PAYDESK_ALLOWED_HOSTS": "demo.paydesk.test,localhost"},
        ):
            pub = TestClient(create_app(demo_desk))
            cfg = pub.get("/api/config", headers={"Host": "demo.paydesk.test"})
            self.assertEqual(cfg.status_code, 200)
            self.assertTrue(cfg.json()["public_demo"])
            preview = pub.post(
                "/api/orders/import",
                headers={"Host": "demo.paydesk.test"},
                json={"csv_text": OTHER, "apply": False},
            )
            self.assertEqual(preview.status_code, 200)
            blocked = pub.post(
                "/api/orders/import",
                headers={"Host": "demo.paydesk.test"},
                json={"csv_text": OTHER, "apply": True},
            )
            self.assertEqual(blocked.status_code, 403)
        with patch.dict(os.environ, {"PAYDESK_ALLOWED_HOSTS": "*"}):
            with self.assertRaisesRegex(ValueError, "sandbox"):
                create_app(self.desk)

    def test_public_demo_accepts_cloud_domain_without_explicit_allowed_hosts(self):
        import os

        demo_desk = Desk(import_orders(self.csv), DemoMCP(), None, "demo")
        with patch.dict(os.environ, {"PAYDESK_PUBLIC_DEMO": "true"}, clear=False):
            os.environ.pop("PAYDESK_ALLOWED_HOSTS", None)
            pub = TestClient(create_app(demo_desk))
            cfg = pub.get("/api/config", headers={"Host": "paydesk-demo.onrender.com"})
            self.assertEqual(cfg.status_code, 200)
            self.assertTrue(cfg.json()["public_demo"])

    def test_sandbox_starts_cleanly_without_existing_orders_csv_and_creates_it_on_import(self):
        import os

        missing_csv = Path(self.temp.name) / "fresh_local" / "orders.csv"
        env = {
            "PAYDESK_MODE": "sandbox",
            "YOOKASSA_TEST_SHOP_CONFIRMED": "true",
            "YOOKASSA_MCP_TOKEN": "test_token_placeholder_123",
            "PAYDESK_ORDERS": str(missing_csv),
            "LLM_BASE_URL": "http://127.0.0.1:11434/v1",
            "LLM_MODEL": "qwen2.5:3b",
        }
        with patch.dict(os.environ, env, clear=True):
            fresh_desk = from_environment()
            self.assertEqual(fresh_desk.snapshot_orders(), {})
            client = TestClient(create_app(fresh_desk))
            self.assertEqual(client.get("/api/config").json()["order_count"], 0)
            res = client.post("/api/orders/import", json={"csv_text": SAMPLE, "apply": True})
            self.assertEqual(res.status_code, 200)
            self.assertTrue(missing_csv.is_file())
            self.assertIn("TEST-1", fresh_desk.snapshot_orders())


if __name__ == "__main__":
    unittest.main()
