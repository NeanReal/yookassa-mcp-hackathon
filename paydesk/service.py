"""Import, bounded diagnostic plan, reconciliation and factual draft."""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import csv
import io
import os
import tempfile
from threading import RLock
import re
import uuid
from pathlib import Path

from .model import ModelError, fixture_plan

ORDER = re.compile(r"[\w.-]{1,64}\Z", re.UNICODE)
STATUSES = {
    "pending": "ожидает оплаты",
    "waiting_for_capture": "ожидает подтверждения",
    "succeeded": "успешен",
    "canceled": "отменён",
}
REFUND_STATES = {"pending", "succeeded", "canceled"}
CURRENCY = re.compile(r"[A-Z]{3}\Z")


MAX_IMPORT_BYTES = 262_144
MAX_ORDER_ROWS = 5_000


def import_orders(path: Path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        if path.stat().st_size > MAX_IMPORT_BYTES:
            raise ValueError("CSV должен быть не больше 256 КиБ.")
        return parse_orders(stream.read())


def parse_orders(text: str):
    if len(text.encode("utf-8")) > MAX_IMPORT_BYTES:
        raise ValueError("CSV должен быть не больше 256 КиБ.")
    stream = io.StringIO(text.lstrip("\ufeff"), newline="")
    start = stream.readline()
    stream.seek(0)
    separator = ";" if start.count(";") > start.count(",") else ","
    reader = csv.DictReader(stream, delimiter=separator, strict=True)
    orders = {}
    payments = set()
    try:
        fields = reader.fieldnames or []
        if len(fields) != 2 or set(fields) != {"order_id", "payment_id"}:
            raise ValueError("Нужны ровно два столбца: order_id и payment_id.")
        for i, row in enumerate(reader, 2):
            if len(orders) >= MAX_ORDER_ROWS:
                raise ValueError("В CSV может быть не более 5 000 заказов.")
            oid = (row["order_id"] or "").strip().upper()
            pid = (row["payment_id"] or "").strip()
            if None in row or not ORDER.fullmatch(oid) or oid in orders:
                raise ValueError(f"Недопустимый или повторный номер заказа: строка {i}.")
            try:
                pid = str(uuid.UUID(pid))
            except ValueError as exc:
                raise ValueError(f"Некорректный payment_id: строка {i}.") from exc
            if pid in payments:
                raise ValueError(f"Один платёж привязан к двум заказам: строка {i}.")
            orders[oid] = pid
            payments.add(pid)
    except csv.Error as exc:
        raise ValueError("Не удалось прочитать CSV. Проверьте разделители и кавычки.") from exc
    if not orders:
        raise ValueError("В CSV нет заказов.")
    return orders


def persist_orders(path: Path, orders: dict):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                         dir=path.parent, delete=False) as out:
            temporary = Path(out.name)
            writer = csv.writer(out)
            writer.writerow(("order_id","payment_id"))
            writer.writerows(orders.items())
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary,path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def money(raw):
    amount = raw["amount"]
    value = Decimal(str(amount["value"]))
    currency = amount["currency"]
    if not value.is_finite() or not (Decimal(0) <= value <= Decimal("1000000000")) or value.as_tuple().exponent < -2 or not CURRENCY.fullmatch(currency):
        raise ValueError("Некорректная сумма.")
    return format(value, ".2f"), currency


def flatten(raw, statuses):
    value, currency = money(raw)
    status = raw["status"]
    if status not in statuses:
        raise ValueError("Неизвестный статус.")
    return {"status": status, "amount": value, "currency": currency}


class DemoMCP:
    def get_payment(self, payment_id):
        available = {"11111111-1111-4111-8111-111111111111":"1290.00",
                     "22222222-2222-4222-8222-222222222222":"3000.00"}
        return {"id": payment_id, "status": "succeeded", "test": True,
                "amount": {"value": available[payment_id], "currency": "RUB"}}

    def list_refunds(self, payment_id):
        if not payment_id.startswith("22222222"):
            return []
        return [{"id": "33333333-3333-4333-8333-333333333333", "payment_id":payment_id,
                 "status":"succeeded","amount":{"value":"900.00","currency":"RUB"}}]


