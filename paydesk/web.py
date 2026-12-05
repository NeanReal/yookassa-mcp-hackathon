"""Local support desk service. No financial write operations."""
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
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
    return Desk(import_orders(path), mcp, planner, mode)


class Query(BaseModel):
    order_id: str = Field(min_length=1,max_length=64)
    question: str = Field(min_length=3,max_length=800)


def create_app(desk=None, store_name=None):
    desk = desk or from_environment()
    app = FastAPI(title="Платёжный разбор", docs_url=None, redoc_url=None, openapi_url=None)
    name = store_name or os.getenv("PAYDESK_STORE_NAME","Тестовый магазин")

    @app.middleware("http")
    async def safeguards(request: Request, call_next):
        if request.method == "POST":
            try:
                if int(request.headers.get("content-length","0")) > 13000:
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

    @app.get("/")
    def index():
        return FileResponse(ROOT / "paydesk/static/index.html")

    @app.get("/api/config")
    def config():
        return {"store_name":name, "mode":desk.mode,
                "model":desk.planner.model if desk.planner else None,
                "orders":list(desk.orders) if desk.mode=="demo" else []}

    @app.get("/health")
    def health():
        return {"status":"ok","mode":desk.mode}

    @app.post("/api/analyze")
    def analyze(query: Query):
        return desk.analyze(query.order_id,query.question)

    return app
