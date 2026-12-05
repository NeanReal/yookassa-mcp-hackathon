"""Read-only YooKassa adapter using MCP Streamable HTTP."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TypeVar
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

DEFAULT_MCP_URL = "https://mcp.yookassa.ru"
PAYMENT_TOOL = "get_payment"
REFUNDS_TOOLS = ("get_refunds_list", "get_refunds")
_READ_TOOLS = frozenset((PAYMENT_TOOL, *REFUNDS_TOOLS))
_PAYMENT_STATUSES = frozenset({"pending", "waiting_for_capture", "succeeded", "canceled"})
_REFUND_STATUSES = frozenset({"pending", "succeeded", "canceled"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_VALUE = re.compile(r"[0-9]{1,14}(?:\.[0-9]{1,2})?\Z")
_CURRENCY = re.compile(r"[A-Z]{3}\Z")
T = TypeVar("T")


class MCPError(RuntimeError):
    """An unavailable or untrustworthy payment evidence source."""


class YooKassaMCP:
    """Only for a token issued to the organizer's test store.

    The caller must enforce positive confirmation of the test store before
    construction: the documented MCP result does not guarantee a test flag.
    If the server supplies a flag, anything other than boolean true is rejected.
    """

    def __init__(self, url: str, token: str, *, proxy: str | None = None):
        try:
            parts = urlsplit(url)
            trusted = (
                parts.scheme == "https"
                and parts.hostname == "mcp.yookassa.ru"
                and parts.port in (None, 443)
                and parts.path in ("", "/")
                and not (parts.username or parts.password or parts.query or parts.fragment)
            )
        except (TypeError, ValueError):
            trusted = False
        if not trusted:
            raise MCPError("Разрешён только официальный адрес MCP ЮKassa.")
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,4096}", token):
            raise MCPError("Укажи токен MCP тестового магазина ЮKassa.")
        self._url = DEFAULT_MCP_URL
        if proxy:
            try:
                proxy_parts = urlsplit(proxy)
                if proxy_parts.scheme not in {"http", "https"} or not proxy_parts.hostname:
                    raise ValueError
            except ValueError:
                raise MCPError("Укажи корректный адрес доверенного HTTPS-прокси.") from None
        self._token = token
        self._proxy = proxy

    def discover(self) -> tuple[str, ...]:
        """Verify and return the intersection of server tools and the allowlist."""
        return self._run(self._discover)

    def get_payment(self, payment_id: str) -> dict:
        payment_id = _identifier(payment_id)
        return self._run(lambda session: self._get_payment(session, payment_id))

    def list_refunds(self, payment_id: str) -> list[dict]:
        payment_id = _identifier(payment_id)
        return self._run(lambda session: self._list_refunds(session, payment_id))

    async def _get_payment(self, session: ClientSession, payment_id: str) -> dict:
        await self._require_tool(session, PAYMENT_TOOL)
        data = await self._call(session, PAYMENT_TOOL, {"id": payment_id})
        if data.get("id") != payment_id:
            raise MCPError("MCP вернул другой идентификатор платежа.")
        return _normalize(data, _PAYMENT_STATUSES)

    async def _list_refunds(self, session: ClientSession, payment_id: str) -> list[dict]:
        names = await self._discover(session)
        tool = next((name for name in REFUNDS_TOOLS if name in names), None)
        if not tool:
            raise MCPError("Инструмент чтения возвратов недоступен в MCP ЮKassa.")
        args: dict = {"payment_id": payment_id, "limit": 100}
        refunds: list[dict] = []
        seen_cursors: set[str] = set()
        seen_ids: set[str] = set()
        for _ in range(10):
            data = await self._call(session, tool, args)
            rows = data.get("items")
            if not isinstance(rows, list) or len(rows) > 100:
                raise MCPError("Некорректный список возвратов MCP.")
            for row in rows:
                if not isinstance(row, dict) or row.get("payment_id") != payment_id:
                    raise MCPError("MCP вернул возврат другого платежа.")
                item = _normalize(row, _REFUND_STATUSES)
                if item["id"] in seen_ids:
                    raise MCPError("MCP вернул повторяющиеся возвраты.")
                seen_ids.add(item["id"])
                refunds.append({**item, "payment_id": payment_id})
            cursor = data.get("next_cursor")
            if cursor in (None, ""):
                return refunds
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= 4096 or cursor in seen_cursors:
                raise MCPError("MCP вернул некорректный указатель страницы.")
            seen_cursors.add(cursor)
            args = {**args, "next_cursor": cursor}
        raise MCPError("Не удалось получить все страницы возвратов.")

    async def _discover(self, session: ClientSession) -> tuple[str, ...]:
        names: set[str] = set()
        cursor = None
        seen_cursors: set[str] = set()
        for _ in range(10):
            result = await session.list_tools(cursor=cursor)
            names.update(tool.name for tool in result.tools if tool.name in _READ_TOOLS)
            if names == _READ_TOOLS or not result.nextCursor:
                return tuple(sorted(names))
            cursor = result.nextCursor
            if cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
        raise MCPError("Не удалось получить список инструментов MCP.")

    async def _require_tool(self, session: ClientSession, name: str) -> None:
        if name not in await self._discover(session):
            raise MCPError("Инструмент чтения недоступен в MCP ЮKassa.")

    async def _call(self, session: ClientSession, name: str, arguments: dict) -> dict:
        if name not in _READ_TOOLS:
            raise MCPError("Операция MCP не разрешена.")
        result = await session.call_tool(name, arguments=arguments)
        if result.isError:
            raise MCPError("ЮKassa не смогла прочитать данные операции.")
        return _decode_result(result)

    def _run(self, task: Callable[[ClientSession], Awaitable[T]]) -> T:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise MCPError("Синхронный адаптер MCP должен вызываться из рабочего потока.")
        try:
            return asyncio.run(self._session(task))
        except MCPError:
            raise
        except Exception as exc:
            # SDK task groups wrap failures; do not surface provider payloads or credentials.
            raise _public_error(exc) from None

    async def _session(self, task: Callable[[ClientSession], Awaitable[T]]) -> T:
        async with asyncio.timeout(22):
            async with httpx.AsyncClient(
                headers={"Authorization": f"Bearer {self._token}"},
                follow_redirects=False,
                trust_env=False,
                **({"proxy": self._proxy} if self._proxy else {}),
                timeout=httpx.Timeout(8.0, connect=5.0),
            ) as http_client:
                async with streamable_http_client(self._url, http_client=http_client) as (read, write, _):
                    async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=8)) as session:
                        await session.initialize()
                        return await task(session)


def _public_error(exc: Exception) -> MCPError:
    if isinstance(exc, ExceptionGroup):
        for inner in exc.exceptions:
            if isinstance(inner, MCPError):
                return inner
            if isinstance(inner, ExceptionGroup):
                result = _public_error(inner)
                if str(result) != "Не удалось связаться с MCP ЮKassa.":
                    return result
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403):
        return MCPError("MCP ЮKassa отклонил токен или доступ магазина.")
    return MCPError("Не удалось связаться с MCP ЮKassa.")


def _decode_result(result) -> dict:
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    blocks = getattr(result, "content", ())
    if len(blocks) == 1 and getattr(blocks[0], "type", None) == "text":
        try:
            value = json.loads(blocks[0].text)
        except (ValueError, RecursionError):
            value = None
        if isinstance(value, dict):
            return value
    raise MCPError("Некорректный ответ MCP ЮKassa.")


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise MCPError("Некорректный идентификатор операции.")
    return value


def _normalize(item: dict, statuses: frozenset[str]) -> dict:
    if "test" in item and item["test"] is not True:
        raise MCPError("Операция не подтверждена как тестовая.")
    key = _identifier(item.get("id"))
    status = item.get("status")
    if not isinstance(status, str) or status not in statuses:
        raise MCPError("Неизвестный статус операции MCP.")
    amount = item.get("amount")
    if not isinstance(amount, dict):
        raise MCPError("Некорректная сумма операции MCP.")
    value, currency = amount.get("value"), amount.get("currency")
    if not isinstance(value, str) or not _VALUE.fullmatch(value):
        raise MCPError("Некорректная сумма операции MCP.")
    if not isinstance(currency, str) or not _CURRENCY.fullmatch(currency):
        raise MCPError("Некорректная валюта операции MCP.")
    # Descriptions, user details, arbitrary URLs and payment methods do not
    # belong in the evidence supplied to the language model or other callers.
    return {"id": key, "status": status, "amount": {"value": value, "currency": currency}}
