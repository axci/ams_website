"""Per-product cost-audit report — every document that touched one product, in FIFO
order, with the running stock balance and the lot-by-lot consumption behind each
sale's COGS.

This is the "check the cost" drill-down for a single ``code``. It reuses the exact
same lot/draw assembly as ``compute_cogs`` (:mod:`reports.cogs_assembly`) and the
same FIFO replay (:mod:`reports.costing`, with its tracing turned on), so the
numbers here reconcile with the profit report to the kopeck. Because the FIFO
queues are independent per code, replaying a single code in isolation yields the
identical COGS it gets in the full run.
"""
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .cogs_assembly import (
    COMMISSION_SALE,
    KITTING,
    OPENING,
    RECEIPT,
    RECEIPT_CORR_IN,
    RECEIPT_CORR_OUT,
    RETURN_COMM,
    SALE,
    SALE_CORR_EXTRA,
    SALE_CORR_RETURN,
    STOCKIN,
    STOCKOUT,
    WRITEOFF,
    addexpense_freight,
    assemble_inbound,
    assemble_outbound,
    correction_deltas,
    kitting_for_code,
    orphan_receipt_corrections,
    orphan_sales_corrections,
    sales_correction_deltas,
)
from .costing import Draw, Lot, run_fifo

CENTS = Decimal("0.01")

# source kind -> human label for the «Документ» column.
DOC_LABELS = {
    OPENING: "Нач. остаток",
    STOCKIN: "Оприходование (излишки)",
    RETURN_COMM: "Возврат от комиссионера",
    SALE: "Продажа",
    COMMISSION_SALE: "Продажа (отчёт комиссионера)",
    SALE_CORR_RETURN: "Корректировка реализации (возврат)",
    SALE_CORR_EXTRA: "Корректировка реализации (продажа)",
    RECEIPT_CORR_IN: "Корректировка поступления (приход)",
    RECEIPT_CORR_OUT: "Корректировка поступления (списание)",
    STOCKOUT: "Списание (склад)",
    WRITEOFF: "Списание на расходы",
    KITTING: "Комплектация",
}


def _inbound_ref(r):
    if r.source == RECEIPT:
        return f"{r.operation_type} {r.number}".strip()
    if r.source == STOCKIN:
        return f"Оприходование {r.number}"
    if r.source == RETURN_COMM:
        return f"Возврат от комиссионера {r.number}"
    if r.source == SALE_CORR_RETURN:
        return f"Корректировка реализации {r.number}"
    if r.source == RECEIPT_CORR_IN:
        return f"Корректировка поступления {r.number}"
    if r.source == KITTING:
        return f"{r.operation_type or 'Комплектация'} {r.number}".strip()
    return "Ввод начальных остатков"


def _outbound_ref(r):
    if r.source == SALE:
        return f"Продажа {r.number}"
    if r.source == COMMISSION_SALE:
        return f"Отчёт комиссионера {r.number}"
    if r.source == SALE_CORR_EXTRA:
        return f"Корректировка реализации {r.number}"
    if r.source == RECEIPT_CORR_OUT:
        return f"Корректировка поступления {r.number}"
    if r.source == STOCKOUT:
        return f"Списание {r.number}"
    if r.source == KITTING:
        return f"Комплектация {r.number}"
    return f"Списание на расходы {r.number}"


def _doc_label(r):
    if r.source == RECEIPT:
        return r.operation_type or "Поступление"
    if r.source == KITTING and getattr(r, "operation_type", ""):
        return f"Комплектация ({r.operation_type})"
    return DOC_LABELS.get(r.source, r.source)


def product_name(code):
    """A representative product name for ``code`` (from sales, else receipts, else
    opening balances)."""
    from .models import OpeningBalanceLine, ProfitEntry, ReceiptLine, SaleLine

    for qs in (
        ProfitEntry.objects.filter(code=code).values_list("product", flat=True),
        SaleLine.objects.filter(code=code).values_list("product", flat=True),
        ReceiptLine.objects.filter(code=code).values_list("product", flat=True),
        OpeningBalanceLine.objects.filter(code=code).values_list("product", flat=True),
    ):
        name = qs.first()
        if name and name.strip():
            return name.strip()
    return ""


