"""One-command verification of the read-only flow."""
from __future__ import annotations

import argparse
from decimal import Decimal
import os
from pathlib import Path
import sys

from dotenv import load_dotenv

from .service import Desk, DemoMCP, import_orders
from .web import ROOT, from_environment


def check_demo():
    desk = Desk(import_orders(ROOT / "examples/orders.csv"), DemoMCP(), None, "demo")
    paid = desk.analyze("DEMO-1042", "Деньги списались, а заказ не оплачен.")
    partial = desk.analyze("DEMO-1043", "Где возврат?")
    missing = desk.analyze("DEMO-999", "Оплата прошла?")
    checks = [
        ("DEMO-1042: платёж 1 290 ₽ успешен", paid["payment"] == {
            "status":"succeeded","amount":"1290.00","currency":"RUB"
        } and len(paid["sources"]) == 2),
        ("DEMO-1043: частичный возврат 900 ₽ из 3 000 ₽", partial["intent"] == "refund"
         and partial["payment"] is not None and partial["payment"]["amount"] == "3000.00"
         and any(r["status"] == "succeeded" and Decimal(r["amount"]) == 900 for r in partial["refunds"])
         and len(partial["sources"]) == 3),
        ("DEMO-999: неизвестный заказ без внешних вызовов", missing["llm"] == "not_used"
         and missing["payment"] is None and not missing["sources"]),
    ]
    for label, ok in checks:
        print(f"{'OK' if ok else 'FAIL'}: {label}")
    return 0 if all(ok for _, ok in checks) else 1


def check_sandbox(args):
    env_file = Path(args.env_file)
    if not env_file.is_file():
        print("FAIL: файл настроек не найден.", file=sys.stderr)
        return 2
    load_dotenv(env_file, override=False)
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
    all_ok = True
    for order, question, expected_intent, source in cases:
        result = desk.analyze(order,question)
        checks = (
            result["llm"] == "used",
            result["intent"] == expected_intent,
            source in result["sources"],
        )
        ok = all(checks)
        all_ok = all_ok and ok
        print(f"{'OK' if ok else 'FAIL'}: {expected_intent}; LLM={'OK' if checks[0] and checks[1] else 'FAIL'}; MCP={'OK' if checks[2] else 'FAIL'}")
    return 0 if all_ok else 1


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    modes = cli.add_subparsers(dest="mode", required=True)
    modes.add_parser("demo", help="Run offline fixture checks")
    sandbox = modes.add_parser("sandbox", help="Read configured test operations; no writes")
    sandbox.add_argument("--env-file", default=".env")
    sandbox.add_argument("--order", required=True)
    sandbox.add_argument("--refund-order")
    args = cli.parse_args(argv)
    return check_demo() if args.mode == "demo" else check_sandbox(args)


if __name__ == "__main__":
    raise SystemExit(main())
