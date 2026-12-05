import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from paydesk.service import Desk, DemoMCP, import_orders
from paydesk.web import create_app

SAMPLE="order_id,payment_id\nTEST-1,11111111-1111-4111-8111-111111111111\n"
OTHER="order_id;payment_id\nTEST-2;22222222-2222-4222-8222-222222222222\n"

class ImportTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.csv=Path(self.temp.name)/"orders.csv"
        self.csv.write_text(SAMPLE,encoding="utf-8")
        self.desk=Desk(import_orders(self.csv),DemoMCP(),None,"sandbox",self.csv)
        self.client=TestClient(create_app(self.desk))

    def submit(self, s, apply=False):
        return self.client.post("/api/orders/import",json={"csv_text":s,"apply":apply})

    def test_preview_makes_no_change(self):
        self.assertEqual(self.submit(OTHER).json(),{"order_count":1,"applied":False})
        self.assertIn("TEST-1",self.desk.snapshot_orders())
        self.assertEqual(self.csv.read_text(),SAMPLE)

    def test_apply_persists_and_switches_order_index(self):
        self.assertEqual(self.submit(OTHER,True).json(),{"order_count":1,"applied":True})
        self.assertEqual(set(import_orders(self.csv)),{"TEST-2"})
        self.assertEqual(set(self.desk.snapshot_orders()),{"TEST-2"})
        self.assertEqual(self.client.get("/api/config").json()["orders"],[])

    def test_duplicate_payment_rejected_before_change(self):
        blob=SAMPLE+"TEST-2,11111111-1111-4111-8111-111111111111\n"
        self.assertEqual(self.submit(blob,True).status_code,422)
        self.assertEqual(self.csv.read_text(),SAMPLE)

    def test_storage_error_preserves_current_mapping(self):
        with patch("paydesk.service.os.replace",side_effect=OSError):
            self.assertEqual(self.submit(OTHER,True).status_code,503)
        self.assertEqual(set(self.desk.snapshot_orders()),{"TEST-1"})
        self.assertEqual(self.csv.read_text(),SAMPLE)
        self.assertEqual(len(list(self.csv.parent.iterdir())),1)

    def test_empty_and_extra_columns_rejected(self):
        for text in ('"unterminated', "order_id,payment_id\n","order_id,payment_id,card\n",SAMPLE.replace("TEST-1",'"unterminated')):
            with self.subTest(text=text):
                self.assertEqual(self.submit(text).status_code,422)

    def test_request_validation_does_not_echo_input(self):
        blob="SENSITIVE_EXAMPLE" * 17_000
        response=self.client.post("/api/orders/import",json={"csv_text":blob+"X"*200_000,"apply":False})
        self.assertEqual(response.status_code,422)
        self.assertNotIn("SENSITIVE_EXAMPLE",response.text)

    def test_external_host_not_allowed(self):
        response=self.client.get("/api/config",headers={"Host":"example.test"})
        self.assertEqual(response.status_code,400)

    def test_empty_template_is_downloadable(self):
        response=self.client.get("/api/orders/template")
        self.assertEqual(response.text,"order_id,payment_id\n")
        self.assertIn("attachment",response.headers["content-disposition"])
