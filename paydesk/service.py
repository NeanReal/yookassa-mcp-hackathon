"""Order mapping import, bounded MCP investigation, reconciliation, and verified draft."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import csv
import io
import os
import re
import tempfile
from threading import RLock
import uuid
from pathlib import Path

from .model import ModelError, fixture_plan, infer_checks, validate_draft

ORDER = re.compile(r"[^\W_][\w.-]{0,63}\Z", re.UNICODE)
INVOICE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{5,127}\Z")
CURRENCY = re.compile(r"[A-Z]{3}\Z")
SAFE_CODE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")

STATUSES = {
    "pending": "ожидает оплаты",
    "waiting_for_capture": "ожидает подтверждения магазином (холд)",
    "succeeded": "успешен",
    "canceled": "отменён",
}
INVOICE_STATUSES = {
    "pending": "выставлен и ожидает оплаты",
    "succeeded": "оплачен",
    "canceled": "отменён или истёк",
}
REFUND_STATES = {"pending", "succeeded", "canceled"}
RECEIPT_STATES = {
    "pending": "в обработке онлайн-кассы",
    "succeeded": "зарегистрирован",
    "canceled": "ошибка регистрации чека",
}
RECEIPT_KINDS = {"payment": "прихода", "refund": "возврата"}
ORDER_STATUS_LABELS = {
    "unpaid": "не оплачен",
    "paid": "оплачен",
    "canceled": "отменён",
    "refunded": "возврат оформлен",
}
ORDER_STATUS_ALIASES = {
    "unpaid": "unpaid",
    "new": "unpaid",
    "pending": "unpaid",
    "awaiting_payment": "unpaid",
    "не оплачен": "unpaid",
    "ожидает оплаты": "unpaid",
    "paid": "paid",
    "succeeded": "paid",
    "completed": "paid",
    "оплачен": "paid",
    "canceled": "canceled",
    "cancelled": "canceled",
    "отменён": "canceled",
    "отменен": "canceled",
    "refunded": "refunded",
    "возврат": "refunded",
    "возвращён": "refunded",
    "возвращен": "refunded",
}
CANCELLATION_HINTS = {
    "insufficient_funds": "недостаточно средств на платёжном средстве",
    "3d_secure_failed": "не пройдена проверка 3-D Secure",
    "expired_on_confirmation": "истекло время подтверждения оплаты покупателем",
    "expired_on_capture": "истёк срок подтверждения холда магазином",
    "canceled_by_merchant": "операция отменена магазином",
    "general_decline": "отказ банка-эмитента или платёжной системы",
    "payment_method_restricted": "ограничение по платёжному средству",
    "permission_revoked": "отозвано разрешение на автоплатёж",
}

ALLOWED_COLUMNS = frozenset({"order_id", "payment_id", "invoice_id", "order_status", "order_amount"})
MAX_IMPORT_BYTES = 262_144
MAX_ORDER_ROWS = 5_000


@dataclass(slots=True)
class _RefundOutcome:
    kind: str = "none"
    summary: str = ""
    short_summary: str = ""
    step_note: str = ""
    refund_ids: list[str] = field(default_factory=list)
    early_response: dict | None = None


@dataclass(slots=True)
class _ReceiptOutcome:
    summary: str = ""
    step_note: str = ""


def _time_window(iso_ts: str | None, *, before_minutes: int = 30, after_minutes: int = 30) -> tuple[str, str] | None:
    if not iso_ts or not isinstance(iso_ts, str):
        return None
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    start = (dt_utc - timedelta(minutes=before_minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    end = (dt_utc + timedelta(minutes=after_minutes)).strftime("%Y-%m-%dT%H:%M:%S.999Z")
    return start, end


def _parse_amount_value(raw_value: str) -> str:
    try:
        val = Decimal(raw_value.replace(",", "."))
    except InvalidOperation as exc:
        raise ValueError("Некорректная сумма заказа.") from exc
    if not val.is_finite() or not (Decimal("0.01") <= val <= Decimal("1000000000")) or val.as_tuple().exponent < -2:
        raise ValueError("Некорректная сумма заказа.")
    return format(val, ".2f")


def import_orders(path: Path) -> dict[str, dict]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        if path.stat().st_size > MAX_IMPORT_BYTES:
            raise ValueError("CSV должен быть не больше 256 КиБ.")
        return parse_orders(stream.read())


def parse_orders(text: str) -> dict[str, dict]:
    if len(text.encode("utf-8")) > MAX_IMPORT_BYTES:
        raise ValueError("CSV должен быть не больше 256 КиБ.")
    stream = io.StringIO(text.lstrip("\ufeff"), newline="")
    start = stream.readline()
    stream.seek(0)
    separator = ";" if start.count(";") > start.count(",") else ","
    reader = csv.DictReader(stream, delimiter=separator, strict=True)
    orders: dict[str, dict] = {}
    payments: set[str] = set()
    invoices: set[str] = set()
    try:
        raw_fields = reader.fieldnames or []
        fields = [f.strip() if isinstance(f, str) else "" for f in raw_fields]
        if (
            not fields
            or len(set(fields)) != len(fields)
            or "order_id" not in fields
            or not ({"payment_id", "invoice_id"} & set(fields))
            or not set(fields).issubset(ALLOWED_COLUMNS)
        ):
            raise ValueError(
                "Допустимы столбцы order_id, payment_id и опционально invoice_id, order_status, order_amount "
                "(без персональных данных и данных карт)."
            )
        reader.fieldnames = fields
        for i, row in enumerate(reader, 2):
            if len(orders) >= MAX_ORDER_ROWS:
                raise ValueError("В CSV может быть не более 5 000 заказов.")
            if None in row or any(v is None for v in row.values()):
                raise ValueError(f"Некорректное число столбцов: строка {i}.")
            oid = row["order_id"].strip().upper()
            if not ORDER.fullmatch(oid) or oid in orders:
                raise ValueError(f"Недопустимый или повторный номер заказа: строка {i}.")

            pid_raw = (row.get("payment_id") or "").strip()
            inv_raw = (row.get("invoice_id") or "").strip()
            if not pid_raw and not inv_raw:
                raise ValueError(f"Укажите payment_id или invoice_id: строка {i}.")

            pid = None
            if pid_raw:
                try:
                    pid = str(uuid.UUID(pid_raw))
                except ValueError as exc:
                    raise ValueError(f"Некорректный payment_id: строка {i}.") from exc
                if pid in payments:
                    raise ValueError(f"Один платёж привязан к двум заказам: строка {i}.")
                payments.add(pid)

            inv_id = None
            if inv_raw:
                if not INVOICE_ID_RE.fullmatch(inv_raw):
                    raise ValueError(f"Некорректный invoice_id: строка {i}.")
                if inv_raw in invoices:
                    raise ValueError(f"Один счёт привязан к двум заказам: строка {i}.")
                inv_id = inv_raw
                invoices.add(inv_id)

            status_raw = (row.get("order_status") or "").strip().lower()
            order_status = None
            if status_raw:
                order_status = ORDER_STATUS_ALIASES.get(status_raw)
                if order_status is None:
                    raise ValueError(f"Недопустимый статус заказа в магазине: строка {i}.")

            amount_raw = (row.get("order_amount") or "").strip()
            order_amount = None
            if amount_raw:
                try:
                    order_amount = _parse_amount_value(amount_raw)
                except ValueError as exc:
                    raise ValueError(f"Некорректная сумма заказа: строка {i}.") from exc

            entry: dict = {"payment_id": pid}
            if inv_id:
                entry["invoice_id"] = inv_id
            if order_status:
                entry["order_status"] = order_status
            if order_amount:
                entry["order_amount"] = order_amount
            orders[oid] = entry
    except csv.Error as exc:
        raise ValueError("Не удалось прочитать CSV. Проверьте разделители и кавычки.") from exc
    if not orders:
        raise ValueError("В CSV нет заказов.")
    return orders


def _coerce_entry(raw_entry: str | dict | None) -> dict | None:
    if raw_entry is None:
        return None
    if isinstance(raw_entry, str):
        return {"payment_id": raw_entry}
    if isinstance(raw_entry, dict):
        return dict(raw_entry)
    return None


def persist_orders(path: Path, orders: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    normalized = {oid: _coerce_entry(val) or {} for oid, val in orders.items()}
    has_extended = any(
        any(entry.get(col) for col in ("invoice_id", "order_status", "order_amount"))
        for entry in normalized.values()
    )
    columns = (
        ("order_id", "payment_id", "invoice_id", "order_status", "order_amount")
        if has_extended
        else ("order_id", "payment_id")
    )
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent, delete=False
        ) as out:
            temporary = Path(out.name)
            writer = csv.writer(out)
            writer.writerow(columns)
            for oid, entry in normalized.items():
                if has_extended:
                    writer.writerow(
                        (
                            oid,
                            entry.get("payment_id") or "",
                            entry.get("invoice_id") or "",
                            entry.get("order_status") or "",
                            entry.get("order_amount") or "",
                        )
                    )
                else:
                    writer.writerow((oid, entry.get("payment_id") or ""))
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def money(raw: dict) -> tuple[str, str]:
    amount = raw["amount"]
    value = Decimal(str(amount["value"]))
    currency = amount["currency"]
    if (
        not value.is_finite()
        or not (Decimal(0) <= value <= Decimal("1000000000"))
        or value.as_tuple().exponent < -2
        or not CURRENCY.fullmatch(currency)
    ):
        raise ValueError("Некорректная сумма.")
    return format(value, ".2f"), currency


def flatten(raw: dict, statuses: set[str] | dict[str, str]) -> dict:
    value, currency = money(raw)
    status = raw["status"]
    if status not in statuses:
        raise ValueError("Неизвестный статус.")
    out = {"status": status, "amount": value, "currency": currency}
    reason = raw.get("cancellation_reason")
    if isinstance(reason, str) and reason in CANCELLATION_HINTS:
        out["cancellation_reason"] = reason
    if isinstance(raw.get("created_at"), str):
        out["created_at"] = raw["created_at"]
    return out


def flatten_receipt(raw: dict) -> dict:
    kind = raw.get("type")
    status = raw.get("status")
    if kind not in RECEIPT_KINDS or status not in RECEIPT_STATES:
        raise ValueError("Некорректный чек.")
    out: dict = {"type": kind, "status": status}
    fdn = raw.get("fiscal_document_number")
    if isinstance(fdn, str) and SAFE_CODE.fullmatch(fdn):
        out["fiscal_document_number"] = fdn
    return out


class DemoMCP:
    """Deterministic offline stand reproducing Hackathon MCP responses."""

    _PAYMENTS = {
        "11111111-1111-4111-8111-111111111111": {
            "id": "11111111-1111-4111-8111-111111111111",
            "status": "succeeded",
            "test": True,
            "amount": {"value": "1290.00", "currency": "RUB"},
            "created_at": "2026-12-05T10:15:00.000Z",
        },
        "22222222-2222-4222-8222-222222222222": {
            "id": "22222222-2222-4222-8222-222222222222",
            "status": "succeeded",
            "test": True,
            "amount": {"value": "3000.00", "currency": "RUB"},
            "created_at": "2026-12-05T09:40:00.000Z",
        },
        "44444444-4444-4444-8444-444444444444": {
            "id": "44444444-4444-4444-8444-444444444444",
            "status": "waiting_for_capture",
            "test": True,
            "amount": {"value": "2450.00", "currency": "RUB"},
            "created_at": "2026-12-05T11:05:00.000Z",
        },
        "66666666-6666-4666-8666-666666666666": {
            "id": "66666666-6666-4666-8666-666666666666",
            "status": "canceled",
            "test": True,
            "amount": {"value": "1990.00", "currency": "RUB"},
            "cancellation_reason": "3d_secure_failed",
            "created_at": "2026-12-05T12:10:00.000Z",
        },
        "77777777-7777-4777-8777-777777777777": {
            "id": "77777777-7777-4777-8777-777777777777",
            "status": "succeeded",
            "test": True,
            "amount": {"value": "1990.00", "currency": "RUB"},
            "created_at": "2026-12-05T12:14:00.000Z",
        },
    }

    _INVOICES = {
        "inv-demo-55555555-5555-4555-8555-555555555555": {
            "id": "inv-demo-55555555-5555-4555-8555-555555555555",
            "status": "pending",
            "test": True,
            "amount": {"value": "1800.00", "currency": "RUB"},
            "created_at": "2026-12-05T11:20:00.000Z",
            "expires_at": "2026-12-06T11:20:00.000Z",
        }
    }

    def get_payment(self, payment_id: str) -> dict:
        if payment_id not in self._PAYMENTS:
            raise KeyError(payment_id)
        return dict(self._PAYMENTS[payment_id])

    def list_payments(
        self,
        *,
        created_at_gte: str,
        created_at_lte: str,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        rows = []
        for item in self._PAYMENTS.values():
            ts = item.get("created_at", "")
            if created_at_gte <= ts <= created_at_lte and (status is None or item["status"] == status):
                rows.append(dict(item))
        return rows[:limit]

    def get_invoice(self, invoice_id: str) -> dict:
        if invoice_id not in self._INVOICES:
            raise KeyError(invoice_id)
        return dict(self._INVOICES[invoice_id])

    def list_refunds(self, payment_id: str) -> list[dict]:
        if payment_id == "22222222-2222-4222-8222-222222222222":
            return [
                {
                    "id": "33333333-3333-4333-8333-333333333333",
                    "payment_id": payment_id,
                    "test": True,
                    "status": "succeeded",
                    "amount": {"value": "900.00", "currency": "RUB"},
                    "created_at": "2026-12-05T10:50:00.000Z",
                }
            ]
        return []

    def list_receipts(self, *, payment_id: str | None = None, refund_id: str | None = None) -> list[dict]:
        if payment_id == "11111111-1111-4111-8111-111111111111":
            return [
                {
                    "id": "rcpt-demo-1042-pay",
                    "type": "payment",
                    "payment_id": payment_id,
                    "status": "succeeded",
                    "fiscal_document_number": "40821",
                    "registered_at": "2026-12-05T10:15:05.000Z",
                }
            ]
        if payment_id == "22222222-2222-4222-8222-222222222222":
            return [
                {
                    "id": "rcpt-demo-1043-pay",
                    "type": "payment",
                    "payment_id": payment_id,
                    "status": "succeeded",
                    "fiscal_document_number": "40830",
                    "registered_at": "2026-12-05T09:40:04.000Z",
                }
            ]
        if refund_id == "33333333-3333-4333-8333-333333333333":
            return [
                {
                    "id": "rcpt-demo-1043-ref",
                    "type": "refund",
                    "refund_id": refund_id,
                    "status": "succeeded",
                    "fiscal_document_number": "40855",
                    "registered_at": "2026-12-05T10:50:06.000Z",
                }
            ]
        return []


@dataclass
class Desk:
    orders: dict
    mcp: object
    planner: object | None
    mode: str
    orders_path: Path | None = None
    lock: RLock = field(default_factory=RLock, init=False, repr=False)

    def update_orders(self, text: str, *, apply: bool) -> int:
        parsed = parse_orders(text)
        if apply:
            with self.lock:
                if self.orders_path is not None:
                    persist_orders(self.orders_path, parsed)
                self.orders = parsed
        return len(parsed)

    def snapshot_orders(self) -> dict:
        with self.lock:
            return dict(self.orders)

    def _source_label(self, tool_label: str) -> str:
        prefix = "MCP" if self.mode == "sandbox" else "Демо-данные"
        return f"{prefix}: {tool_label}"

    def _find_nearby_same_amount_payments(
        self,
        *,
        primary_id: str,
        payment: dict,
        before_minutes: int,
        after_minutes: int,
        active_only: bool = True,
    ) -> tuple[list[dict], str]:
        list_fn = getattr(self.mcp, "list_payments", None)
        window = _time_window(payment.get("created_at"), before_minutes=before_minutes, after_minutes=after_minutes)
        if not callable(list_fn) or window is None:
            return [], "skipped"
        try:
            rows = list_fn(created_at_gte=window[0], created_at_lte=window[1], limit=50)
            matches = []
            target_val = Decimal(payment["amount"])
            for row in rows:
                if not isinstance(row, dict) or row.get("id") == primary_id or row.get("test") is False:
                    continue
                norm = flatten(row, STATUSES)
                if norm["currency"] != payment["currency"] or Decimal(norm["amount"]) != target_val:
                    continue
                if active_only and norm["status"] not in {"succeeded", "waiting_for_capture", "pending"}:
                    continue
                matches.append(norm)
            priority = {"succeeded": 0, "waiting_for_capture": 1, "pending": 2, "canceled": 3}
            matches.sort(key=lambda item: priority.get(item["status"], 9))
            return matches, "ok"
        except (RuntimeError, ValueError, InvalidOperation, KeyError, TypeError):
            return [], "error"

    def _finalize_draft(
        self,
        *,
        llm_state: str,
        tone: str,
        question: str,
        template_draft: str,
        facts: list[str],
        allowed_numbers: set[str],
        forbidden_phrases: tuple[str, ...] = (),
    ) -> tuple[str, str]:
        if llm_state != "used" or self.planner is None:
            return template_draft, "template"
        composer = getattr(self.planner, "compose_draft", None)
        if not callable(composer):
            return template_draft, "template"
        try:
            candidate = composer(
                tone=tone,
                question=question,
                facts=facts,
                allowed_numbers=allowed_numbers,
                forbidden_phrases=forbidden_phrases,
            )
            if isinstance(candidate, str) and validate_draft(
                candidate,
                allowed_numbers=allowed_numbers,
                forbidden_phrases=forbidden_phrases,
            ):
                return candidate, "llm"
        except ModelError:
            pass
        return template_draft, "verified_fallback"

    def _resolve_invoice(
        self,
        inv_id: str,
        result: dict,
        *,
        order_status: str | None,
        order_amount: str | None,
        question: str,
        tone: str,
        greeting: str,
    ) -> tuple[str | None, dict | None]:
        try:
            inv_raw = self.mcp.get_invoice(inv_id)
            if inv_raw.get("id") != inv_id or inv_raw.get("test") is False:
                raise ValueError("Ответ не соответствует тестовому счёту.")
            inv_status = inv_raw.get("status")
            if inv_status not in INVOICE_STATUSES:
                raise ValueError("Неизвестный статус счёта.")
            inv_info: dict = {"status": inv_status}
            if "amount" in inv_raw:
                inv_val, inv_cur = money(inv_raw)
                inv_info["amount"] = inv_val
                inv_info["currency"] = inv_cur
            result["invoice"] = inv_info
            result["sources"].append(self._source_label("get_invoice"))
            linked_pid = inv_raw.get("payment_id")
            if isinstance(linked_pid, str) and linked_pid:
                return linked_pid, None
        except (RuntimeError, ValueError, InvalidOperation, KeyError, TypeError, AttributeError):
            return None, dict(
                result,
                verdict="unverified",
                conclusion="Не удалось подтвердить статус выставленного счёта.",
                next_step="Проверьте доступ к тестовому магазину и наличие инструмента get_invoice, затем повторите проверку.",
                draft=greeting
                + "Пока не удалось автоматически подтвердить статус счёта. Передадим обращение специалисту для ручной сверки.",
            )

        inv_state_label = INVOICE_STATUSES[result["invoice"]["status"]]
        inv_cur = result["invoice"].get("currency", "RUB")
        inv_amount_str = (
            f"{result['invoice']['amount']} {inv_cur}"
            if "amount" in result["invoice"]
            else None
        )
        amount_part = f" на сумму {inv_amount_str}" if inv_amount_str else ""
        conclusion_parts = [f"По заказу выставлен счёт{amount_part}: {inv_state_label}; связанный платёж пока не создан."]
        step_parts = [
            "Счёт ещё не оплачен в ЮKassa. Проверьте срок действия счёта; если покупатель утверждает, что оплатил, уточните чек или способ оплаты."
            if result["invoice"]["status"] == "pending"
            else "Счёт отменён или истёк без оплаты. При необходимости выставьте покупателю новый счёт в системе магазина."
        ]
        inv_verdict = "confirmed"
        allowed_nums = {result["order_id"]}
        if "amount" in result["invoice"]:
            allowed_nums.add(result["invoice"]["amount"])
        if order_amount:
            allowed_nums.add(order_amount)
            if "amount" in result["invoice"] and Decimal(order_amount) != Decimal(result["invoice"]["amount"]):
                inv_verdict = "mismatch"
                conclusion_parts.append(f"Расхождение суммы: в таблице магазина указано {order_amount} {inv_cur}.")
                step_parts.insert(0, f"Сверьте сумму заказа ({order_amount} {inv_cur}) и выставленного счёта ({inv_amount_str}).")
        if order_status in {"paid", "refunded"}:
            inv_verdict = "mismatch"
            conclusion_parts.append(
                f"Расхождение систем: в таблице магазина заказ отмечен как «{ORDER_STATUS_LABELS[order_status]}», но оплата по счёту в ЮKassa не зафиксирована."
            )
            step_parts.insert(0, "В CRM заказ отмечен оплаченным без платежа по счёту в ЮKassa: проверьте способ оплаты заказа вручную.")

        conclusion = " ".join(conclusion_parts)
        next_step = " ".join(step_parts)
        template = (
            greeting
            + f"По данным платёжной системы, счёт по вашему заказу{amount_part} {inv_state_label}, поступление оплаты по нему не зафиксировано."
        )
        invoice_facts = [
            conclusion,
            (
                "Оплата по счёту в платёжной системе пока не поступила; если вы уже оплатили счёт, уточните способ и время оплаты, и мы проверим операцию."
                if result["invoice"]["status"] == "pending"
                else "Счёт отменён или истёк без оплаты; при необходимости мы поможем выставить новый счёт для оплаты заказа."
            ),
        ]
        draft, draft_src = self._finalize_draft(
            llm_state=result["llm"],
            tone=tone,
            question=question,
            template_draft=template,
            facts=invoice_facts,
            allowed_numbers=allowed_nums,
            forbidden_phrases=("оплата прошла", "успешно оплачен", "возврат оформлен"),
        )
        return None, dict(
            result,
            verdict=inv_verdict,
            draft_source=draft_src,
            conclusion=conclusion,
            next_step=next_step,
            draft=draft,
        )

    def _analyze_duplicate(
        self,
        *,
        pid: str,
        payment: dict,
        amount: str,
        statement: str,
        allowed_numbers: set[str],
        result: dict,
        question: str,
        tone: str,
        greeting: str,
    ) -> dict:
        status = payment["status"]
        nearby, list_state = self._find_nearby_same_amount_payments(
            primary_id=pid, payment=payment, before_minutes=30, after_minutes=30, active_only=True
        )
        if list_state == "ok":
            result["sources"].append(self._source_label("get_payments"))
        if nearby:
            count_str = str(len(nearby))
            allowed_numbers.add(count_str)
            if status == "canceled" and len(nearby) == 1:
                other_state = STATUSES[nearby[0]["status"]]
                conclusion = (
                    f"Привязанный к заказу платёж на {amount} отменён (списания по нему не было), "
                    f"а в интервале ±30 минут найден 1 активный платёж на ту же сумму ({other_state}) — вероятно, повторная оплата, а не двойное списание."
                )
                next_step = (
                    "Привязанный платёж отменён, поэтому возврат дубля оформлять не нужно: проверьте соседнюю успешную операцию в личном кабинете ЮKassa и привяжите её к заказу."
                )
                template = (
                    greeting
                    + f"Первая попытка оплаты на {amount} была отменена без списания, а в платёжной системе зафиксирована 1 активная операция на эту сумму ({other_state}). Мы проверим её привязку к заказу."
                )
                verdict = "mismatch"
                facts = [
                    f"Первая привязанная попытка оплаты на {amount} была отменена без списания средств.",
                    f"В близкое время в платёжной системе зафиксирована 1 активная операция на сумму {amount} ({other_state}); мы проверим её привязку к заказу и отсутствие лишнего списания.",
                ]
            else:
                conclusion = (
                    f"Помимо привязанного платежа ({amount}, {STATUSES[status]}), "
                    f"в интервале ±30 минут в ЮKassa найдено ещё активных операций на ту же сумму: {count_str}."
                )
                next_step = (
                    "Сверьте найденную соседнюю операцию в личном кабинете ЮKassa по времени и оформите возврат дубля при подтверждении. "
                    "Не запрашивайте у покупателя полный номер карты или коды СМС."
                )
                template = (
                    greeting
                    + statement
                    + " Мы также видим в платёжной системе дополнительную операцию на эту сумму в близкое время и проверим её для урегулирования."
                )
                verdict = "mismatch"
                facts = [
                    statement,
                    f"В близкое время в платёжной системе зафиксирована ещё {count_str} операция на сумму {amount}; мы проверим обе операции и урегулируем дублирующее списание при подтверждении.",
                ]
        elif list_state == "error":
            conclusion = (
                f"Найден привязанный платёж ({amount}, {STATUSES[status]}), "
                "однако список соседних операций в ЮKassa прочитать не удалось; повторное списание не подтверждено."
            )
            next_step = (
                "Инструмент get_payments вернул ошибку: проверьте вторую операцию вручную в личном кабинете ЮKassa по дате и сумме. "
                "Не запрашивайте у покупателя полный номер карты или коды подтверждения."
            )
            template = (
                greeting
                + statement
                + " Чтобы проверить возможное повторное списание вручную, уточните дату и время второй операции из банковского уведомления."
            )
            verdict = "incomplete"
            facts = [
                statement,
                "Автоматическая проверка соседних операций сейчас недоступна; уточните дату и время второй операции из уведомления банка для ручной сверки.",
            ]
        else:
            conclusion = f"Найден один привязанный платёж ({amount}, {STATUSES[status]}); повторное списание не подтверждено."
            next_step = (
                "Проверьте возможную вторую операцию в личном кабинете ЮKassa по дате и сумме. "
                "Не запрашивайте у покупателя полный номер карты или коды подтверждения."
            )
            template = (
                greeting
                + statement
                + " Чтобы проверить возможное повторное списание, уточните дату и время второй операции из банковского уведомления."
            )
            verdict = "incomplete"
            facts = [
                statement,
                "К заказу привязан один платёж; для проверки второй операции уточните дату и время списания из уведомления банка.",
            ]
        draft, draft_src = self._finalize_draft(
            llm_state=result["llm"],
            tone=tone,
            question=question,
            template_draft=template,
            facts=facts,
            allowed_numbers=allowed_numbers,
            forbidden_phrases=("второго списания не было", "повторного списания нет", "только один раз"),
        )
        return dict(
            result,
            verdict=verdict,
            draft_source=draft_src,
            conclusion=conclusion,
            next_step=next_step,
            draft=draft,
        )

    def _collect_refunds(
        self,
        *,
        pid: str,
        payment: dict,
        statement: str,
        greeting: str,
        order_status: str | None,
        allowed_numbers: set[str],
        forbidden_for_draft: list[str],
        result: dict,
        required: bool = True,
    ) -> _RefundOutcome:
        out = _RefundOutcome()
        try:
            rows = self.mcp.list_refunds(pid)
            ids: set[str] = set()
            for r in rows:
                if not r.get("id") or r["id"] in ids or r.get("payment_id") != pid or r.get("test") is False:
                    raise ValueError("Некорректная привязка возврата.")
                ids.add(r["id"])
                out.refund_ids.append(str(r["id"]))
            refunds = [flatten(r, REFUND_STATES) for r in rows]
            if any(r["currency"] != payment["currency"] for r in refunds):
                raise ValueError("Разные валюты.")
            total = sum((Decimal(r["amount"]) for r in refunds if r["status"] == "succeeded"), Decimal(0))
            if total > Decimal(payment["amount"]):
                raise ValueError("Сумма возврата превышает платёж.")
            result["refunds"] = refunds
            result["sources"].append(self._source_label("список возвратов"))
        except (RuntimeError, ValueError, InvalidOperation, KeyError, TypeError):
            if required:
                out.early_response = dict(
                    result,
                    verdict="incomplete",
                    conclusion="Статус платежа известен, но возвраты не подтверждены.",
                    next_step="Проверьте возвраты вручную в личном кабинете ЮKassa; не сообщайте сумму и сроки возврата без подтверждения.",
                    draft=greeting + statement + " Данные по возврату сейчас уточняются, проверим их вручную.",
                )
            else:
                result["verdict"] = "incomplete"
            return out

        pending_total = sum((Decimal(r["amount"]) for r in refunds if r["status"] == "pending"), Decimal(0))
        canceled_total = sum((Decimal(r["amount"]) for r in refunds if r["status"] == "canceled"), Decimal(0))
        if refunds:
            allowed_numbers.add(str(len(refunds)))
        for r in refunds:
            allowed_numbers.add(r["amount"])
        if total > 0:
            total_str = format(total, ".2f")
            allowed_numbers.add(total_str)
            remaining = Decimal(payment["amount"]) - total
            remaining_str = format(remaining, ".2f")
            if remaining > 0:
                out.kind = "partial"
                allowed_numbers.add(remaining_str)
                out.summary = (
                    f"По платежу уже выполнен частичный возврат на сумму {total_str} {payment['currency']} "
                    f"(остаток по платежу {remaining_str} {payment['currency']})."
                )
                out.short_summary = f"Частичный возврат: {total_str} {payment['currency']}."
            else:
                out.kind = "full"
                out.summary = f"По платежу уже выполнен полный возврат на сумму {total_str} {payment['currency']}."
                out.short_summary = f"Полный возврат: {total_str} {payment['currency']}."
            out.step_note = "Проверьте возвращённые позиции в заказе и черновик. Не обещайте точную дату зачисления банком."
        elif pending_total > 0:
            out.kind = "pending"
            pending_str = format(pending_total, ".2f")
            allowed_numbers.add(pending_str)
            out.short_summary = f"Возврат на {pending_str} {payment['currency']} обрабатывается; завершённого возврата пока нет."
            out.summary = out.short_summary
            out.step_note = "Дождитесь перехода возврата в статус succeeded; не сообщайте, что деньги уже отправлены."
            forbidden_for_draft.append("возврат завершён")
        elif canceled_total > 0:
            out.kind = "canceled"
            canceled_str = format(canceled_total, ".2f")
            allowed_numbers.add(canceled_str)
            result["verdict"] = "mismatch"
            out.short_summary = f"Попытка возврата на {canceled_str} {payment['currency']} отклонена (canceled); завершённого возврата нет."
            out.summary = out.short_summary
            out.step_note = (
                "Операция возврата в ЮKassa отменена (canceled): проверьте причину отказа в личном кабинете ЮKassa "
                "(например, ограничение или перевыпуск карты) и организуйте повторный возврат."
            )
            forbidden_for_draft.extend(["возврат выполнен", "деньги возвращены", "возврат завершён"])
        elif payment["status"] != "succeeded":
            out.kind = "not_applicable"
            if order_status in {"paid", "refunded"}:
                result["verdict"] = "mismatch"
            if payment["status"] == "waiting_for_capture":
                out.short_summary = "Средства находятся в холде и окончательно не списаны; отдельный возврат в ЮKassa не оформлялся."
                out.step_note = (
                    "Платёж в статусе waiting_for_capture (холд): если заказ отменяется, отмените удержание (cancel) на стороне магазина вместо возврата; "
                    "если заказ выполняется — подтвердите списание (capture)."
                )
            elif payment["status"] == "canceled":
                out.short_summary = "Возврат в ЮKassa не требуется, так как сам платёж отменён и списания не произошло."
                out.step_note = (
                    "Платёж отменён в ЮKassa (средства магазином не списывались): оформлять возврат не нужно. "
                    "Если банк временно блокировал сумму, холд снимается на стороне банка покупателя."
                )
            else:
                out.short_summary = "Оплата ещё не завершена (pending), возвраты по платежу отсутствуют."
                out.step_note = "Платёж в статусе pending: дождитесь финального статуса операции в ЮKassa, не оформляйте возврат вручную."
            if required:
                out.summary = out.short_summary
            forbidden_for_draft.extend(["возврат выполнен", "деньги возвращены", "оформили возврат"])
        else:
            out.kind = "none"
            if required:
                out.short_summary = "Завершённый возврат не найден."
                out.summary = out.short_summary
                if order_status == "refunded":
                    result["verdict"] = "mismatch"
                    out.step_note = (
                        "Расхождение систем: в магазине заказ отмечен как возвращённый, но в ЮKassa возвратов по этому платежу нет. "
                        "Проверьте, была ли отправлена команда возврата в платёжный шлюз."
                    )
                elif order_status == "canceled":
                    result["verdict"] = "mismatch"
                    out.step_note = (
                        "Расхождение систем: заказ в магазине отменён при успешном платеже, но возврат в ЮKassa не оформлен. "
                        "Проверьте отмену заказа и отправьте возврат средств в ЮKassa."
                    )
                else:
                    out.step_note = "В ЮKassa возвраты по платежу отсутствуют. Уточните статус заявки на возврат в системе магазина."
                forbidden_for_draft.extend(["возврат выполнен", "деньги возвращены", "оформили возврат"])
        return out

    def _collect_receipts(
        self,
        *,
        pid: str,
        refund_ids: list[str],
        allowed_numbers: set[str],
        forbidden_for_draft: list[str],
        result: dict,
    ) -> _ReceiptOutcome:
        out = _ReceiptOutcome()
        receipt_fn = getattr(self.mcp, "list_receipts", None)
        if not callable(receipt_fn):
            result["verdict"] = "incomplete"
            out.summary = "Статус фискального чека не удалось проверить автоматически."
            out.step_note = "Инструмент get_receipts недоступен; проверьте чек в разделе «Онлайн-касса» личного кабинета."
            forbidden_for_draft.extend(["чек сформирован", "чек зарегистрирован"])
            return out

        try:
            collected_raw: list[dict] = []
            seen_receipt_ids: set[str] = set()
            for item in receipt_fn(payment_id=pid):
                rid_key = item.get("id")
                if rid_key:
                    seen_receipt_ids.add(str(rid_key))
                collected_raw.append(item)
            covered_refund_ids = {str(item.get("refund_id")) for item in collected_raw if item.get("refund_id")}
            for rid in refund_ids[:5]:
                if rid in covered_refund_ids:
                    continue
                for item in receipt_fn(refund_id=rid):
                    rid_key = item.get("id")
                    if rid_key and str(rid_key) in seen_receipt_ids:
                        continue
                    if rid_key:
                        seen_receipt_ids.add(str(rid_key))
                    collected_raw.append(item)

            receipts = [flatten_receipt(item) for item in collected_raw]
            result["receipts"] = receipts
            result["sources"].append(self._source_label("get_receipts"))
            if receipts:
                parts_desc = []
                for rcpt in receipts:
                    kind_label = RECEIPT_KINDS[rcpt["type"]]
                    state_label = RECEIPT_STATES[rcpt["status"]]
                    fdn = rcpt.get("fiscal_document_number")
                    if fdn:
                        allowed_numbers.add(fdn)
                        parts_desc.append(f"чек {kind_label} {state_label} (ФД №{fdn})")
                    else:
                        parts_desc.append(f"чек {kind_label} {state_label}")
                out.summary = "Фискализация 54-ФЗ: " + "; ".join(parts_desc) + "."
                if any(r["status"] == "canceled" for r in receipts):
                    result["verdict"] = "mismatch"
                    out.step_note = "Регистрация чека завершилась ошибкой (canceled): передайте инцидент для повторной фискализации через онлайн-кассу."
                elif any(r["status"] == "pending" for r in receipts):
                    out.step_note = "Чек ещё обрабатывается онлайн-кассой (pending); проверьте регистрацию повторно позже."
                else:
                    out.step_note = "Фискальный чек зарегистрирован; при необходимости передайте покупателю реквизиты чека."
            else:
                out.summary = "Зарегистрированные чеки 54-ФЗ по этому платежу в ЮKassa не найдены."
                out.step_note = "Проверьте настройки раздела «Онлайн-касса» или внешнюю кассовую систему магазина."
                forbidden_for_draft.extend(["чек зарегистрирован", "чек отправлен"])
        except (RuntimeError, ValueError, KeyError, TypeError):
            result["verdict"] = "incomplete"
            out.summary = "Статус фискального чека не подтверждён."
            out.step_note = "Не удалось получить список чеков из MCP ЮKassa; проверьте раздел «Онлайн-касса» вручную."
            forbidden_for_draft.extend(["чек зарегистрирован", "чек сформирован"])
        return out

    def _compose_payment_outcome(
        self,
        *,
        payment: dict,
        amount: str,
        statement: str,
        order_status: str | None,
        order_amount: str | None,
        amount_mismatch: bool,
        retry_matches: list[dict] | None,
        refund_outcome: _RefundOutcome,
        receipt_outcome: _ReceiptOutcome,
        facts_for_llm: list[str],
        allowed_numbers: set[str],
        forbidden_for_draft: list[str],
        result: dict,
        question: str,
        tone: str,
        greeting: str,
    ) -> dict:
        status = payment["status"]
        conclusion_parts = [statement]
        step_parts: list[str] = []

        if amount_mismatch:
            result["verdict"] = "mismatch"
            conclusion_parts.append(
                f"Расхождение суммы: в таблице магазина указано {order_amount} {payment['currency']}."
            )
            step_parts.append(
                f"Сверьте сумму заказа ({order_amount} {payment['currency']}) и фактического платежа ({amount}) перед обновлением статуса."
            )

        if status == "succeeded":
            if refund_outcome.kind == "full":
                if order_status in {"paid", "unpaid"}:
                    result["verdict"] = "mismatch"
                    conclusion_parts.append(
                        f"В таблице магазина заказ отмечен как «{ORDER_STATUS_LABELS[order_status]}», хотя по платежу уже выполнен полный возврат."
                    )
                step_parts.append(
                    "По платежу выполнен полный возврат в ЮKassa: сверьте отмену или возврат заказа в системе магазина."
                )
                facts_for_llm.append(
                    "Средства по платежу уже полностью возвращены в платёжной системе (точный срок зачисления на карту зависит от правил банка); мы сверим статус заказа в магазине."
                )
            elif amount_mismatch:
                if order_status in {"unpaid", "canceled"}:
                    conclusion_parts.append(
                        f"В таблице магазина заказ отмечен как «{ORDER_STATUS_LABELS[order_status]}» — требуется сверка суммы и статуса."
                    )
                    step_parts.append(
                        "Платёж в ЮKassa успешен, но сумма отличается от CRM: проверьте состав заказа, скидку или уведомление (webhook), не просите повторную оплату до сверки."
                    )
                facts_for_llm.append(
                    f"Сумма успешного платежа ({amount}) отличается от суммы заказа в системе магазина ({order_amount} {payment['currency']}); повторно оплачивать сейчас не нужно — мы проверим расчёт заказа и обновим его статус."
                )
            elif order_status == "canceled":
                result["verdict"] = "mismatch"
                conclusion_parts.append(
                    "Расхождение систем: в таблице магазина заказ отмечен как «отменён» при успешном платеже без полного возврата."
                )
                step_parts.append(
                    "Платёж в ЮKassa успешен, а заказ в CRM отменён: проверьте возможность восстановления заказа либо оформите возврат средств покупателю, не просите повторную оплату."
                )
                facts_for_llm.append(
                    "Платёж прошёл успешно, однако в системе магазина заказ сейчас отмечен как отменённый; мы оперативно проверим возможность выполнения заказа либо оформим возврат средств."
                )
            elif order_status == "unpaid":
                result["verdict"] = "mismatch"
                conclusion_parts.append(
                    "В таблице магазина заказ отмечен как «не оплачен» — требуется синхронизация статуса."
                )
                step_parts.append(
                    "Платёж в ЮKassa успешен: сверьте статус заказа и получение уведомления об оплате (webhook), не просите повторную оплату."
                )
                facts_for_llm.append(
                    "Оплата подтверждена, повторно оплачивать заказ не нужно; мы сверим и обновим статус заказа в системе магазина."
                )
            else:
                step_parts.append(
                    "Если в магазине заказ не оплачен, сверьте статус заказа и получение уведомления об оплате."
                )
                facts_for_llm.append("Статус заказа в магазине при необходимости проверим и обновим.")
        elif status == "waiting_for_capture":
            if order_status == "paid":
                result["verdict"] = "mismatch"
            step_parts.append(
                "Средства захолдированы (waiting_for_capture): проверьте этап подтверждения списания (capture) на стороне магазина. Не сообщайте, что оплата завершена, и не просите оплатить повторно."
            )
            facts_for_llm.append(
                "Средства ожидают подтверждения со стороны магазина, повторная оплата сейчас не требуется."
            )
        elif status == "canceled":
            reason = payment.get("cancellation_reason")
            if reason and reason in CANCELLATION_HINTS:
                step_parts.append(f"Причина отмены привязанного платежа: {CANCELLATION_HINTS[reason]}.")
                facts_for_llm.append(f"Причина отмены операции в платёжной системе: {CANCELLATION_HINTS[reason]}.")
            if retry_matches:
                result["verdict"] = "mismatch"
                retry_state = STATUSES[retry_matches[0]["status"]]
                conclusion_parts.append(
                    f"В близком интервале времени найден другой платёж на {amount} ({retry_state}) — возможна успешная повторная оплата."
                )
                step_parts.append(
                    "Не просите повторную оплату: проверьте в личном кабинете ЮKassa соседнюю успешную операцию на ту же сумму и привяжите её к заказу."
                )
                forbidden_for_draft = [
                    p for p in forbidden_for_draft if p not in ("оплата прошла успешно", "платёж успешен")
                ]
                facts_for_llm.append(
                    f"Привязанная попытка оплаты была отменена, но в близкое время зафиксирован другой платёж на {amount} ({retry_state}); специалист проверит его привязку к заказу."
                )
            elif order_status == "paid":
                result["verdict"] = "mismatch"
                conclusion_parts.append("Расхождение систем: в магазине заказ отмечен оплаченным при отменённом платеже.")
                step_parts.append("Проверьте, не прошла ли оплата по другой операции, прежде чем отменять заказ.")
                facts_for_llm.append("Привязанный платёж отменён; специалист проверит статус заказа и возможные другие операции оплаты.")
            else:
                step_parts.append("Платёж отменён в ЮKassa; сверьте актуальный статус заказа перед предложением новой оплаты.")
                facts_for_llm.append("Списания по отменённому платежу не произошло; при необходимости заказ можно оплатить повторно после проверки его актуальности.")
        else:
            if order_status == "paid":
                result["verdict"] = "mismatch"
            step_parts.append("Платёж ещё ожидает завершения: сверьте актуальный статус заказа и не просите повторить оплату без проверки.")
            facts_for_llm.append("Операция оплаты ещё обрабатывается платёжной системой; повторная оплата сейчас не требуется.")

        if refund_outcome.summary:
            conclusion_parts.append(refund_outcome.summary)
            facts_for_llm.append(refund_outcome.summary)
            if refund_outcome.step_note:
                step_parts.append(refund_outcome.step_note)
        if receipt_outcome.summary:
            conclusion_parts.append(receipt_outcome.summary)
            facts_for_llm.append(receipt_outcome.summary)
            if receipt_outcome.step_note:
                step_parts.append(receipt_outcome.step_note)

        conclusion = " ".join(conclusion_parts)
        next_step = " ".join(step_parts)
        if refund_outcome.kind == "full":
            tail = "По платежу уже выполнен полный возврат — мы проверим статус заказа в системе магазина."
        elif amount_mismatch:
            tail = "Мы сверим сумму заказа и платежа и обновим статус в системе магазина."
        elif status == "succeeded" and order_status == "canceled":
            tail = "Мы проверим статус отменённого заказа в магазине и при необходимости оформим возврат."
        elif status == "succeeded" and order_status == "unpaid":
            tail = "Повторная оплата не требуется — мы сверим и обновим статус заказа в системе магазина."
        elif retry_matches:
            tail = "Мы видим в системе ещё одну операцию на эту сумму и проверим её привязку к вашему заказу."
        else:
            tail = "Статус заказа при необходимости проверим отдельно."
        extras = " ".join(part for part in (refund_outcome.summary, receipt_outcome.summary) if part)
        template = greeting + statement + " " + tail + (f" {extras}" if extras else "")
        draft, draft_src = self._finalize_draft(
            llm_state=result["llm"],
            tone=tone,
            question=question,
            template_draft=template,
            facts=facts_for_llm,
            allowed_numbers=allowed_numbers,
            forbidden_phrases=tuple(forbidden_for_draft),
        )
        return dict(
            result,
            draft_source=draft_src,
            conclusion=conclusion,
            next_step=next_step,
            draft=draft,
        )

    def analyze(self, order_id: str, question: str) -> dict:
        order_id = order_id.strip().upper()
        result: dict = {
            "order_id": order_id,
            "mode": self.mode,
            "intent": "payment",
            "verdict": "confirmed",
            "llm": "not_used",
            "draft_source": "template",
            "order_context": None,
            "invoice": None,
            "payment": None,
            "refunds": [],
            "receipts": [],
            "sources": [],
            "conclusion": "",
            "next_step": "",
            "draft": "",
        }
        with self.lock:
            entry = _coerce_entry(self.orders.get(order_id))
        if entry is None:
            return dict(
                result,
                verdict="missing_order",
                conclusion="Заказ не найден в загруженной таблице.",
                next_step="Сверьте номер заказа в обращении или обновите CSV-выгрузку магазина. Не обещайте возврат и не подтверждайте оплату без связки.",
                draft="Здравствуйте! Уточните, пожалуйста, номер заказа, чтобы мы проверили статус операции в платёжной системе.",
            )

        order_status = entry.get("order_status")
        order_amount = entry.get("order_amount")
        if order_status or order_amount:
            result["order_context"] = {
                "status": order_status,
                "status_label": ORDER_STATUS_LABELS.get(order_status, order_status) if order_status else None,
                "amount": order_amount,
            }

        try:
            plan = self.planner.plan(question) if self.planner else fixture_plan(question)
            result["llm"] = "used" if self.planner else "fixture"
        except ModelError:
            plan = fixture_plan(question)
            result["llm"] = "fallback"

        intent = plan["intent"]
        tone = plan.get("tone", "neutral")
        explicit_checks = plan.get("checks")
        checks = set(explicit_checks) if explicit_checks is not None else set(infer_checks("", intent))
        if intent == "refund":
            checks.add("refunds")
        if intent == "receipt":
            checks.add("receipts")

        result["intent"] = intent
        greeting = "Здравствуйте! Понимаем ваше беспокойство. " if tone == "empathetic" else "Здравствуйте! "

        pid = entry.get("payment_id")
        inv_id = entry.get("invoice_id")
        result["sources"].append("CSV: заказ → счёт" if (inv_id and not pid) else "CSV: заказ → платёж")

        batch_fn = getattr(self.mcp, "batch", None)
        mcp_scope = batch_fn() if callable(batch_fn) else nullcontext()

        with mcp_scope:
            if inv_id and not pid:
                pid, invoice_response = self._resolve_invoice(
                    inv_id,
                    result,
                    order_status=order_status,
                    order_amount=order_amount,
                    question=question,
                    tone=tone,
                    greeting=greeting,
                )
                if invoice_response is not None:
                    return invoice_response

            try:
                raw = self.mcp.get_payment(pid)
                if raw.get("id") != pid or raw.get("test") is False:
                    raise ValueError("Ответ не соответствует тестовой операции.")
                payment = flatten(raw, STATUSES)
            except (RuntimeError, ValueError, InvalidOperation, KeyError, TypeError):
                return dict(
                    result,
                    verdict="unverified",
                    conclusion="Не удалось подтвердить статус платежа.",
                    next_step="Проверьте доступ к тестовому магазину и повторите запрос. Не сообщайте покупателю неподтверждённый статус.",
                    draft=greeting + "Пока не удалось подтвердить статус операции в платёжной системе. Передадим обращение на ручную проверку.",
                )

            result["payment"] = payment
            result["sources"].append(self._source_label("get_payment"))
            status = payment["status"]
            amount = f"{payment['amount']} {payment['currency']}"
            allowed_numbers: set[str] = {order_id, payment["amount"]}
            statement = f"По данным платёжной системы, платёж на {amount} {STATUSES[status]}."

            amount_mismatch = bool(order_amount and Decimal(order_amount) != Decimal(payment["amount"]))
            if order_amount:
                allowed_numbers.add(order_amount)

            if intent == "duplicate":
                return self._analyze_duplicate(
                    pid=pid,
                    payment=payment,
                    amount=amount,
                    statement=statement,
                    allowed_numbers=allowed_numbers,
                    result=result,
                    question=question,
                    tone=tone,
                    greeting=greeting,
                )

            forbidden_for_draft: list[str] = []
            if status != "succeeded":
                forbidden_for_draft.extend(["оплата прошла успешно", "платёж успешен"])
            if status == "succeeded":
                forbidden_for_draft.extend(["повторите оплату", "оплатите повторно", "оплатить заново"])

            refund_outcome = _RefundOutcome()
            explicit_refund_check = "refunds" in checks or order_status in {"canceled", "refunded"}
            auto_refund_check = status == "succeeded" and callable(getattr(self.mcp, "list_refunds", None))
            if explicit_refund_check or auto_refund_check:
                refund_outcome = self._collect_refunds(
                    pid=pid,
                    payment=payment,
                    statement=statement,
                    greeting=greeting,
                    order_status=order_status,
                    allowed_numbers=allowed_numbers,
                    forbidden_for_draft=forbidden_for_draft,
                    result=result,
                    required=("refunds" in checks or order_status == "refunded"),
                )
                if refund_outcome.early_response is not None:
                    return refund_outcome.early_response

            receipt_outcome = _ReceiptOutcome()
            if "receipts" in checks:
                receipt_outcome = self._collect_receipts(
                    pid=pid,
                    refund_ids=refund_outcome.refund_ids,
                    allowed_numbers=allowed_numbers,
                    forbidden_for_draft=forbidden_for_draft,
                    result=result,
                )

            retry_matches: list[dict] | None = None
            if intent == "payment" and status == "canceled":
                found_retries, retry_state = self._find_nearby_same_amount_payments(
                    primary_id=pid, payment=payment, before_minutes=15, after_minutes=60, active_only=True
                )
                if retry_state == "ok" and found_retries:
                    retry_matches = found_retries
                    result["sources"].append(self._source_label("get_payments"))

        facts_for_llm = [statement]

        if intent == "refund":
            refund_conclusion_parts = (
                [statement, refund_outcome.short_summary]
                if refund_outcome.kind == "not_applicable"
                else [refund_outcome.short_summary]
            )
            refund_step_parts = [refund_outcome.step_note] if refund_outcome.step_note else []
            if status == "succeeded" and refund_outcome.kind == "partial" and order_status in {"unpaid", "canceled"}:
                result["verdict"] = "mismatch"
                refund_conclusion_parts.append(
                    f"В таблице магазина заказ отмечен как «{ORDER_STATUS_LABELS[order_status]}» — требуется синхронизация статуса."
                )
                refund_step_parts.insert(
                    0,
                    "Платёж в ЮKassa успешен с частичным возвратом, а в CRM заказ не синхронизирован: сверьте статус заказа и возвращённые позиции.",
                )
            elif status == "succeeded" and refund_outcome.kind == "none" and order_status in {"refunded", "canceled"}:
                refund_conclusion_parts.append(
                    f"Расхождение систем: в таблице магазина заказ отмечен как «{ORDER_STATUS_LABELS[order_status]}», но в ЮKassa возвратов нет."
                )
            if receipt_outcome.summary:
                refund_conclusion_parts.append(receipt_outcome.summary)
            if receipt_outcome.step_note:
                refund_step_parts.append(receipt_outcome.step_note)
            conclusion = " ".join(part for part in refund_conclusion_parts if part)
            next_step = " ".join(part for part in refund_step_parts if part)
            if refund_outcome.summary:
                facts_for_llm.append(refund_outcome.summary)
            if refund_outcome.kind in {"partial", "full"}:
                facts_for_llm.append(
                    "Возврат на стороне магазина и платёжной системы уже проведён; точный срок зачисления средств на карту зависит от правил банка, выпустившего карту. Мы дополнительно проверим состав заказа при необходимости."
                )
            elif refund_outcome.kind == "canceled":
                facts_for_llm.append(
                    "Операция возврата в платёжной системе была отклонена; мы проверим причину отказа вместе с платёжным сервисом и организуем возврат средств."
                )
            elif refund_outcome.kind == "not_applicable":
                if status == "waiting_for_capture":
                    facts_for_llm.append(
                        "Средства сейчас только временно удержаны (холд) и окончательно не списаны; мы проверим статус заказа и при его отмене снимем удержание средств со стороны магазина."
                    )
                elif status == "canceled":
                    facts_for_llm.append(
                        "Списания средств со стороны магазина не произошло, так как платёж отменён; если сумма временно удерживалась на карте, банк снимет блокировку по своим правилам без отдельного возврата."
                    )
                else:
                    facts_for_llm.append("Операция оплаты ещё обрабатывается в платёжной системе; мы проверим актуальный статус заказа.")
            elif refund_outcome.kind == "none":
                facts_for_llm.append(
                    "В платёжной системе возврат по этому платежу пока не зафиксирован; мы проверим статус заказа и заявки на возврат в системе магазина."
                )
            if receipt_outcome.summary:
                facts_for_llm.append(receipt_outcome.summary)
            template = (
                greeting
                + statement
                + " "
                + refund_outcome.short_summary
                + (f" {receipt_outcome.summary}" if receipt_outcome.summary else "")
            )
            draft, draft_src = self._finalize_draft(
                llm_state=result["llm"],
                tone=tone,
                question=question,
                template_draft=template,
                facts=facts_for_llm,
                allowed_numbers=allowed_numbers,
                forbidden_phrases=tuple(forbidden_for_draft),
            )
            return dict(result, draft_source=draft_src, conclusion=conclusion, next_step=next_step, draft=draft)

        if intent == "receipt":
            conclusion = f"{statement} {receipt_outcome.summary}".strip()
            next_step = receipt_outcome.step_note or "Проверьте данные чека перед отправкой ответа покупателю."
            if receipt_outcome.summary:
                facts_for_llm.append(receipt_outcome.summary)
            facts_for_llm.append("Мы проверим данные онлайн-кассы магазина и при необходимости направим копию чека.")
            template = greeting + statement + (f" {receipt_outcome.summary}" if receipt_outcome.summary else "")
            draft, draft_src = self._finalize_draft(
                llm_state=result["llm"],
                tone=tone,
                question=question,
                template_draft=template,
                facts=facts_for_llm,
                allowed_numbers=allowed_numbers,
                forbidden_phrases=tuple(forbidden_for_draft),
            )
            return dict(result, draft_source=draft_src, conclusion=conclusion, next_step=next_step, draft=draft)

        return self._compose_payment_outcome(
            payment=payment,
            amount=amount,
            statement=statement,
            order_status=order_status,
            order_amount=order_amount,
            amount_mismatch=amount_mismatch,
            retry_matches=retry_matches,
            refund_outcome=refund_outcome,
            receipt_outcome=receipt_outcome,
            facts_for_llm=facts_for_llm,
            allowed_numbers=allowed_numbers,
            forbidden_for_draft=forbidden_for_draft,
            result=result,
            question=question,
            tone=tone,
            greeting=greeting,
        )
