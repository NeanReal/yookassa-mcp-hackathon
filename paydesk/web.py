"""Local and public-demo support desk service. Read-only MCP diagnostics; no financial writes."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .model import DEFAULT_GIGACHAT_MODEL, DEFAULT_GIGACHAT_SCOPE, GigaChatPlanner, OpenAIPlanner
from .service import DemoMCP, Desk, import_orders

ROOT = Path(__file__).resolve().parent.parent
_HOST_TOKEN = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-*:")


class _RequestSafeguardsMiddleware:
    """ASGI middleware enforcing POST media-type, streamed body limits, and security headers."""

    _SECURITY_HEADERS = (
        (b"cache-control", b"no-store"),
        (b"x-content-type-options", b"nosniff"),
        (b"referrer-policy", b"no-referrer"),
        (b"x-frame-options", b"DENY"),
    )

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", ()))
                existing = {k.lower() for k, _ in headers}
                for key, val in self._SECURITY_HEADERS:
                    if key not in existing:
                        headers.append((key, val))
                message = {**message, "headers": headers}
            await send(message)

        if scope["method"] == "POST":
            max_body = 1_600_000 if scope["path"] == "/api/orders/import" else 13_000
            raw_headers = {k.lower(): v for k, v in scope.get("headers", ())}
            if b"content-length" in raw_headers:
                try:
                    length = int(raw_headers[b"content-length"].decode("latin-1").strip())
                    if length < 0:
                        raise ValueError
                except ValueError:
                    res = JSONResponse({"error": "Некорректный запрос."}, status_code=400)
                    await res(scope, receive, send_with_headers)
                    return
                if length > max_body:
                    res = JSONResponse({"error": "Запрос слишком большой."}, status_code=413)
                    await res(scope, receive, send_with_headers)
                    return

            media_type = raw_headers.get(b"content-type", b"").decode("latin-1").split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                res = JSONResponse({"error": "Ожидается JSON."}, status_code=415)
                await res(scope, receive, send_with_headers)
                return

            chunks: list[bytes] = []
            seen_bytes = 0
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                if message["type"] == "http.request":
                    chunk = message.get("body", b"")
                    seen_bytes += len(chunk)
                    if seen_bytes > max_body:
                        res = JSONResponse({"error": "Запрос слишком большой."}, status_code=413)
                        await res(scope, receive, send_with_headers)
                        return
                    if chunk:
                        chunks.append(chunk)
                    if not message.get("more_body", False):
                        break

            body = b"".join(chunks)
            replayed = False

            async def replay_receive():
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await self.app(scope, replay_receive, send_with_headers)
            return

        await self.app(scope, receive, send_with_headers)


def _parse_allowed_hosts(mode: str, *, public_demo: bool = False, in_process_test: bool) -> list[str]:
    raw = os.getenv("PAYDESK_ALLOWED_HOSTS", "").strip()
    if raw:
        hosts = [h.strip() for h in raw.split(",") if h.strip()]
        if not hosts or any(any(ch not in _HOST_TOKEN for ch in h) for h in hosts):
            raise ValueError("Некорректный формат PAYDESK_ALLOWED_HOSTS.")
        if mode == "sandbox" and "*" in hosts:
            raise ValueError("Для режима sandbox запрещён шаблон '*': укажите доверенные хосты явно.")
    elif public_demo and mode == "demo":
        hosts = ["*"]
    else:
        hosts = ["127.0.0.1", "localhost", "::1", "[::1]"]
    if in_process_test and "testserver" not in hosts and "*" not in hosts:
        hosts.append("testserver")
    return hosts


def from_environment() -> Desk:
    mode = os.getenv("PAYDESK_MODE", "demo")
    if mode not in {"demo", "sandbox"}:
        raise ValueError("Доступны только режимы demo и sandbox.")
    public_demo = os.getenv("PAYDESK_PUBLIC_DEMO", "").strip().lower() in {"true", "1", "yes"}
    if public_demo and mode != "demo":
        raise ValueError("PAYDESK_PUBLIC_DEMO разрешён только в режиме demo без платёжного токена.")
    path = Path(os.getenv("PAYDESK_ORDERS") or str(ROOT / "examples/orders.csv"))
    compose_flag = os.getenv("LLM_COMPOSE_DRAFT", "true").strip().lower() not in {"false", "0", "no"}
    gigachat_key = os.getenv("GIGACHAT_AUTH_KEY", "").strip()
    base, model = os.getenv("LLM_BASE_URL", "").strip(), os.getenv("LLM_MODEL", "").strip()
    if gigachat_key:
        raw_verify = os.getenv("GIGACHAT_VERIFY_SSL", "").strip().lower()
        verify_ssl = True if raw_verify in {"true", "1", "yes"} else (False if raw_verify in {"false", "0", "no"} else None)
        planner = GigaChatPlanner(
            gigachat_key,
            os.getenv("GIGACHAT_MODEL", "").strip() or DEFAULT_GIGACHAT_MODEL,
            scope=os.getenv("GIGACHAT_SCOPE", "").strip() or DEFAULT_GIGACHAT_SCOPE,
            base_url=os.getenv("GIGACHAT_BASE_URL", "").strip() or "https://api.giga.chat/v1",
            auth_url=os.getenv("GIGACHAT_AUTH_URL", "").strip() or "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
            ca_bundle=os.getenv("GIGACHAT_CA_BUNDLE", "").strip() or None,
            verify_ssl=verify_ssl,
            compose_enabled=compose_flag,
        )
    else:
        if bool(base) != bool(model):
            raise ValueError("LLM_BASE_URL и LLM_MODEL задаются вместе.")
        planner = (
            OpenAIPlanner(base, model, os.getenv("LLM_API_KEY", ""), compose_enabled=compose_flag)
            if base and model
            else None
        )
    if mode == "sandbox":
        from .yookassa import DEFAULT_MCP_URL, YooKassaMCP

        if os.getenv("YOOKASSA_TEST_SHOP_CONFIRMED", "").lower() != "true":
            raise ValueError("Нужно явно подтвердить, что MCP-токен выдан для тестового магазина.")
        token = os.getenv("YOOKASSA_MCP_TOKEN")
        if not token or not planner or not os.getenv("PAYDESK_ORDERS"):
            raise ValueError("Для sandbox нужны токен MCP, настроенная LLM и отдельный CSV тестовых заказов.")
        mcp_url = os.getenv("YOOKASSA_MCP_URL") or DEFAULT_MCP_URL
        mcp = YooKassaMCP(mcp_url, token, proxy=os.getenv("YOOKASSA_MCP_PROXY"))
    else:
        mcp = DemoMCP()
    initial_orders = {} if (mode == "sandbox" and not path.exists()) else import_orders(path)
    return Desk(initial_orders, mcp, planner, mode, path if mode == "sandbox" else None)


class Query(BaseModel):
    order_id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=3, max_length=800)


class OrderImport(BaseModel):
    csv_text: str = Field(min_length=1, max_length=262_144)
    apply: bool = False


def create_app(desk: Desk | None = None, store_name: str | None = None) -> FastAPI:
    in_process_test = desk is not None
    desk = desk or from_environment()
    public_demo = os.getenv("PAYDESK_PUBLIC_DEMO", "").strip().lower() in {"true", "1", "yes"}
    if public_demo and desk.mode != "demo":
        raise ValueError("PAYDESK_PUBLIC_DEMO разрешён только в режиме demo.")

    app = FastAPI(title="Платёжный разбор", docs_url=None, redoc_url=None, openapi_url=None)
    allowed_hosts = _parse_allowed_hosts(desk.mode, public_demo=public_demo, in_process_test=in_process_test)
    app.add_middleware(_RequestSafeguardsMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    name = store_name or os.getenv("PAYDESK_STORE_NAME", "Тестовый магазин")

    @app.exception_handler(RequestValidationError)
    def invalid_data(request: Request, exc: RequestValidationError):
        return JSONResponse({"error": "Некорректные данные запроса."}, status_code=422)

    @app.get("/")
    def index():
        return FileResponse(ROOT / "paydesk/static/index.html")

    @app.get("/api/config")
    def config():
        orders = desk.snapshot_orders()
        mcp_endpoint = getattr(desk.mcp, "url", None) if desk.mode == "sandbox" else None
        return {
            "store_name": name,
            "mode": desk.mode,
            "public_demo": public_demo,
            "order_count": len(orders),
            "model": desk.planner.model if desk.planner else None,
            "mcp_url": mcp_endpoint,
            "orders": list(orders)[:10] if desk.mode == "demo" else [],
        }

    @app.get("/api/orders/template")
    def order_template(extended: bool = False):
        if extended:
            header = "order_id,payment_id,invoice_id,order_status,order_amount\n"
            filename = "orders-extended-template.csv"
        else:
            header = "order_id,payment_id\n"
            filename = "orders-template.csv"
        return PlainTextResponse(
            header,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/api/orders/import")
    def import_mapping(payload: OrderImport):
        if public_demo and payload.apply:
            return JSONResponse(
                {
                    "error": "В публичном демо-стенде замена общей таблицы отключена, чтобы сохранить сценарии для всех участников. Предпроверка CSV доступна."
                },
                status_code=403,
            )
        try:
            count = desk.update_orders(payload.csv_text, apply=payload.apply)
        except (ValueError, UnicodeError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except OSError:
            return JSONResponse({"error": "Не удалось записать CSV. Предыдущий список сохранён."}, status_code=503)
        return {"order_count": count, "applied": payload.apply}

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": desk.mode}

    @app.post("/api/analyze")
    def analyze(query: Query):
        return desk.analyze(query.order_id, query.question)

    return app
