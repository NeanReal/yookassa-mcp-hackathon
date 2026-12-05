"""One-command verification of the read-only payment reconciliation flow."""

from __future__ import annotations

import argparse
from decimal import Decimal
import os
from pathlib import Path
import sys

from dotenv import load_dotenv

from .service import DemoMCP, Desk, import_orders
from .web import ROOT, from_environment


def check_demo() -> int:
    desk = Desk(import_orders(ROOT / "examples/orders.csv"), DemoMCP(), None, "demo")
    paid = desk.analyze("DEMO-1042", "Деньги списались, а заказ не оплачен.")
    partial = desk.analyze("DEMO-1043", "Почему вернулась только часть и где чек?")
    hold = desk.analyze("DEMO-1044", "Деньги заморозили на карте, почему заказ не оплачен?")
    invoice = desk.analyze("DEMO-1045", "Выставили счёт, проверьте статус оплаты.")
    retry = desk.analyze("DEMO-1046", "Первая оплата отменилась, я оплатил со второй попытки, а заказ отменён!")
    missing = desk.analyze("DEMO-999", "Оплата прошла?")
    checks = [
        (
            "DEMO-1042: платёж 1 290 ₽ успешен, выявлено расхождение со статусом заказа unpaid",
            paid["payment"]
            == {
                "status": "succeeded",
                "amount": "1290.00",
                "currency": "RUB",
                "created_at": "2026-12-05T10:15:00.000Z",
            }
            and paid["verdict"] == "mismatch"
            and len(paid["sources"]) == 2,
        ),
        (
            "DEMO-1043: частичный возврат 900 ₽ из 3 000 ₽ + чек возврата по refund_id",
            partial["intent"] == "refund"
            and partial["payment"] is not None
            and partial["payment"]["amount"] == "3000.00"
            and any(r["status"] == "succeeded" and Decimal(r["amount"]) == 900 for r in partial["refunds"])
            and any(rc["type"] == "refund" and rc["status"] == "succeeded" for rc in partial["receipts"])
            and len(partial["sources"]) == 4,
        ),
        (
            "DEMO-1044: холд 2 450 ₽ ожидает подтверждения (waiting_for_capture)",
            hold["payment"] is not None
            and hold["payment"]["status"] == "waiting_for_capture"
            and "capture" in hold["next_step"],
        ),
        (
            "DEMO-1045: выставленный счёт 1 800 ₽ ожидает оплаты (get_invoice)",
            invoice["invoice"] == {"status": "pending", "amount": "1800.00", "currency": "RUB"}
            and invoice["payment"] is None,
        ),
        (
            "DEMO-1046: автономный поиск успешной повторной оплаты 1 990 ₽ через get_payments",
            retry["payment"] is not None
            and retry["payment"]["status"] == "canceled"
            and retry["verdict"] == "mismatch"
            and "Демо-данные: get_payments" in retry["sources"],
        ),
        (
            "DEMO-999: неизвестный заказ без внешних вызовов",
            missing["llm"] == "not_used" and missing["payment"] is None and not missing["sources"],
        ),
    ]
    for label, ok in checks:
        print(f"{'OK' if ok else 'FAIL'}: {label}")
    return 0 if all(ok for _, ok in checks) else 1


def check_sandbox(args) -> int:
    env_file = Path(args.env_file)
    if not env_file.is_file():
        print("FAIL: файл настроек не найден.", file=sys.stderr)
        return 2
    load_dotenv(env_file, override=False, encoding="utf-8-sig")
    if os.getenv("PAYDESK_MODE") != "sandbox":
        print("FAIL: для этой проверки требуется PAYDESK_MODE=sandbox.", file=sys.stderr)
        return 2
    try:
        desk = from_environment()
    except (OSError, ValueError):
        print("FAIL: проверьте настройки тестового магазина, CSV и LLM по README.", file=sys.stderr)
        return 2
    cases = [(args.order, "Какой статус оплаты по заказу?", "payment", "MCP: get_payment")]
    if args.refund_order:
        cases.append((args.refund_order, "Найди возврат по заказу.", "refund", "MCP: список возвратов"))
    if getattr(args, "receipt_order", None):
        cases.append((args.receipt_order, "Пришлите чек об оплате заказа.", "receipt", "MCP: get_receipts"))
    all_ok = True
    for order, question, expected_intent, source in cases:
        result = desk.analyze(order, question)
        checks = (
            result["llm"] == "used",
            result["intent"] == expected_intent,
            source in result["sources"],
        )
        ok = all(checks)
        all_ok = all_ok and ok
        print(
            f"{'OK' if ok else 'FAIL'}: {expected_intent}; "
            f"LLM={'OK' if checks[0] and checks[1] else 'FAIL'}; "
            f"MCP={'OK' if checks[2] else 'FAIL'}; "
            f"DRAFT={result.get('draft_source', 'template')}"
        )
    return 0 if all_ok else 1


def main(argv=None) -> int:
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    modes.add_parser("demo", help="Run offline fixture checks")
    sandbox = modes.add_parser("sandbox", help="Read configured test operations; no writes")
    sandbox.add_argument("--env-file", default=".env")
    sandbox.add_argument("--order", required=True)
    sandbox.add_argument("--refund-order")
    sandbox.add_argument("--receipt-order")
    args = cli.parse_args(argv)
    return check_demo() if args.mode == "demo" else check_sandbox(args)


if __name__ == "__main__":
    raise SystemExit(main())
