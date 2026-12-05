"""Read-only YooKassa adapter using MCP Streamable HTTP."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import json
import queue
import re
import threading
from typing import TypeVar
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

HACKATHON_MCP_URL = "https://mcp.yookassa.ru/hackathon"
PRODUCTION_MCP_URL = "https://mcp.yookassa.ru"
DEFAULT_MCP_URL = HACKATHON_MCP_URL

PAYMENT_TOOL = "get_payment"
PAYMENTS_LIST_TOOLS = ("get_payments", "get_payments_list")
REFUNDS_TOOLS = ("get_refunds", "get_refunds_list")
RECEIPTS_TOOL = "get_receipts"
INVOICE_TOOL = "get_invoice"
_READ_TOOLS = frozenset((PAYMENT_TOOL, *PAYMENTS_LIST_TOOLS, *REFUNDS_TOOLS, RECEIPTS_TOOL, INVOICE_TOOL))
_WRITE_TOOLS = frozenset(("create_payment", "create_invoice", "create_refund"))

_PAYMENT_STATUSES = frozenset({"pending", "waiting_for_capture", "succeeded", "canceled"})
_REFUND_STATUSES = frozenset({"pending", "succeeded", "canceled"})
_RECEIPT_STATUSES = frozenset({"pending", "succeeded", "canceled"})
_RECEIPT_TYPES = frozenset({"payment", "refund"})
_INVOICE_STATUSES = frozenset({"pending", "succeeded", "canceled"})

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_VALUE = re.compile(r"[0-9]{1,14}(?:\.[0-9]{1,2})?\Z")
_CURRENCY = re.compile(r"[A-Z]{3}\Z")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.+-]{6,32}Z?\Z")
_SAFE_CODE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
T = TypeVar("T")


class MCPError(RuntimeError):
    """An unavailable or untrustworthy payment evidence source."""


def normalize_mcp_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except (TypeError, ValueError):
        raise MCPError("Разрешён только официальный адрес MCP ЮKassa.") from None
    normalized_path = parts.path.rstrip("/")
    trusted = (
        parts.scheme == "https"
        and parts.hostname == "mcp.yookassa.ru"
        and parts.port in (None, 443)
        and normalized_path in ("", "/hackathon")
        and not (parts.username or parts.password or parts.query or parts.fragment)
    )
    if not trusted:
        raise MCPError("Разрешён только официальный адрес MCP ЮKassa.")
    return HACKATHON_MCP_URL if normalized_path == "/hackathon" else PRODUCTION_MCP_URL


class _ScopedRunner:
    """Dedicated background event loop holding a single MCP ClientSession for one case."""

    def __init__(self, adapter: YooKassaMCP):
        self._adapter = adapter
        self._loop: asyncio.AbstractEventLoop | None = None
        self._session: ClientSession | None = None
        self._tools: tuple[str, ...] | None = None
        self._ready: queue.Queue[BaseException | None] = queue.Queue(maxsize=1)
        self._stop_event: asyncio.Event | None = None
        self._thread = threading.Thread(target=self._main, daemon=True)

    def start(self) -> None:
        self._thread.start()
        err = self._ready.get(timeout=24)
        if err is not None:
            self._thread.join(timeout=2)
            if isinstance(err, MCPError):
                raise err
            if isinstance(err, Exception):
                raise _public_error(err) from None
            raise MCPError("Не удалось открыть сессию MCP ЮKassa.")

    def execute(self, task: Callable[[ClientSession, tuple[str, ...] | None], Awaitable[T]]) -> T:
        assert self._loop is not None and self._session is not None
        future = asyncio.run_coroutine_threadsafe(self._wrap(task), self._loop)
        try:
            return future.result(timeout=18)
        except MCPError:
            raise
        except Exception as exc:
            raise _public_error(exc) from None

    async def _wrap(self, task: Callable[[ClientSession, tuple[str, ...] | None], Awaitable[T]]) -> T:
        assert self._session is not None
        if self._tools is None:
            self._tools = await self._adapter._discover(self._session)
        return await task(self._session, self._tools)

    def close(self) -> None:
        if self._loop is not None and self._stop_event is not None:
            self._loop.call_soon_threadsafe(self._stop_event.set)
        self._thread.join(timeout=5)

    def _main(self) -> None:
        try:
            asyncio.run(self._hold_session())
        except BaseException as exc:
            try:
                self._ready.put_nowait(exc)
            except queue.Full:
                pass

    async def _hold_session(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {self._adapter._token}"},
            follow_redirects=False,
            trust_env=False,
            **({"proxy": self._adapter._proxy} if self._adapter._proxy else {}),
            timeout=httpx.Timeout(8.0, connect=5.0),
        ) as http_client:
            async with streamable_http_client(self._adapter._url, http_client=http_client) as (read, write, _):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=8)) as session:
                    await session.initialize()
                    self._session = session
                    self._ready.put_nowait(None)
                    await self._stop_event.wait()


class YooKassaMCP:
    """Read-only MCP client for a verified YooKassa test store.

    Financial write operations (`create_payment`, `create_invoice`, `create_refund`)
    are blocked by construction and never enter the tool allowlist.
    """

    def __init__(self, url: str = DEFAULT_MCP_URL, token: str = "", *, proxy: str | None = None):
        self._url = normalize_mcp_url(url)
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,4096}", token):
            raise MCPError("Укажите корректный токен MCP тестового магазина ЮKassa.")
        if proxy:
            try:
                proxy_parts = urlsplit(proxy)
                if proxy_parts.scheme not in {"http", "https"} or not proxy_parts.hostname:
                    raise ValueError
            except ValueError:
                raise MCPError("Укажите корректный адрес доверенного HTTP(S)-прокси.") from None
        self._token = token
        self._proxy = proxy
        self._local = threading.local()

    @property
    def url(self) -> str:
        return self._url

    @contextmanager
    def session_scope(self) -> Iterator[None]:
        """Reuse one MCP session across multiple read tool calls in the current thread."""
        if getattr(self._local, "runner", None) is not None:
            yield
            return
        runner: _ScopedRunner | None = None
        try:
            yield
        finally:
            active = getattr(self._local, "runner", None)
            self._local.runner = None
            if active is not None:
                active.close()

    def _ensure_scoped_runner(self) -> _ScopedRunner | None:
        if not getattr(self._local, "scope_enabled", False):
            return None
        runner: _ScopedRunner | None = getattr(self._local, "runner", None)
        if runner is None:
            runner = _ScopedRunner(self)
            runner.start()
            self._local.runner = runner
        return runner

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Lazy single-session scope: opens MCP connection only on the first tool call."""
        if getattr(self._local, "scope_enabled", False):
            yield
            return
        self._local.scope_enabled = True
        self._local.runner = None
        try:
            yield
        finally:
            runner: _ScopedRunner | None = getattr(self._local, "runner", None)
            self._local.runner = None
            self._local.scope_enabled = False
            if runner is not None:
                runner.close()

    def discover(self) -> tuple[str, ...]:
        """Verify and return the intersection of server tools and the read-only allowlist."""
        return self._run(lambda session, tools: self._return_tools(session, tools))

    async def _return_tools(self, session: ClientSession, tools: tuple[str, ...] | None) -> tuple[str, ...]:
        return tools if tools is not None else await self._discover(session)

    def get_payment(self, payment_id: str) -> dict:
        payment_id = _identifier(payment_id)
        return self._run(lambda session, tools: self._get_payment(session, payment_id, tools))

    def list_payments(
        self,
        *,
        created_at_gte: str,
        created_at_lte: str,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        if not isinstance(created_at_gte, str) or not _TIMESTAMP.fullmatch(created_at_gte):
            raise MCPError("Некорректная начальная дата фильтра платежей.")
        if not isinstance(created_at_lte, str) or not _TIMESTAMP.fullmatch(created_at_lte):
            raise MCPError("Некорректная конечная дата фильтра платежей.")
        if status is not None and status not in _PAYMENT_STATUSES:
            raise MCPError("Некорректный фильтр статуса платежей.")
        if not isinstance(limit, int) or not (1 <= limit <= 100):
            raise MCPError("Некорректный лимит выборки платежей.")
        return self._run(
            lambda session, tools: self._list_payments(
                session,
                created_at_gte=created_at_gte,
                created_at_lte=created_at_lte,
                status=status,
                limit=limit,
                tools=tools,
            )
        )

    def list_refunds(self, payment_id: str) -> list[dict]:
        payment_id = _identifier(payment_id)
        return self._run(lambda session, tools: self._list_refunds(session, payment_id, tools))

    def list_receipts(self, *, payment_id: str | None = None, refund_id: str | None = None) -> list[dict]:
        if bool(payment_id) == bool(refund_id):
            raise MCPError("Для запроса чеков укажите ровно один идентификатор: платежа или возврата.")
        target_payment = _identifier(payment_id) if payment_id else None
        target_refund = _identifier(refund_id) if refund_id else None
        return self._run(
            lambda session, tools: self._list_receipts(
                session, payment_id=target_payment, refund_id=target_refund, tools=tools
            )
        )

    def get_invoice(self, invoice_id: str) -> dict:
        invoice_id = _identifier(invoice_id)
        return self._run(lambda session, tools: self._get_invoice(session, invoice_id, tools))

    async def _get_payment(
        self, session: ClientSession, payment_id: str, tools: tuple[str, ...] | None = None
    ) -> dict:
        available = tools if tools is not None else await self._discover(session)
        if PAYMENT_TOOL not in available:
            raise MCPError("Инструмент чтения платежа недоступен в MCP ЮKassa.")
        data = await self._call(session, PAYMENT_TOOL, {"id": payment_id})
        if data.get("id") != payment_id:
            raise MCPError("MCP вернул другой идентификатор платежа.")
        normalized = _normalize(data, _PAYMENT_STATUSES)
        details = data.get("cancellation_details")
        if isinstance(details, dict):
            reason = details.get("reason")
            if isinstance(reason, str) and _SAFE_CODE.fullmatch(reason):
                normalized["cancellation_reason"] = reason
        return normalized

    async def _list_payments(
        self,
        session: ClientSession,
        *,
        created_at_gte: str,
        created_at_lte: str,
        status: str | None,
        limit: int,
        tools: tuple[str, ...] | None = None,
    ) -> list[dict]:
        names = tools if tools is not None else await self._discover(session)
        tool = next((name for name in PAYMENTS_LIST_TOOLS if name in names), None)
        if not tool:
            raise MCPError("Инструмент чтения списка платежей недоступен в MCP ЮKassa.")
        base_args: dict = {
            "created_at_gte": created_at_gte,
            "created_at_lte": created_at_lte,
            "limit": limit,
        }
        if status is not None:
            base_args["status"] = status
        args = dict(base_args)
        payments: list[dict] = []
        seen_cursors: set[str] = set()
        seen_ids: set[str] = set()
        for _ in range(5):
            data = await self._call(session, tool, args)
            rows = data.get("items")
            if not isinstance(rows, list) or len(rows) > 100:
                raise MCPError("Некорректный список платежей MCP.")
            for row in rows:
                if not isinstance(row, dict):
                    raise MCPError("Некорректная запись платежа MCP.")
                item = _normalize(row, _PAYMENT_STATUSES)
                if item["id"] in seen_ids:
                    raise MCPError("MCP вернул повторяющиеся платежи.")
                seen_ids.add(item["id"])
                payments.append(item)
            cursor = data.get("next_cursor")
            if cursor in (None, ""):
                return payments
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= 4096 or cursor in seen_cursors:
                raise MCPError("MCP вернул некорректный указатель страницы платежей.")
            seen_cursors.add(cursor)
            args = {**base_args, "cursor": cursor}
        return payments

    async def _get_invoice(
        self, session: ClientSession, invoice_id: str, tools: tuple[str, ...] | None = None
    ) -> dict:
        available = tools if tools is not None else await self._discover(session)
        if INVOICE_TOOL not in available:
            raise MCPError("Инструмент чтения счёта недоступен в MCP ЮKassa.")
        data = await self._call(session, INVOICE_TOOL, {"id": invoice_id})
        if data.get("id") != invoice_id:
            raise MCPError("MCP вернул другой идентификатор счёта.")
        if "test" in data and data["test"] is not True:
            raise MCPError("Операция не подтверждена как тестовая.")
        status = data.get("status")
        if not isinstance(status, str) or status not in _INVOICE_STATUSES:
            raise MCPError("Неизвестный статус счёта MCP.")
        out: dict = {"id": invoice_id, "status": status}
        if isinstance(data.get("amount"), dict):
            out["amount"] = _normalize_amount(data["amount"])
        elif isinstance(data.get("cart"), list) and data["cart"]:
            out["amount"] = _sum_invoice_cart(data["cart"])
        payment_details = data.get("payment_details")
        if isinstance(payment_details, dict) and payment_details.get("id"):
            out["payment_id"] = _identifier(payment_details["id"])
        created_at = data.get("created_at")
        if isinstance(created_at, str) and _TIMESTAMP.fullmatch(created_at):
            out["created_at"] = created_at
        expires_at = data.get("expires_at")
        if isinstance(expires_at, str) and _TIMESTAMP.fullmatch(expires_at):
            out["expires_at"] = expires_at
        return out

    async def _list_refunds(
        self, session: ClientSession, payment_id: str, tools: tuple[str, ...] | None = None
    ) -> list[dict]:
        names = tools if tools is not None else await self._discover(session)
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
            args = {"payment_id": payment_id, "limit": 100, "cursor": cursor}
        raise MCPError("Не удалось получить все страницы возвратов.")

    async def _list_receipts(
        self,
        session: ClientSession,
        *,
        payment_id: str | None = None,
        refund_id: str | None = None,
        tools: tuple[str, ...] | None = None,
    ) -> list[dict]:
        names = tools if tools is not None else await self._discover(session)
        if RECEIPTS_TOOL not in names:
            raise MCPError("Инструмент чтения чеков недоступен в MCP ЮKassa.")
        filter_key = "payment_id" if payment_id else "refund_id"
        filter_value = payment_id or refund_id
        base_args: dict = {filter_key: filter_value, "limit": 100}
        args = dict(base_args)
        receipts: list[dict] = []
        seen_cursors: set[str] = set()
        seen_ids: set[str] = set()
        for _ in range(10):
            data = await self._call(session, RECEIPTS_TOOL, args)
            rows = data.get("items")
            if not isinstance(rows, list) or len(rows) > 100:
                raise MCPError("Некорректный список чеков MCP.")
            for row in rows:
                if not isinstance(row, dict):
                    raise MCPError("Некорректная запись чека MCP.")
                if payment_id and row.get("payment_id") not in (None, payment_id):
                    raise MCPError("MCP вернул чек другого платежа.")
                if refund_id and row.get("refund_id") != refund_id:
                    raise MCPError("MCP вернул чек другого возврата.")
                item = _normalize_receipt(row, payment_id=payment_id, refund_id=refund_id)
                if item["id"] in seen_ids:
                    raise MCPError("MCP вернул повторяющиеся чеки.")
                seen_ids.add(item["id"])
                receipts.append(item)
            cursor = data.get("next_cursor")
            if cursor in (None, ""):
                return receipts
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= 4096 or cursor in seen_cursors:
                raise MCPError("MCP вернул некорректный указатель страницы чеков.")
            seen_cursors.add(cursor)
            args = {**base_args, "cursor": cursor}
        raise MCPError("Не удалось получить все страницы чеков.")

    async def _discover(self, session: ClientSession) -> tuple[str, ...]:
        names: set[str] = set()
        cursor = None
        seen_cursors: set[str] = set()
        for _ in range(10):
            result = await session.list_tools(cursor=cursor)
            names.update(
                tool.name
                for tool in result.tools
                if tool.name in _READ_TOOLS and tool.name not in _WRITE_TOOLS
            )
            if names == _READ_TOOLS or not result.nextCursor:
                return tuple(sorted(names))
            cursor = result.nextCursor
            if cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
        raise MCPError("Не удалось получить список инструментов MCP.")

    async def _call(self, session: ClientSession, name: str, arguments: dict) -> dict:
        if name not in _READ_TOOLS or name in _WRITE_TOOLS:
            raise MCPError("Операция MCP не разрешена.")
        result = await session.call_tool(name, arguments=arguments)
        if result.isError:
            raise MCPError("ЮKassa не смогла прочитать данные операции.")
        return _decode_result(result)

    def _run(self, task: Callable[[ClientSession, tuple[str, ...] | None], Awaitable[T]]) -> T:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise MCPError("Синхронный адаптер MCP должен вызываться из рабочего потока.")
        scoped = self._ensure_scoped_runner()
        if scoped is not None:
            return scoped.execute(task)
        try:
            return asyncio.run(self._session(task))
        except MCPError:
            raise
        except Exception as exc:
            # SDK task groups wrap failures; do not surface provider payloads or credentials.
            raise _public_error(exc) from None

    async def _session(self, task: Callable[[ClientSession, tuple[str, ...] | None], Awaitable[T]]) -> T:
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
                        return await task(session, None)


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


def _normalize_amount(amount: object) -> dict:
    if not isinstance(amount, dict):
        raise MCPError("Некорректная сумма операции MCP.")
    value, currency = amount.get("value"), amount.get("currency")
    if not isinstance(value, str) or not _VALUE.fullmatch(value):
        raise MCPError("Некорректная сумма операции MCP.")
    if not isinstance(currency, str) or not _CURRENCY.fullmatch(currency):
        raise MCPError("Некорректная валюта операции MCP.")
    return {"value": value, "currency": currency}


def _sum_invoice_cart(cart: list) -> dict:
    total = Decimal("0.00")
    currency = None
    for item in cart:
        if not isinstance(item, dict):
            raise MCPError("Некорректная позиция счёта MCP.")
        price_obj = item.get("discount_price") if isinstance(item.get("discount_price"), dict) else item.get("price")
        norm = _normalize_amount(price_obj)
        qty_raw = item.get("quantity", 1)
        try:
            qty = Decimal(str(qty_raw))
            unit = Decimal(norm["value"])
        except (InvalidOperation, ValueError):
            raise MCPError("Некорректное количество в счёте MCP.") from None
        if not qty.is_finite() or qty <= 0:
            raise MCPError("Некорректное количество в счёте MCP.")
        if currency is None:
            currency = norm["currency"]
        elif currency != norm["currency"]:
            raise MCPError("Разные валюты в позициях счёта MCP.")
        total += (unit * qty).quantize(Decimal("0.01"))
    if currency is None:
        raise MCPError("Пустой счёт MCP.")
    return {"value": format(total, ".2f"), "currency": currency}


def _normalize(item: dict, statuses: frozenset[str]) -> dict:
    if "test" in item and item["test"] is not True:
        raise MCPError("Операция не подтверждена как тестовая.")
    key = _identifier(item.get("id"))
    status = item.get("status")
    if not isinstance(status, str) or status not in statuses:
        raise MCPError("Неизвестный статус операции MCP.")
    out: dict = {
        "id": key,
        "status": status,
        "amount": _normalize_amount(item.get("amount")),
    }
    created_at = item.get("created_at")
    if isinstance(created_at, str) and _TIMESTAMP.fullmatch(created_at):
        out["created_at"] = created_at
    # Descriptions, customer contacts, payment links and payment instruments
    # are intentionally stripped before entering reconciliation or LLM context.
    return out


def _normalize_receipt(item: dict, *, payment_id: str | None = None, refund_id: str | None = None) -> dict:
    key = _identifier(item.get("id"))
    kind = item.get("type")
    if not isinstance(kind, str) or kind not in _RECEIPT_TYPES:
        raise MCPError("Неизвестный тип чека MCP.")
    status = item.get("status")
    if not isinstance(status, str) or status not in _RECEIPT_STATUSES:
        raise MCPError("Неизвестный статус чека MCP.")
    out: dict = {"id": key, "type": kind, "status": status}
    pid = item.get("payment_id") or payment_id
    if pid is not None:
        out["payment_id"] = _identifier(pid)
    rid = item.get("refund_id") or refund_id
    if rid is not None:
        out["refund_id"] = _identifier(rid)
    fdn = item.get("fiscal_document_number")
    if isinstance(fdn, str) and _SAFE_CODE.fullmatch(fdn):
        out["fiscal_document_number"] = fdn
    reg = item.get("registered_at")
    if isinstance(reg, str) and _TIMESTAMP.fullmatch(reg):
        out["registered_at"] = reg
    return out
