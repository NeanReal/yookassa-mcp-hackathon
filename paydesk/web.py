"""Local support desk service. No financial write operations."""
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field

from .model import OpenAIPlanner
from .service import Desk, DemoMCP, import_orders

ROOT = Path(__file__).resolve().parent.parent


def from_environment():
    mode = os.getenv("PAYDESK_MODE", "demo")
    if mode not in {"demo","sandbox"}:
        raise ValueError("Доступны только demo и sandbox.")
    path = Path(os.getenv("PAYDESK_ORDERS", str(ROOT / "examples/orders.csv")))
    base, model = os.getenv("LLM_BASE_URL"), os.getenv("LLM_MODEL")
    if bool(base) != bool(model):
        raise ValueError("LLM_BASE_URL и LLM_MODEL задаются вместе.")
    planner = OpenAIPlanner(base, model, os.getenv("LLM_API_KEY","")) if base and model else None
    if mode == "sandbox":
        from .yookassa import YooKassaMCP
        if os.getenv("YOOKASSA_TEST_SHOP_CONFIRMED","").lower() != "true":
            raise ValueError("Нужно явно подтвердить, что MCP-токен выдан для тестового магазина.")
        token = os.getenv("YOOKASSA_MCP_TOKEN")
        if not token or not planner or not os.getenv("PAYDESK_ORDERS"):
            raise ValueError("Для sandbox нужны токен, LLM и отдельный CSV тестовых операций.")
        mcp = YooKassaMCP("https://mcp.yookassa.ru", token, proxy=os.getenv("YOOKASSA_MCP_PROXY"))
    else:
        mcp = DemoMCP()
    return Desk(import_orders(path), mcp, planner, mode, path if mode == "sandbox" else None)


class Query(BaseModel):
    order_id: str = Field(min_length=1,max_length=64)
    question: str = Field(min_length=3,max_length=800)


class OrderImport(BaseModel):
    csv_text: str = Field(min_length=1,max_length=262_144)
    apply: bool = False


def create_app(desk=None, store_name=None):
    in_process_test = desk is not None
    desk = desk or from_environment()
    app = FastAPI(title="Платёжный разбор", docs_url=None, redoc_url=None, openapi_url=None)
    allowed_hosts = ["127.0.0.1", "localhost"]
    if in_process_test:
        allowed_hosts.append("testserver")
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    name = store_name or os.getenv("PAYDESK_STORE_NAME","Тестовый магазин")

    @app.middleware("http")
    async def safeguards(request: Request, call_next):
        if request.method == "POST":
            try:
                max_body = 1_600_000 if request.url.path == "/api/orders/import" else 13000
                if int(request.headers.get("content-length","0")) > max_body:
                    return JSONResponse({"error":"Запрос слишком большой."}, status_code=413)
            except ValueError:
                return JSONResponse({"error":"Некорректный запрос."},status_code=400)
            if not request.headers.get("content-type","").split(";")[0] == "application/json":
                return JSONResponse({"error":"Ожидается JSON."},status_code=415)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(RequestValidationError)
    def invalid_data(request: Request, exc: RequestValidationError):
        return JSONResponse({"error":"Некорректные данные запроса."},status_code=422)

    @app.get("/")
    def index():
        return FileResponse(ROOT / "paydesk/static/index.html")

    @app.get("/api/config")
    def config():
        orders = desk.snapshot_orders()
        return {"store_name":name, "mode":desk.mode, "order_count":len(orders),
                "model":desk.planner.model if desk.planner else None,
                "orders":list(orders)[:10] if desk.mode=="demo" else []}

    @app.get("/api/orders/template")
    def order_template():
        return PlainTextResponse("order_id,payment_id\n",
                                 headers={"Content-Disposition":'attachment; filename="orders-template.csv"'})

    @app.post("/api/orders/import")
    def import_mapping(payload: OrderImport):
        try:
            count = desk.update_orders(payload.csv_text, apply=payload.apply)
        except (ValueError, UnicodeError) as exc:
            return JSONResponse({"error":str(exc)},status_code=422)
        except OSError:
            return JSONResponse({"error":"Не удалось записать CSV. Предыдущий список сохранён."},status_code=503)
        return {"order_count":count,"applied":payload.apply}

    @app.get("/health")
    def health():
        return {"status":"ok","mode":desk.mode}

    @app.post("/api/analyze")
    def analyze(query: Query):
        return desk.analyze(query.order_id,query.question)

    return app