@dataclass
class Desk:
    orders: dict
    mcp: object
    planner: object | None
    mode: str
    orders_path: Path | None = None
    lock: RLock = field(default_factory=RLock, init=False, repr=False)

    def update_orders(self, text: str, *, apply: bool):
        parsed = parse_orders(text)
        if apply:
            with self.lock:
                if self.orders_path is not None:
                    persist_orders(self.orders_path, parsed)
                self.orders = parsed
        return len(parsed)

    def snapshot_orders(self):
        with self.lock:
            return dict(self.orders)

    def analyze(self, order_id, question):
        order_id = order_id.strip().upper()
        result = {
            "order_id":order_id, "mode":self.mode, "intent":"payment",
            "llm":"not_used", "payment":None, "refunds":[], "sources":[],
            "conclusion":"", "next_step":"", "draft":"",
        }
        with self.lock:
            pid = self.orders.get(order_id)
        if pid is None:
            return dict(result, conclusion="Заказ не найден в загруженной таблице.",
                        next_step="Сверьте номер заказа или обновите CSV. Не обещайте возврат.",
                        draft="Здравствуйте! Уточните, пожалуйста, номер заказа, чтобы мы могли проверить операцию.")
        try:
            plan = self.planner.plan(question) if self.planner else fixture_plan(question)
            result["llm"] = "used" if self.planner else "fixture"
        except ModelError:
            plan = fixture_plan(question)
            result["llm"] = "fallback"
        intent = plan["intent"]
        result["intent"] = intent
        result["sources"].append("CSV: заказ → платёж")
        try:
            raw = self.mcp.get_payment(pid)
            if raw.get("id") != pid or raw.get("test") is False:
                raise ValueError("Ответ не соответствует тестовой операции.")
            payment = flatten(raw, STATUSES)
        except (RuntimeError, ValueError, InvalidOperation, KeyError, TypeError):
            return dict(result, conclusion="Не удалось подтвердить статус платежа.",
                        next_step="Проверьте доступ к тестовому магазину и повторите запрос.",
                        draft="Здравствуйте! Пока не удалось подтвердить статус. Передадим обращение на ручную проверку.")
        result["payment"] = payment
        result["sources"].append("MCP: get_payment" if self.mode == "sandbox" else "Демо-данные: get_payment")
        status = payment["status"]
        amount = payment["amount"] + " " + payment["currency"]
        greeting = "Здравствуйте! Понимаем ваше беспокойство. " if plan["tone"] == "empathetic" else "Здравствуйте! "
        statement = f"По данным платёжной системы, платёж на {amount} {STATUSES[status]}."
        if intent == "duplicate":
            return dict(result, conclusion="Найден один связанный платёж; повторное списание не подтверждено.",
                        next_step="Сверьте вторую операцию по отдельному идентификатору; не запрашивайте номер карты.",
                        draft=greeting + statement + " Для проверки второй операции нужны дополнительные сведения о ней.")
        if intent == "refund":
            try:
                rows = self.mcp.list_refunds(pid)
                ids = set()
                for r in rows:
                    if not r.get("id") or r["id"] in ids or r.get("payment_id") != pid or r.get("test") is False:
                        raise ValueError("Некорректная привязка возврата.")
                    ids.add(r["id"])
                refunds = [flatten(r, REFUND_STATES) for r in rows]
                if any(r["currency"] != payment["currency"] for r in refunds):
                    raise ValueError("Разные валюты.")
                total = sum((Decimal(r["amount"]) for r in refunds if r["status"] == "succeeded"), Decimal(0))
                if total > Decimal(payment["amount"]):
                    raise ValueError("Сумма возврата превышает платёж.")
                result["refunds"] = refunds
                result["sources"].append("MCP: список возвратов" if self.mode == "sandbox" else "Демо-данные: список возвратов")
            except (RuntimeError, ValueError, InvalidOperation, KeyError, TypeError):
                return dict(result, conclusion="Статус платежа известен, но возвраты не подтверждены.",
                            next_step="Проверьте возвраты вручную; не сообщайте сумму и сроки.",
                            draft=greeting + statement + " Статус возврата уточняется.")
            if total:
                label = "Частичный возврат" if total < Decimal(payment["amount"]) else "Полный возврат"
                desc = f"{label}: {total:.2f} {payment['currency']}."
            elif any(r["status"] == "pending" for r in refunds):
                desc = "Возврат обрабатывается; завершённого возврата пока нет."
            else:
                desc = "Завершённый возврат не найден."
            return dict(result, conclusion=desc, next_step="Проверьте черновик. Не обещайте дату зачисления без подтверждения.",
                        draft=greeting + statement + " " + desc)
        if status == "succeeded":
            step = "Если в магазине заказ не оплачен, сверьте статус заказа и получение уведомления об оплате."
        elif status == "waiting_for_capture":
            step = "Проверьте этап подтверждения платежа. Не сообщайте, что он завершён."
        else:
            step = "Сверьте актуальный статус заказа; не просите повторить оплату без проверки."
        return dict(result, conclusion=statement, next_step=step,
                    draft=greeting + statement + " Статус заказа при необходимости проверим отдельно.")
