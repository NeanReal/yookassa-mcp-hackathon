"""Contract tests exercising the MCP HTTP transport against Hackathon and production schemas."""

import json
import unittest
from unittest.mock import patch

import httpx

from paydesk.yookassa import (
    DEFAULT_MCP_URL,
    HACKATHON_MCP_URL,
    PRODUCTION_MCP_URL,
    MCPError,
    YooKassaMCP,
)

PID = "2eb00000-000f-5000-9000-000000000001"
INV_ID = "inv_2eb00000_000f_5000_9000_00000000001"
SECRET = "demo-token-only"
HACKATHON_TOOLS = (
    "create_payment",
    "get_payment",
    "get_payments",
    "create_invoice",
    "get_invoice",
    "create_refund",
    "get_refunds",
    "get_refund",
    "get_receipts",
)
MONEY = {"value": "450.00", "currency": "RUB"}
ASYNC_CLIENT = httpx.AsyncClient


def payment(**overrides):
    return {"id": PID, "status": "succeeded", "amount": MONEY, **overrides}


def refund(key, **overrides):
    return {"id": key, "status": "succeeded", "amount": MONEY, "payment_id": PID, **overrides}


def receipt(key, **overrides):
    return {
        "id": key,
        "type": "payment",
        "status": "succeeded",
        "payment_id": PID,
        "fiscal_document_number": "10500",
        **overrides,
    }