def resolve_codes(query, limit=50):
    """``[(code, product), …]`` matching ``query`` as an exact product ``code`` or a
    product-name substring, drawn from the profit report (sold products). Used to
    narrow the report and to offer the per-product cost-audit download."""
    from .models import ProfitEntry

    from .profit_report import _product_index

    q = (query or "").strip()
    if not q:
        return []
    exact = ProfitEntry.objects.filter(code=q).values_list("code", "product").first()
    if exact:  # indexed lookup — fast
        return [(exact[0], (exact[1] or "").strip())]
    # Name search: match against the cached product index (no per-request scan).
    _codes, pairs = _product_index()
    needle = q.casefold()
    out, seen = [], set()
    for c, p in sorted(pairs):
        if p and needle in p.casefold() and c not in seen:
            seen.add(c)
            out.append((c, p.strip()))
            if len(out) >= limit:
                break
    return out


def _unit(value, qty):
    return (value / qty).quantize(CENTS, ROUND_HALF_UP) if qty else Decimal("0.00")


def build_product_ledger(code):
    """Return ``{code, product, events, summary}`` for one product.

    ``events`` is the chronological ledger (each a dict with inbound value /
    breakdown or outbound COGS / revenue, the running balance, and — for outbound —
    the ``consumed`` FIFO lots). ``summary`` totals the inbound, sales, write-offs
    and leftover stock.
    """
    freight, _orphan = addexpense_freight(code=code)
    corr = correction_deltas(code=code)
    orphan_corr = orphan_sales_corrections(code=code)
    orphan_rcorr = orphan_receipt_corrections(code=code)
    inbound = assemble_inbound(
        freight, corr, code=code, orphan_corr=orphan_corr, orphan_rcorr=orphan_rcorr,
    )
    sales_corr = sales_correction_deltas(code=code)
    outbound, _no_code = assemble_outbound(
        code=code, sales_corr=sales_corr, orphan_corr=orphan_corr, orphan_rcorr=orphan_rcorr,
    )

    # Kitting «Комплектация запасов»: produced lots (cost from the last compute_cogs
    # run) and the code's consumption by kitting. Merge + re-sort only when present,
    # so a product untouched by kitting is byte-for-byte unchanged.
    k_in, k_out = kitting_for_code(code)
    if k_in:
        inbound = sorted(inbound + k_in, key=lambda r: r.sortkey)
    if k_out:
        outbound = sorted(outbound + k_out, key=lambda r: r.sortkey)

    lots = [
        Lot(code=r.code, date=r.date, rank=i, qty=r.qty, cost=r.cost, ref=_inbound_ref(r))
        for i, r in enumerate(inbound)
    ]
    draws = []
    sales = {}  # uid -> OutboundRecord
    for i, r in enumerate(outbound):
        uid = -1
        if r.is_sale:
            uid = len(sales)
            sales[uid] = r
        draws.append(Draw(
            code=r.code, date=r.date, rank=i, qty=r.qty, is_sale=r.is_sale, uid=uid,
            ref=_outbound_ref(r),
        ))

    trace = []
    _results, stats = run_fifo(lots, draws, trace=trace)

    events = []
    for ev in trace:
        if ev.kind == "in":
            r = inbound[ev.rank]
            events.append({
                "date": ev.date, "kind": "in", "doc_type": _doc_label(r), "number": r.number,
                "party": (r.counterparty or "").strip(),
                "qty_in": r.qty, "cost_in": r.cost, "unit_in": _unit(r.cost, r.qty),
                "base": r.base, "internal_exp": r.internal_exp, "freight": r.freight,
                "corr_qty": r.corr_qty, "corr_sum": r.corr_sum,
                "is_sale": False, "consumed": [],
                "bal_qty": ev.bal_qty, "bal_cost": ev.bal_cost, "bal_unit": _unit(ev.bal_cost, ev.bal_qty),
            })
        else:
            r = outbound[ev.rank]
            revenue = r.revenue if r.is_sale else Decimal("0")
            events.append({
                "date": ev.date, "kind": "out", "doc_type": _doc_label(r), "number": r.number,
                "party": (r.counterparty or "").strip(),
                "qty_out": ev.qty_out, "cogs": ev.cogs, "shortfall": ev.shortfall,
                "revenue": revenue, "profit": (revenue - ev.cogs) if r.is_sale else None,
                "corr_qty": r.corr_qty if r.is_sale else Decimal("0"),
                "corr_sum": r.corr_sum if r.is_sale else Decimal("0"),
                "is_sale": r.is_sale,
                "consumed": [
                    {"lot_ref": c.lot_ref, "lot_date": c.lot_date, "qty": c.qty,
                     "unit_cost": c.unit_cost, "cost": c.cost}
                    for c in ev.consumed
                ],
                "bal_qty": ev.bal_qty, "bal_cost": ev.bal_cost, "bal_unit": _unit(ev.bal_cost, ev.bal_qty),
            })

    opening_qty = sum((r.qty for r in inbound if r.source == OPENING), Decimal("0"))
    opening_val = sum((r.cost for r in inbound if r.source == OPENING), Decimal("0"))
    purchase_qty = sum((r.qty for r in inbound if r.source == RECEIPT), Decimal("0"))
    purchase_val = sum((r.cost for r in inbound if r.source == RECEIPT), Decimal("0"))
    surplus_qty = sum((r.qty for r in inbound if r.source == STOCKIN), Decimal("0"))
    surplus_val = sum((r.cost for r in inbound if r.source == STOCKIN), Decimal("0"))
    retcomm_qty = sum((r.qty for r in inbound if r.source == RETURN_COMM), Decimal("0"))
    retcomm_val = sum((r.cost for r in inbound if r.source == RETURN_COMM), Decimal("0"))
    kitting_in_qty = sum((r.qty for r in inbound if r.source == KITTING), Decimal("0"))
    kitting_in_val = sum((r.cost for r in inbound if r.source == KITTING), Decimal("0"))
    salecorr_in_qty = sum((r.qty for r in inbound if r.source == SALE_CORR_RETURN), Decimal("0"))
    salecorr_in_val = sum((r.cost for r in inbound if r.source == SALE_CORR_RETURN), Decimal("0"))
    rcorr_in_qty = sum((r.qty for r in inbound if r.source == RECEIPT_CORR_IN), Decimal("0"))
    rcorr_in_val = sum((r.cost for r in inbound if r.source == RECEIPT_CORR_IN), Decimal("0"))
    rcorr_out_qty = sum((r.qty for r in outbound if r.source == RECEIPT_CORR_OUT), Decimal("0"))
    kitting_out_qty = sum((r.qty for r in outbound if r.source == KITTING), Decimal("0"))
    writeoff_qty = sum((r.qty for r in outbound if not r.is_sale), Decimal("0"))
    revenue = sum((r.revenue for r in sales.values()), Decimal("0"))
    sales_corr_qty = sum((r.corr_qty for r in sales.values()), Decimal("0"))
    sales_corr_sum = sum((r.corr_sum for r in sales.values()), Decimal("0"))

    summary = {
        "opening_qty": opening_qty, "opening_val": opening_val,
        "purchase_qty": purchase_qty, "purchase_val": purchase_val,
        "surplus_qty": surplus_qty, "surplus_val": surplus_val,
        "retcomm_qty": retcomm_qty, "retcomm_val": retcomm_val,
        "kitting_in_qty": kitting_in_qty, "kitting_in_val": kitting_in_val,
        "kitting_out_qty": kitting_out_qty,
        "salecorr_in_qty": salecorr_in_qty, "salecorr_in_val": salecorr_in_val,
        "rcorr_in_qty": rcorr_in_qty, "rcorr_in_val": rcorr_in_val,
        "rcorr_out_qty": rcorr_out_qty,
        "in_qty": (opening_qty + purchase_qty + surplus_qty + retcomm_qty
                   + kitting_in_qty + salecorr_in_qty + rcorr_in_qty),
        "in_val": (opening_val + purchase_val + surplus_val + retcomm_val
                   + kitting_in_val + salecorr_in_val + rcorr_in_val),
        "sale_lines": stats.sale_lines, "sold_qty": sum((r.qty for r in sales.values()), Decimal("0")),
        "sales_corr_qty": sales_corr_qty, "sales_corr_sum": sales_corr_sum,
        "revenue": revenue, "cogs": stats.sale_cogs, "profit": revenue - stats.sale_cogs,
        "shortfall_qty": stats.sale_shortfall_qty,
        "writeoff_moves": stats.writeoff_moves, "writeoff_qty": writeoff_qty,
        "writeoff_cost": stats.writeoff_cost, "writeoff_shortfall_qty": stats.writeoff_shortfall_qty,
        "leftover_qty": stats.leftover_qty, "leftover_val": stats.leftover_cost,
        "leftover_unit": _unit(stats.leftover_cost, stats.leftover_qty),
    }
    return {"code": code, "product": product_name(code), "events": events, "summary": summary}


