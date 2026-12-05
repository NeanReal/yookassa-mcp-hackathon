"""Build standalone interactive GitHub Pages demo and pitch deck into _site/."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from paydesk.service import DemoMCP, Desk, import_orders  # noqa: E402


class _FixedPlanner:
    def __init__(self, intent: str, checks: list[str]):
        self.model = "Демо-стенд (GitHub Pages)"
        self._plan = {"intent": intent, "tone": "empathetic", "checks": checks}

    def plan(self, _question: str) -> dict:
        return dict(self._plan)


PLAN_VARIANTS: list[tuple[str, str, list[str]]] = [
    ("payment", "payment", []),
    ("payment+refunds", "payment", ["refunds"]),
    ("payment+receipts", "payment", ["receipts"]),
    ("payment+refunds+receipts", "payment", ["refunds", "receipts"]),
    ("refund+refunds", "refund", ["refunds"]),
    ("refund+refunds+receipts", "refund", ["refunds", "receipts"]),
    ("receipt+receipts", "receipt", ["receipts"]),
    ("receipt+refunds+receipts", "receipt", ["refunds", "receipts"]),
    ("duplicate", "duplicate", []),
]


def _build_matrix() -> tuple[list[str], dict[str, dict[str, dict]], dict]:
    orders = import_orders(ROOT / "examples/orders.csv")
    order_ids = list(orders.keys())
    matrix: dict[str, dict[str, dict]] = {}
    for oid in order_ids:
        matrix[oid] = {}
        for key, intent, checks in PLAN_VARIANTS:
            desk = Desk(orders, DemoMCP(), _FixedPlanner(intent, checks), "demo")
            res = desk.analyze(oid, "Проверка демо-сценария")
            res["llm"] = "fixture"
            matrix[oid][key] = res
    missing_desk = Desk(orders, DemoMCP(), None, "demo")
    missing_template = missing_desk.analyze("DEMO-999", "Где мой заказ?")
    return order_ids, matrix, missing_template


def build(out_dir: Path) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    order_ids, matrix, missing_template = _build_matrix()
    config_payload = {
        "store_name": "Платёжный разбор · Публичное демо",
        "mode": "demo",
        "public_demo": True,
        "order_count": len(order_ids),
        "model": None,
        "mcp_url": None,
        "orders": order_ids,
    }

    shim_data = json.dumps(
        {"config": config_payload, "matrix": matrix, "missing": missing_template},
        ensure_ascii=False,
        separators=(",", ":"),
    )

    shim_script = f"""<script>
