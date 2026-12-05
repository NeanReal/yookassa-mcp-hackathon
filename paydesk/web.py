"""Local and public-demo support desk service. Read-only MCP diagnostics; no financial writes."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .model import OpenAIPlanner
from .service import DemoMCP, Desk, import_orders

ROOT = Path(__file__).resolve().parent.parent
_HOST_TOKEN = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-*:")


def _parse_allowed_hosts(mode: str, *, in_process_test: bool) -> list[str]:
    raw = os.getenv("PAYDESK_ALLOWED_HOSTS", "").strip()
    if raw:
        hosts = [h.strip() for h in raw.split(",") if h.strip()]
        if not hosts or any(any(ch not in _HOST_TOKEN for ch in h) for h in hosts):
            raise ValueError("Некорректный формат PAYDESK_ALLOWED_HOSTS.")
        if mode == "sandbox" and "*" in hosts:
            raise ValueError("Для режима sandbox запрещён шаблон '*': укажите доверенные хосты явно.")
    else:
        hosts = ["127.0.0.1", "localhost"]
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
    base, model = os.getenv("LLM_BASE_URL"), os.getenv("LLM_MODEL")
    if bool(base) != bool(model):
        raise ValueError("LLM_BASE_URL и LLM_MODEL задаются вместе.")
    compose_flag = os.getenv("LLM_COMPOSE_DRAFT", "true").strip().lower() not in {"false", "0", "no"}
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
    return Desk(import_orders(path), mcp, planner, mode, path if mode == "sandbox" else None)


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
    allowed_hosts = _parse_allowed_hosts(desk.mode, in_process_test=in_process_test)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    name = store_name or os.getenv("PAYDESK_STORE_NAME", "Тестовый магазин")

    @app.middleware("http")
    async def safeguards(request: Request, call_next):
        if request.method == "POST":
            try:
                max_body = 1_600_000 if request.url.path == "/api/orders/import" else 13_000
                if int(request.headers.get("content-length", "0")) > max_body:
                    return JSONResponse({"error": "Запрос слишком большой."}, status_code=413)
            except ValueError:
                return JSONResponse({"error": "Некорректный запрос."}, status_code=400)
            if request.headers.get("content-type", "").split(";")[0] != "application/json":
                return JSONResponse({"error": "Ожидается JSON."}, status_code=415)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response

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