# ---- .xlsx -----------------------------------------------------------------

_HEADER_FILL = PatternFill("solid", fgColor="4472C4")
_IN_FILL = PatternFill("solid", fgColor="E2EFDA")     # greenish — stock in
_OUT_FILL = PatternFill("solid", fgColor="FCE4D6")    # orangeish — stock out
_SUM_FILL = PatternFill("solid", fgColor="D9E1F2")
_NUM = "#,##0.00;-#,##0.00"
_QTY = "#,##0.###"
_WHITE = Font(bold=True, color="FFFFFF")
_THIN = Side(style="thin", color="BFBFBF")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)


def _money(v):
    v = (v or Decimal(0)).quantize(CENTS, ROUND_HALF_UP)
    return float(v)


def _num(v):
    return None if v is None else float(v)


# (header, event-key, number-format, width)
_MOVE_COLS = [
    ("Дата", "date", None, 12),
    ("Документ", "doc_type", None, 24),
    ("Номер", "number", None, 16),
    ("Контрагент", "party", None, 26),
    ("Приход, кол-во", "qty_in", _QTY, 13),
    ("Приход, сумма", "cost_in", _NUM, 15),
    ("в т.ч. товар", "base", _NUM, 13),
    ("в т.ч. внутр. расходы", "internal_exp", _NUM, 15),
    ("в т.ч. доставка", "freight", _NUM, 14),
    ("в т.ч. корректировка", "corr_sum", _NUM, 15),
    ("Себест./ед. прихода", "unit_in", _NUM, 15),
    ("Расход, кол-во", "qty_out", _QTY, 13),
    ("Себестоимость расхода", "cogs", _NUM, 17),
    ("Выручка", "revenue", _NUM, 14),
    ("Прибыль", "profit", _NUM, 14),
    ("Без себест., кол-во", "shortfall", _QTY, 15),
    ("Остаток, кол-во", "bal_qty", _QTY, 13),
    ("Остаток, сумма", "bal_cost", _NUM, 15),
    ("Остаток, себест./ед.", "bal_unit", _NUM, 15),
]