"use strict";
(()=>{{
 const DATA={shim_data};
 const DUP=["дважды","двойн","два раза","повторн","дубл","два платеж","два списан","две оплат","два заказ","duplicate"];
 const REF=["возврат","верн","деньги обратно","refund"];
 const RCP=["чек","фискал","квитанц","54-фз","офд","receipt"];
 const ALLOWED=new Set(["order_id","payment_id","invoice_id","order_status","order_amount"]);
 const UUID_RE=/^[0-9a-f]{{8}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{4}}-[0-9a-f]{{12}}$/i;
 const INV_RE=/^[A-Za-z0-9][A-Za-z0-9_-]{{5,127}}$/;
 const ORD_RE=/^[A-Za-zА-Яа-яЁё0-9][\\w.-]{{0,63}}$/u;

 function pickKey(question){{
  const q=String(question||"").toLowerCase();
  const hasDup=DUP.some(w=>q.includes(w));
  const hasRef=REF.some(w=>q.includes(w));
  const hasRcp=RCP.some(w=>q.includes(w));
  if(hasDup)return "duplicate";
  const intent=hasRef?"refund":(hasRcp?"receipt":"payment");
  const checks=[];
  if(intent==="refund"||hasRef)checks.push("refunds");
  if(intent==="receipt"||hasRcp)checks.push("receipts");
  return checks.length?intent+"+"+checks.join("+"):intent;
 }}

 function previewCSV(text){{
  const clean=String(text||"").replace(/^\\ufeff/,"").trim();
  if(!clean)throw Error("В CSV нет заказов.");
  const lines=clean.split(/\\r?\\n/).filter(Boolean);
  if(lines.length<2)throw Error("В CSV нет заказов.");
  const sep=(lines[0].split(";").length>lines[0].split(",").length)?";":",";
  const cols=lines[0].split(sep).map(s=>s.trim());
  if(!cols.includes("order_id")||(!cols.includes("payment_id")&&!cols.includes("invoice_id"))||cols.some(c=>!ALLOWED.has(c))||new Set(cols).size!==cols.length){{
   throw Error("Допустимы столбцы order_id, payment_id и опционально invoice_id, order_status, order_amount (без ПДн и карт).");
  }}
  const seenOrders=new Set(),seenPay=new Set(),seenInv=new Set();
  for(let i=1;i<lines.length;i++){{
   const parts=lines[i].split(sep).map(s=>s.trim());
   if(parts.length!==cols.length)throw Error("Некорректное число столбцов: строка "+(i+1)+".");
   const row=Object.fromEntries(cols.map((c,idx)=>[c,parts[idx]]));
   const oid=(row.order_id||"").toUpperCase();
   if(!ORD_RE.test(oid)||seenOrders.has(oid))throw Error("Недопустимый или повторный номер заказа: строка "+(i+1)+".");
   seenOrders.add(oid);
   const pid=row.payment_id||"",inv=row.invoice_id||"";
   if(!pid&&!inv)throw Error("Укажите payment_id или invoice_id: строка "+(i+1)+".");
   if(pid){{if(!UUID_RE.test(pid)||seenPay.has(pid.toLowerCase()))throw Error("Некорректный или повторный payment_id: строка "+(i+1)+".");seenPay.add(pid.toLowerCase());}}
   if(inv){{if(!INV_RE.test(inv)||seenInv.has(inv))throw Error("Некорректный или повторный invoice_id: строка "+(i+1)+".");seenInv.add(inv);}}
  }}
  return seenOrders.size;
 }}

 function jsonResp(obj,status=200){{
  return new Response(JSON.stringify(obj),{{status,headers:{{"Content-Type":"application/json","Cache-Control":"no-store"}}}});
 }}

 const origFetch=window.fetch.bind(window);
 window.fetch=async(input,init={{}})=>{{
  const url=typeof input==="string"?input:(input&&input.url)||"";
  if(url.endsWith("/api/config"))return jsonResp(DATA.config);
  if(url.endsWith("/api/analyze")){{
   await new Promise(r=>setTimeout(r,140));
   const body=JSON.parse(init.body||"{{}}");
   const oid=String(body.order_id||"").trim().toUpperCase();
   const q=String(body.question||"").trim();
   if(!oid||q.length<3)return jsonResp({{error:"Некорректные данные запроса."}},422);
   if(DATA.matrix[oid]){{
    const key=pickKey(q);
    return jsonResp(DATA.matrix[oid][key]||DATA.matrix[oid].payment);
   }}
   return jsonResp(Object.assign({{}},DATA.missing,{{order_id:oid}}));
  }}
  if(url.endsWith("/api/orders/import")){{
   const body=JSON.parse(init.body||"{{}}");
   if(body.apply){{
    return jsonResp({{error:"В публичном демо-стенде замена общей таблицы отключена, чтобы сохранить сценарии для всех участников. Предпроверка CSV доступна."}},403);
   }}
   try{{
    const cnt=previewCSV(body.csv_text);
    return jsonResp({{order_count:cnt,applied:false}});
   }}catch(ex){{
    return jsonResp({{error:ex.message||"Не удалось прочитать CSV."}},422);
   }}
  }}
  return origFetch(input,init);
 }};
}})();
</script>
"""

    html = (ROOT / "paydesk/static/index.html").read_text(encoding="utf-8")
    basic_href = "data:text/csv;charset=utf-8," + quote("order_id,payment_id\n")
    ext_href = "data:text/csv;charset=utf-8," + quote("order_id,payment_id,invoice_id,order_status,order_amount\n")
    html = html.replace(
        'href="/api/orders/template" download>',
        f'href="{basic_href}" download="orders-template.csv">',
    )
    html = html.replace(
        'href="/api/orders/template?extended=true" download>',
        f'href="{ext_href}" download="orders-extended-template.csv">',
    )
    html = html.replace("<script>", shim_script + "<script>", 1)

    (out_dir / "index.html").write_text(html, encoding="utf-8")
    shutil.copyfile(ROOT / "docs/presentation.html", out_dir / "presentation.html")
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "_site"
    build(target)
    print(f"Built static site in {target}")
