"""Contract tests exercising the SDK HTTP transport with an in-process server."""

import json
import unittest
from unittest.mock import patch

import httpx

from paydesk.yookassa import DEFAULT_MCP_URL, MCPError, YooKassaMCP

PID = "2eb00000-000f-5000-9000-000000000001"
SECRET = "demo-token-only"
TOKENS = ("get_payment", "get_refunds_list", "create_payment")
MONEY = {"value": "450.00", "currency": "RUB"}
ASYNC_CLIENT = httpx.AsyncClient


def payment(**overrides):
    return {"id": PID, "status": "succeeded", "amount": MONEY, **overrides}


def refund(key, **overrides):
    return {
        "id": key, "status": "succeeded", "amount": MONEY, "payment_id": PID, **overrides
    }


class MockMCP:
    def __init__(self, tool_handler, tools=TOKENS):
        self.tool_handler = tool_handler
        self.tools = tools
        self.calls = []
        self.methods = []

    async def handle(self, request):
        assert request.url.host == "mcp.yookassa.ru"
        assert request.headers["authorization"] == "Bearer " + SECRET
        assert request.method == "POST"
        msg = json.loads(request.content)
        assert msg["jsonrpc"] == "2.0"
        method = msg["method"]
        self.methods.append(method)
        if method == "initialize":
            result = {"protocolVersion": msg["params"]["protocolVersion"],
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "yookassa-mock", "version": "1"}}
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

    def test_get_payment_uses_exact_tool_and_filters_unneeded_fields(self):
        mcp = MockMCP(lambda *_: structured(payment(
            test=True,
            description="caller-injected untrusted text",
            confirmation_url="https://example.test/secret",
            payment_method="personal",
        )))
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            self.assertEqual(self.adapter.get_payment(PID), payment())
        self.assertEqual(mcp.calls, [("get_payment", {"id": PID})])
        self.assertEqual(mcp.methods, ["initialize", "notifications/initialized", "tools/list", "tools/call"])

    def test_refunds_uses_documented_cursor_and_finds_second_page(self):
        def handler(tool, args):
            self.assertEqual(tool, "get_refunds_list")
            next_page = args.get("next_cursor")
            data = {"items": [refund("R2" if next_page else "R1")]}
            if not next_page:
                data["next_cursor"] = "page-2"
            return {"content": [{"type": "text", "text": json.dumps(data)}]}
        mcp = MockMCP(handler)
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            self.assertEqual(self.adapter.list_refunds(PID), [refund("R1"), refund("R2")])
        self.assertEqual(mcp.calls, [
            ("get_refunds_list", {"payment_id": PID, "limit": 100}),
            ("get_refunds_list", {"payment_id": PID, "limit": 100, "next_cursor": "page-2"}),
        ])
        self.assertEqual(mcp.methods.count("tools/list"), 1)

    def test_accepts_refund_alias_advertised_by_test_shop(self):
        mcp = MockMCP(lambda *_: structured({"items": [refund("R1")]}),
                      tools=("get_payment", "get_refunds", "create_payment"))
        with patch("paydesk.yookassa.httpx.AsyncClient", new=mcp.client):
            self.assertEqual(self.adapter.list_refunds(PID), [refund("R1")])
        self.assertEqual(mcp.calls, [("get_refunds", {"payment_id": PID, "limit": 100})])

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

    def test_no_write_tool_is_selected(self):
        mcp = MockMCP(lambda *_: self.fail("no calls expected"), tools=("create_payment",))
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
        for url in ("http://mcp.yookassa.ru", "https://mcp.yookassa.ru.evil.test",
                    "https://mcp.yookassa.ru@evil.test/", "https://mcp.yookassa.ru/?x=1"):
            with self.subTest(url=url), self.assertRaises(MCPError):
                YooKassaMCP(url, SECRET)
        with patch("paydesk.yookassa.httpx.AsyncClient", side_effect=AssertionError):
            with self.assertRaisesRegex(MCPError, "идентификатор"):
                self.adapter.get_payment("../payment")


if __name__ == "__main__":
    unittest.main()