def _style_header(cell):
    cell.font = _WHITE
    cell.fill = _HEADER_FILL
    cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
    cell.border = _BORDER


def build_product_ledger_xlsx(code):
    """Return the per-product cost-audit workbook as .xlsx bytes: a «Движение» sheet
    (the chronological ledger with the running balance) and a «Списание по партиям
    (FIFO)» sheet (the lots behind every outbound movement)."""
    data = build_product_ledger(code)
    s = data["summary"]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Движение"
    ws.sheet_view.showGridLines = False

    ws.cell(row=1, column=1, value="Детализация себестоимости (FIFO)").font = Font(bold=True, size=14)
    title = f"{data['code']}"
    if data["product"]:
        title += f" — {data['product']}"
    ws.cell(row=2, column=1, value=title).font = Font(bold=True, size=12, color="444444")

    # Summary block.
    summary_lines = [
        ("Начальный остаток", s["opening_qty"], s["opening_val"]),
        ("Поступления (с доставкой/корр.)", s["purchase_qty"], s["purchase_val"]),
        ("Оприходование (излишки)", s["surplus_qty"], s["surplus_val"]),
        *([("Возврат от комиссионера (по себест.)", s["retcomm_qty"], s["retcomm_val"])]
          if (s["retcomm_qty"] or s["retcomm_val"]) else []),
        *([("Корректировка реализации без продажи (возврат)", s["salecorr_in_qty"], s["salecorr_in_val"])]
          if (s["salecorr_in_qty"] or s["salecorr_in_val"]) else []),
        *([("Корректировка поступления без поступления (приход)", s["rcorr_in_qty"], s["rcorr_in_val"])]
          if (s["rcorr_in_qty"] or s["rcorr_in_val"]) else []),
        ("Итого приход", s["in_qty"], s["in_val"]),
        ("Продано", s["sold_qty"], s["revenue"]),
        *([("в т.ч. корректировки реализации", s["sales_corr_qty"], s["sales_corr_sum"])]
          if (s["sales_corr_qty"] or s["sales_corr_sum"]) else []),
        ("Себестоимость продаж", None, s["cogs"]),
        ("Прибыль", None, s["profit"]),
        ("Продано без себестоимости (shortfall), ед.", s["shortfall_qty"], None),
        ("Списания (склад + на расходы)", s["writeoff_qty"], s["writeoff_cost"]),
        *([("в т.ч. корректировки поступления без поступления", s["rcorr_out_qty"], None)]
          if s["rcorr_out_qty"] else []),
        ("Остаток на складе", s["leftover_qty"], s["leftover_val"]),
    ]
    r = 4
    ws.cell(row=r, column=1, value="Показатель").font = Font(bold=True)
    ws.cell(row=r, column=2, value="Кол-во").font = Font(bold=True)
    ws.cell(row=r, column=3, value="Сумма").font = Font(bold=True)
    r += 1
    for label, qty, val in summary_lines:
        ws.cell(row=r, column=1, value=label)
        if qty is not None:
            c = ws.cell(row=r, column=2, value=_num(qty)); c.number_format = _QTY
        if val is not None:
            c = ws.cell(row=r, column=3, value=_money(val)); c.number_format = _NUM
        r += 1
    if s["leftover_qty"]:
        ws.cell(row=r, column=1, value="Средняя себестоимость остатка, ед.")
        c = ws.cell(row=r, column=3, value=_money(s["leftover_unit"])); c.number_format = _NUM
        r += 1

    # Movement table.
    head_row = r + 1
    for i, (title_, _key, _fmt, _w) in enumerate(_MOVE_COLS, start=1):
        _style_header(ws.cell(row=head_row, column=i, value=title_))
    ws.row_dimensions[head_row].height = 34

    rr = head_row + 1
    for ev in data["events"]:
        fill = _IN_FILL if ev["kind"] == "in" else _OUT_FILL
        for i, (_title, key, fmt, _w) in enumerate(_MOVE_COLS, start=1):
            cell = ws.cell(row=rr, column=i)
            cell.border = _BORDER
            cell.fill = fill
            v = ev.get(key)
            if key == "date":
                cell.value = v.isoformat() if v else ""
                cell.alignment = Alignment(horizontal="center")
            elif fmt:
                cell.value = _num(v) if v is not None else None
                cell.number_format = fmt
                cell.alignment = Alignment(horizontal="right")
            else:
                cell.value = v
                cell.alignment = Alignment(horizontal="left", wrap_text=(key == "party"))
        rr += 1

    ws.column_dimensions["A"].width = _MOVE_COLS[0][3]
    for i, (_t, _k, _f, w) in enumerate(_MOVE_COLS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = ws.cell(row=head_row + 1, column=1)
    if rr > head_row + 1:
        ws.auto_filter.ref = f"A{head_row}:{get_column_letter(len(_MOVE_COLS))}{rr - 1}"

    # Sheet 2 — lot-by-lot consumption behind every outbound movement.
    ws2 = wb.create_sheet("Списание по партиям (FIFO)")
    ws2.sheet_view.showGridLines = False
    ws2.cell(row=1, column=1, value="Списание себестоимости по партиям (FIFO)").font = Font(bold=True, size=13)
    ws2.cell(row=2, column=1, value=title).font = Font(bold=True, size=11, color="444444")
    cols2 = [
        ("Дата расхода", 12), ("Документ расхода", 22), ("Номер", 16),
        ("Партия: дата", 12), ("Партия: документ", 30),
        ("Кол-во", 12), ("Себест./ед.", 14), ("Сумма", 15),
    ]
    hr = 4
    for i, (title_, _w) in enumerate(cols2, start=1):
        _style_header(ws2.cell(row=hr, column=i, value=title_))
    ws2.row_dimensions[hr].height = 28
    r2 = hr + 1
    for ev in data["events"]:
        if ev["kind"] != "out":
            continue
        doc = ev["doc_type"] + (" (продажа)" if ev["is_sale"] else "")
        rows_for_event = ev["consumed"] or []
        for c in rows_for_event:
            vals = [
                ev["date"].isoformat() if ev["date"] else "", doc, ev["number"],
                c["lot_date"].isoformat() if c["lot_date"] else "", c["lot_ref"],
                _num(c["qty"]), _money(c["unit_cost"]), _money(c["cost"]),
            ]
            for i, v in enumerate(vals, start=1):
                cell = ws2.cell(row=r2, column=i, value=v)
                cell.border = _BORDER
                if i in (6, 7, 8):
                    cell.number_format = _QTY if i == 6 else _NUM
                    cell.alignment = Alignment(horizontal="right")
            r2 += 1
        if ev.get("shortfall"):
            vals = [
                ev["date"].isoformat() if ev["date"] else "", doc, ev["number"],
                "", "— нет партии (shortfall) —", _num(ev["shortfall"]), None, None,
            ]
            for i, v in enumerate(vals, start=1):
                cell = ws2.cell(row=r2, column=i, value=v)
                cell.border = _BORDER
                cell.font = Font(color="C00000")
                if i == 6:
                    cell.number_format = _QTY
                    cell.alignment = Alignment(horizontal="right")
            r2 += 1
    for i, (_t, w) in enumerate(cols2, start=1):
        ws2.column_dimensions[get_column_letter(i)].width = w
    ws2.freeze_panes = ws2.cell(row=hr + 1, column=1)
    if r2 > hr + 1:
        ws2.auto_filter.ref = f"A{hr}:{get_column_letter(len(cols2))}{r2 - 1}"

    stream = BytesIO()
    wb.save(stream)
    return stream.getvalue()