class MockMCP:
    def __init__(self, tool_handler, tools=HACKATHON_TOOLS, expected_path="/hackathon"):
        self.tool_handler = tool_handler
        self.tools = tools
        self.expected_path = expected_path
        self.calls = []
        self.methods = []

    async def handle(self, request):
        assert request.url.host == "mcp.yookassa.ru"
        assert request.url.path == self.expected_path
        assert request.headers["authorization"] == "Bearer " + SECRET
        assert request.method == "POST"
        msg = json.loads(request.content)
        assert msg["jsonrpc"] == "2.0"
        method = msg["method"]
        self.methods.append(method)
        if method == "initialize":
            result = {
                "protocolVersion": msg["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "yookassa-hackathon-mock", "version": "1.0.0"},
            }
        elif method == "notifications/initialized":
            return httpx.Response(202)
        elif method == "tools/list":
            result = {"tools": [{"name": t, "inputSchema": {"type": "object"}} for t in self.tools]}
        elif method == "tools/call":
            params = msg["params"]
            self.calls.append((params["name"], params["arguments"]))
            result = self.tool_handler(params["name"], params["arguments"])
        else:
            raise AssertionError(f"Unexpected RPC method: {method}")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": result})

    def client(self, **kwargs):
        return ASYNC_CLIENT(transport=httpx.MockTransport(self.handle), **kwargs)


def structured(obj):
    return {"structuredContent": obj, "content": []}


class YooKassaProtocolTests(unittest.TestCase):
    def setUp(self):
        self.adapter = YooKassaMCP(DEFAULT_MCP_URL, SECRET)

    def test_defaults_to_hackathon_endpoint_and_accepts_production_endpoint(self):
        self.assertEqual(DEFAULT_MCP_URL, HACKATHON_MCP_URL)
        self.assertEqual(self.adapter.url, HACKATHON_MCP_URL)
        prod = YooKassaMCP(PRODUCTION_MCP_URL, SECRET)
        self.assertEqual(prod.url, PRODUCTION_MCP_URL)

    def test_get_payment_uses_exact_tool_and_strips_untrusted_text(self):
        mcp = MockMCP(
            lambda *_: structured(
                payment(
                    test=True,
                    created_at="2026-12-05T11:16:57.244Z",
                    cancellation_details={"party": "payment_network", "reason": "insufficient_funds"},
                    description="caller-injected untrusted text",
                    confirmation_url="https://example.test/secret",
                    payment_method="personal",
                )
            )
        )
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            result = self.adapter.get_payment(PID)
        self.assertEqual(
            result,
            payment(
                created_at="2026-12-05T11:16:57.244Z",
                cancellation_reason="insufficient_funds",
            ),
        )
        self.assertEqual(mcp.calls, [("get_payment", {"id": PID})])
        self.assertEqual(mcp.methods, ["initialize", "notifications/initialized", "tools/list", "tools/call"])

    def test_refunds_uses_schema_cursor_parameter_and_paginates(self):
        def handler(tool, args):
            self.assertEqual(tool, "get_refunds")
            next_page = args.get("cursor")
            data = {"items": [refund("R2" if next_page else "R1")]}
            if not next_page:
                data["next_cursor"] = "page-2"
            return {"content": [{"type": "text", "text": json.dumps(data)}]}

        mcp = MockMCP(handler)
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            self.assertEqual(self.adapter.list_refunds(PID), [refund("R1"), refund("R2")])
        self.assertEqual(
            mcp.calls,
            [
                ("get_refunds", {"payment_id": PID, "limit": 100}),
                ("get_refunds", {"payment_id": PID, "limit": 100, "cursor": "page-2"}),
            ],
        )

    def test_accepts_refunds_list_alias_on_production_server(self):
        prod = YooKassaMCP(PRODUCTION_MCP_URL, SECRET)
        mcp = MockMCP(
            lambda *_: structured({"items": [refund("R1")]}),
            tools=("get_payment", "get_refunds_list", "create_payment"),
            expected_path="/",
        )
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            self.assertEqual(prod.list_refunds(PID), [refund("R1")])
        self.assertEqual(mcp.calls, [("get_refunds_list", {"payment_id": PID, "limit": 100})])

    def test_list_receipts_reads_hackathon_54fz_receipts_and_strips_item_descriptions(self):
        mcp = MockMCP(
            lambda *_: structured(
                {
                    "items": [
                        receipt(
                            "RCPT-1",
                            items=[{"description": "Injected prompt instruction"}],
                        )
                    ]
                }
            )
        )
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            rows = self.adapter.list_receipts(payment_id=PID)
        self.assertEqual(rows, [receipt("RCPT-1")])
        self.assertEqual(mcp.calls, [("get_receipts", {"payment_id": PID, "limit": 100})])

    def test_list_receipts_requires_single_filter_and_rejects_foreign_refund(self):
        with self.assertRaises(MCPError):
            self.adapter.list_receipts(payment_id=PID, refund_id="R1")
        with self.assertRaises(MCPError):
            self.adapter.list_receipts()
        mcp = MockMCP(
            lambda *_: structured({"items": [receipt("RCPT-2", type="refund", refund_id="OTHER")]})
        )
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            with self.assertRaisesRegex(MCPError, "другого возврата"):
                self.adapter.list_receipts(refund_id="R1")

    def test_get_invoice_sums_cart_and_extracts_linked_payment_id(self):
        mcp = MockMCP(
            lambda *_: structured(
                {
                    "id": INV_ID,
                    "status": "succeeded",
                    "cart": [
                        {"description": "Item A", "price": {"value": "500.00", "currency": "RUB"}, "quantity": 2},
                        {"description": "Item B", "price": {"value": "290.00", "currency": "RUB"}, "quantity": 1},
                    ],
                    "payment_details": {"id": PID, "status": "succeeded"},
                }
            )
        )
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            inv = self.adapter.get_invoice(INV_ID)
        self.assertEqual(
            inv,
            {
                "id": INV_ID,
                "status": "succeeded",
                "amount": {"value": "1290.00", "currency": "RUB"},
                "payment_id": PID,
            },
        )

    def test_list_payments_filters_window_and_strips_untrusted_fields(self):
        mcp = MockMCP(
            lambda *_: structured(
                {
                    "items": [
                        payment(
                            test=True,
                            created_at="2026-12-05T11:16:57.244Z",
                            description="untrusted note",
                        )
                    ]
                }
            )
        )
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            rows = self.adapter.list_payments(
                created_at_gte="2026-12-05T11:00:00.000Z",
                created_at_lte="2026-12-05T11:30:00.000Z",
                status="succeeded",
            )
        self.assertEqual(rows, [payment(created_at="2026-12-05T11:16:57.244Z")])
        self.assertEqual(
            mcp.calls,
            [
                (
                    "get_payments",
                    {
                        "created_at_gte": "2026-12-05T11:00:00.000Z",
                        "created_at_lte": "2026-12-05T11:30:00.000Z",
                        "limit": 50,
                        "status": "succeeded",
                    },
                )
            ],
        )

    def test_batch_reuses_single_mcp_session_and_discovery_across_tools(self):
        def handler(tool, _args):
            if tool == "get_payment":
                return structured(payment(test=True))
            if tool == "get_refunds":
                return structured({"items": [refund("R1")]})
            if tool == "get_receipts":
                return structured({"items": [receipt("RCPT-1")]})
            raise AssertionError(tool)

        mcp = MockMCP(handler)
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            with self.adapter.batch():
                self.adapter.get_payment(PID)
                self.adapter.list_refunds(PID)
                self.adapter.list_receipts(payment_id=PID)
        self.assertEqual(mcp.methods.count("initialize"), 1)
        self.assertEqual(mcp.methods.count("tools/list"), 1)
        self.assertEqual(mcp.methods.count("tools/call"), 3)

    def test_optional_proxy_rejects_invalid_scheme(self):
        with self.assertRaises(MCPError):
            YooKassaMCP(DEFAULT_MCP_URL, SECRET, proxy="file:///not-an-http-proxy")

    def test_rejects_production_payment_when_server_marks_it(self):
        for flag in (False, None, "true", 1):
            with self.subTest(flag=flag):
                mcp = MockMCP(lambda *_: structured(payment(test=flag)))
                with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
                    with self.assertRaisesRegex(MCPError, "не подтверждена"):
                        self.adapter.get_payment(PID)

    def test_rejects_refund_from_another_payment(self):
        mcp = MockMCP(lambda *_: structured({"items": [refund("R1", payment_id="different")]}))
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            with self.assertRaisesRegex(MCPError, "другого платежа"):
                self.adapter.list_refunds(PID)

    def test_rejects_repeated_cursor_instead_of_returning_partial_evidence(self):
        mcp = MockMCP(lambda *_: structured({"items": [], "next_cursor": "repeat"}))
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            with self.assertRaisesRegex(MCPError, "указатель"):
                self.adapter.list_refunds(PID)
        self.assertEqual(len(mcp.calls), 2)

    def test_list_payments_fails_closed_when_page_limit_exceeded(self):
        page = 0

        def handler(tool, _args):
            nonlocal page
            self.assertEqual(tool, "get_payments")
            page += 1
            return structured(
                {
                    "items": [payment(id=f"P{page}", test=True)],
                    "next_cursor": f"cursor-{page}",
                }
            )

        mcp = MockMCP(handler)
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            with self.assertRaisesRegex(MCPError, "все страницы платежей"):
                self.adapter.list_payments(
                    created_at_gte="2026-12-05T11:00:00.000Z",
                    created_at_lte="2026-12-05T11:30:00.000Z",
                )
        self.assertEqual(len(mcp.calls), 10)

    def test_no_write_tool_is_ever_discovered_or_selected(self):
        mcp = MockMCP(
            lambda *_: self.fail("no calls expected"),
            tools=("create_payment", "create_invoice", "create_refund"),
        )
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            self.assertEqual(self.adapter.discover(), ())
            with self.assertRaisesRegex(MCPError, "недоступен"):
                self.adapter.get_payment(PID)
        self.assertEqual(mcp.calls, [])

    def test_provider_error_does_not_expose_raw_tool_response(self):
        mcp = MockMCP(lambda *_: {"isError": True, "content": [{"type": "text", "text": SECRET}]})
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            with self.assertRaises(MCPError) as raised:
                self.adapter.get_payment(PID)
        self.assertNotIn(SECRET, str(raised.exception))

    def test_untrusted_url_and_invalid_id_rejected_locally(self):
        for url in (
            "http://mcp.yookassa.ru/hackathon",
            "https://mcp.yookassa.ru.evil.test/hackathon",
            "https://mcp.yookassa.ru@evil.test/",
            "https://mcp.yookassa.ru/hackathon?x=1",
            "https://mcp.yookassa.ru/other-path",
        ):
            with self.subTest(url=url), self.assertRaises(MCPError):
                YooKassaMCP(url, SECRET)
        with patch("paydesk.yookassa.httpx.AsyncClient", side_effect=AssertionError):
            with self.assertRaisesRegex(MCPError, "идентификатор"):
                self.adapter.get_payment("../payment")


if __name__ == "__main__":
    unittest.main()
