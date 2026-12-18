"""Shared assembly of FIFO inbound lots and outbound draws from the synced 1С
mirrors.

Both the ``compute_cogs`` command (which costs the whole dataset) and the
per-product cost-audit report (one ``code``) build their lots and draws here, so
the detailed report reconciles with the profit report to the kopeck — there is a
single source of truth for how a receipt's landed cost is put together and how
every movement is ordered.

The builders return *annotated* records rather than bare :class:`reports.costing`
``Lot`` / ``Draw`` objects, so the audit report can show how a receipt lot's cost
breaks down (base goods value + the receipt's own expense lines + «Дополнительные
расходы» freight ± receipt-correction delta) and label each movement by its source
document. ``compute_cogs`` collapses the records to ``Lot`` / ``Draw``; the ledger
keeps the annotations. Pass ``code`` to restrict the work (and the output) to a
single product; leave it ``None`` for the full dataset.

See :mod:`reports.costing` for the FIFO replay and [[profit-report]] for the
costing decisions.
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date as _date
from decimal import Decimal

from .costing import Transform, allocate
from .models import (
    AddExpense,
    AddExpenseLine,
    CommissionReportLine,
    Kitting,
    KittingLine,
    KittingLotCost,
    OpeningBalanceLine,
    Receipt,
    ReceiptCorrection,
    ReceiptCorrectionLine,
    ReceiptLine,
    Sale,
    SaleLine,
    SalesCorrection,
    SalesCorrectionLine,
    StockAdjustment,
    StockAdjustmentLine,
    Transfer,
    TransferLine,
)

# Receipt operation types whose goods we cost into FIFO stock at their landed value:
# supplier purchases and customer returns. «Возврат от комиссионера» (goods back from a
# commission agent) is NOT listed and NOT re-entered: a «Передача на комиссию» hand-off
# keeps the goods in the FIFO pool (they are still ours — see REVENUE_SALE_TYPES below),
# so a return from the agent is a stock-neutral move.
PURCHASE = "Поступление от поставщика"
RETURN_FROM_CUSTOMER = "Возврат от покупателя"
RETURN_FROM_COMMISSION = "Возврат от комиссионера"
INBOUND_RECEIPT_TYPES = (PURCHASE, RETURN_FROM_CUSTOMER)

# Sale operation types counted as revenue — each costed → a profit row: direct sales
# «Продажа покупателю» and commission buyouts «Выкуп комиссионером» (the agent buys the
# consigned goods itself). «Передача на комиссию» is NOT revenue — it is only a stock
# hand-off, so it draws nothing here; the agent's actual sales of consigned goods come
# from «Отчёт комиссионера» (assemble_commission_sales), and the goods stay in the FIFO
# pool until the agent reports them sold. See [[profit-report]].
REVENUE_SALE_TYPES = (Sale.SALE, Sale.BUYOUT)

# Inbound / outbound source kinds (also drive the audit report's labels).
OPENING = "opening"
RECEIPT = "receipt"
RETURN_COMM = "return_comm"
STOCKIN = "stockin"
SALE = "sale"
COMMISSION_SALE = "commission_sale"  # outbound: a sale reported by «Отчёт комиссионера».
STOCKOUT = "stockout"
WRITEOFF = "writeoff"
KITTING = "kitting"
SALE_CORR_RETURN = "sale_corr_return"  # inbound: «Корректировка реализации» of an absent
#                                        sale cut its quantity → goods back to stock.
SALE_CORR_EXTRA = "sale_corr_extra"    # outbound: such a correction raised the quantity →
#                                        extra units sold.
RECEIPT_CORR_IN = "receipt_corr_in"    # inbound: «Корректировка поступления» raised a
#                                        receipt's quantity → extra goods in (its own date).
RECEIPT_CORR_OUT = "receipt_corr_out"  # outbound: «Корректировка поступления» cut a receipt's
#                                        quantity → goods leave the pool (write-off, no revenue).

CHUNK = 5000


def _dec(value):
    if isinstance(value, Decimal):
        return value
    if value in (None, ""):
        return Decimal("0")
    return Decimal(str(value))


@dataclass
class InboundRecord:
    """One inbound lot (opening balance, receipt-per-code, or inventory surplus).
    ``cost`` is the final landed cost for ``qty``; the remaining fields break that
    cost down for the audit report (zero for opening balances and surplus)."""

    sortkey: tuple
    code: str
    date: _date
    number: str
    source: str
    qty: Decimal
    cost: Decimal
    base: Decimal = Decimal("0")          # Σ goods line value (receipts)
    internal_exp: Decimal = Decimal("0")  # receipt's own expense lines, allocated
    freight: Decimal = Decimal("0")       # «Дополнительные расходы», allocated
    corr_qty: Decimal = Decimal("0")      # receipt-correction quantity delta
    corr_sum: Decimal = Decimal("0")      # receipt-correction value delta
    counterparty: str = ""
    operation_type: str = ""


@dataclass
class OutboundRecord:
    """One outbound movement: a direct sale (``is_sale``) or a write-off. For a sale,
    ``qty`` and ``revenue`` are already net of any «Корректировка реализации»; the
    ``corr_*`` fields expose that folded-in delta for the audit report."""

    sortkey: tuple
    code: str
    date: _date
    number: str
    source: str
    qty: Decimal
    is_sale: bool
    product: str = ""
    counterparty: str = ""
    organization: str = ""
    warehouse: str = ""
    price_type: str = ""
    revenue: Decimal = Decimal("0")
    corr_qty: Decimal = Decimal("0")      # sales-correction quantity delta
    corr_sum: Decimal = Decimal("0")      # sales-correction revenue delta
    comment: str = ""                     # document comment (write-offs → «убытки прошлых лет»)


# ---- freight & corrections (whole-table maps, optionally scoped to one code) ----

def addexpense_freight(code=None):
    """``{(receipt_number, receipt_date, code): freight}`` — each «Дополнительные
    расходы» document's total distributed over its goods lines by value. Also
    returns the freight that could not be tied to a receipt (orphan). With ``code``
    only documents that touch that product are processed (the allocation still uses
    every goods line of those documents, so the per-code share is unchanged)."""
    doc_ids = None
    if code:
        doc_ids = set(
            AddExpenseLine.objects.filter(is_expense=False, code=code)
            .values_list("document_id", flat=True)
        )

    amount_qs = AddExpense.objects.values("id", "amount")
    if doc_ids is not None:
        amount_qs = amount_qs.filter(id__in=doc_ids)
    amounts = {r["id"]: _dec(r["amount"]) for r in amount_qs}

    goods = defaultdict(list)
    line_qs = AddExpenseLine.objects.filter(is_expense=False).values(
        "document_id", "receipt_number", "receipt_date", "code", "line_sum",
    )
    if doc_ids is not None:
        line_qs = line_qs.filter(document_id__in=doc_ids)
    for row in line_qs.iterator(chunk_size=CHUNK):
        goods[row["document_id"]].append(row)

    freight = defaultdict(lambda: Decimal("0"))
    orphan = Decimal("0")
    for doc_id, rows in goods.items():
        total = amounts.get(doc_id, Decimal("0"))
        if total == 0:
            continue
        allocs = allocate(total, [_dec(r["line_sum"]) for r in rows])
        for row, part in zip(rows, allocs):
            if row["receipt_number"]:
                freight[(row["receipt_number"], row["receipt_date"], row["code"])] += part
            else:
                orphan += part
    return freight, orphan


def sales_correction_deltas(code=None):
    """``{(sale_number, sale_date, code): [qty_delta, sum_delta]}`` for «Корректировка
    реализации» of a sale («Расходная накладная»), folded into the matching sale draw at
    the sale's own date. Keyed on the sale's number («00НФ-…», reconstructed from
    ``correctedDoc``) and date, matching the sale draw key in :func:`assemble_outbound`.
    Corrections of a non-sale (e.g. a prior correction) or of an out-of-scope sale have no
    draw to land on and are ignored.

    Note the asymmetry with the receipt side (:func:`receipt_corrections`): a sales
    correction adjusts its sale retroactively (revenue is recognized when the sale
    happened), whereas a receipt correction posts a fresh stock move on its own date."""
    corr = defaultdict(lambda: [Decimal("0"), Decimal("0")])
    qs = SalesCorrectionLine.objects.filter(
        document__corrected_type=SalesCorrection.CORRECTED_SALE,
    )
    if code:
        qs = qs.filter(code=code)
    qs = qs.values(
        "document__corrected_number", "document__corrected_date", "code",
        "quantity", "quantity_before", "line_sum", "sum_before",
    )
    for row in qs.iterator(chunk_size=CHUNK):
        key = (row["document__corrected_number"], row["document__corrected_date"], row["code"])
        corr[key][0] += _dec(row["quantity"]) - _dec(row["quantity_before"])
        corr[key][1] += _dec(row["line_sum"]) - _dec(row["sum_before"])
    return corr


def orphan_sales_corrections(code=None):
    """«Корректировка реализации» whose corrected «Расходная накладная» is ABSENT from
    our sales mirror under ANY operation type — typically a correction of an un-posted
    («не проведён») sale that the sales feed never served. 1С posts these as real stock
    movements (confirmed against the 1С stock card — e.g. «Корректировка реализации 24»
    adds 10 шт of УТ000014998 back on 2024-11-21), so — unlike a correction that folds
    into a matched revenue-sale draw (:func:`assemble_outbound`) or one belonging to an
    excluded «Выкуп комиссионером» — these are applied standalone, at the CORRECTION
    document's own date.

    Returns ``{(corr_number, corr_date, code): [qty_delta, sum_delta]}`` keyed by the
    correction itself:

      * ``qty_delta < 0`` — the sale quantity was cut, so the goods return to stock →
        an inbound lot (:func:`assemble_inbound`, valued at average landed cost),
      * ``qty_delta > 0`` — extra goods left → an outbound sale draw.

    A correction whose corrected sale IS in our books (matched and folded, or an
    intentionally-excluded «Выкуп комиссионером») is omitted. Keys are tested with the
    same (number, date, code) grain the fold uses, so a correction never both folds and
    applies standalone. ``code`` restricts to one product."""
    line_qs = SalesCorrectionLine.objects.filter(
        document__corrected_type=SalesCorrection.CORRECTED_SALE,
    )
    if code:
        line_qs = line_qs.filter(code=code)
    rows = list(line_qs.values(
        "document__number", "document__date",
        "document__corrected_number", "document__corrected_date",
        "code", "quantity", "quantity_before", "line_sum", "sum_before",
    ))
    if not rows:
        return {}

    # Which corrected sales exist in our mirror (ANY operation type)? Scope the Sale
    # scan to the referenced document numbers so this stays cheap on the full run.
    corrected_numbers = {r["document__corrected_number"] for r in rows if r["document__corrected_number"]}
    existing = set()
    if corrected_numbers:
        sale_qs = SaleLine.objects.filter(document__number__in=corrected_numbers)
        if code:
            sale_qs = sale_qs.filter(code=code)
        for s in sale_qs.values(
            "document__number", "document__date", "code",
        ).iterator(chunk_size=CHUNK):
            existing.add((s["document__number"], s["document__date"], s["code"]))

    orphan = defaultdict(lambda: [Decimal("0"), Decimal("0")])
    for r in rows:
        corrected_key = (
            r["document__corrected_number"], r["document__corrected_date"], r["code"],
        )
        if corrected_key in existing:
            continue  # the corrected sale is in our books — folded or excluded elsewhere
        okey = (r["document__number"], r["document__date"], r["code"])
        orphan[okey][0] += _dec(r["quantity"]) - _dec(r["quantity_before"])
        orphan[okey][1] += _dec(r["line_sum"]) - _dec(r["sum_before"])
    return orphan


def receipt_corrections(code=None):
    """Every «Корректировка поступления» of a «Приходная накладная», applied as a
    standalone stock movement at the CORRECTION document's own date — NOT folded back
    into the corrected receipt's lot.

    1С posts a receipt correction as a real stock movement dated to the correction itself
    (confirmed against the 1С stock card — e.g. «Корректировка поступления 43 (вх.
    УТ000001426)» removes 69 шт of УТ000003091 on 2024-12-10), leaving the corrected
    receipt at its original quantity and date. Folding the delta back into the receipt lot
    instead moved it retroactively, which starved the sales made between the receipt and
    the correction of stock and reported them with zero cost («продажи без
    себестоимости»); dating the correction to itself keeps those sales costed.

    Returns ``{(corr_number, corr_date, code): [qty_delta, sum_delta]}`` keyed by the
    correction. Receipts are inbound, so the sign is the MIRROR of
    :func:`orphan_sales_corrections`:

      * ``qty_delta < 0`` — the receipt quantity was cut, so the goods leave the pool →
        an outbound write-off draw (:func:`assemble_outbound`, no revenue),
      * ``qty_delta > 0`` — extra goods entered → an inbound lot (:func:`assemble_inbound`,
        valued at the correction's own sum delta).

    This covers every receipt correction the same way — whether the corrected receipt is
    posted and in our mirror or un-posted («не проведён») and absent from it — so there is
    no longer a separate fold path to keep in step. Only goods lines (``is_expense=False``)
    move stock. ``code`` restricts to one product."""
    corr = defaultdict(lambda: [Decimal("0"), Decimal("0")])
    qs = ReceiptCorrectionLine.objects.filter(
        is_expense=False,
        document__corrected_type=ReceiptCorrection.CORRECTED_RECEIPT,
    )
    if code:
        qs = qs.filter(code=code)
    qs = qs.values(
        "document__number", "document__date", "code",
        "quantity", "quantity_before", "line_sum", "sum_before",
    )
    for row in qs.iterator(chunk_size=CHUNK):
        key = (row["document__number"], row["document__date"], row["code"])
        corr[key][0] += _dec(row["quantity"]) - _dec(row["quantity_before"])
        corr[key][1] += _dec(row["line_sum"]) - _dec(row["sum_before"])
    return corr


# ---- inbound lots ----------------------------------------------------------

def assemble_inbound(freight, code=None, orphan_corr=None, rcorr=None):
    """Return inbound :class:`InboundRecord`s sorted into FIFO order (consumers
    assign the ``rank`` as the index). ``code`` restricts to one product.
    ``orphan_corr`` (from :func:`orphan_sales_corrections`) re-enters the goods of a
    sales correction whose sale is absent from our books — its negative-delta entries
    become inbound lots here; the positive ones become extra sales in
    :func:`assemble_outbound`. ``rcorr`` (from :func:`receipt_corrections`) carries every
    «Корректировка поступления» at its own date — its positive-delta entries (a receipt's
    quantity raised) become inbound lots here; the negative ones become write-offs in
    :func:`assemble_outbound`."""
    records = []

    # Opening balances «Ввод начальных остатков» — the earliest lots (sort src -1 so
    # they precede same-day receipts). Aggregated to one lot per code across all
    # warehouses/orgs (company-wide FIFO); value taken as-is.
    ob_qs = OpeningBalanceLine.objects.values("document__date", "code", "quantity", "line_sum")
    if code:
        ob_qs = ob_qs.filter(code=code)
    opening = {}  # code -> [earliest_date, qty, value]
    for row in ob_qs.iterator(chunk_size=CHUNK):
        rec = opening.get(row["code"])
        d = row["document__date"]
        if rec is None:
            opening[row["code"]] = [d, _dec(row["quantity"]), _dec(row["line_sum"])]
        else:
            if d < rec[0]:
                rec[0] = d
            rec[1] += _dec(row["quantity"])
            rec[2] += _dec(row["line_sum"])
    for c, (d, qty, value) in opening.items():
        if qty > 0:
            records.append(InboundRecord(
                sortkey=(d, -1, "", c), code=c, date=d, number="", source=OPENING,
                qty=qty, cost=value, base=value,
            ))

    # Receipts: landed cost = goods value + the receipt's own expense lines (spread
    # by value) + addexpense freight ± correction delta, aggregated per code.
    receipts = Receipt.objects.filter(operation_type__in=INBOUND_RECEIPT_TYPES)
    if code:
        receipts = receipts.filter(lines__code=code).distinct()
    rc_ids = list(receipts.values_list("id", flat=True))

    rc_lines = defaultdict(list)
    for row in ReceiptLine.objects.filter(receipt_id__in=rc_ids).values(
        "receipt_id", "is_expense", "code", "quantity", "line_sum",
    ).iterator(chunk_size=CHUNK):
        rc_lines[row["receipt_id"]].append(row)

    for rc in Receipt.objects.filter(id__in=rc_ids).values(
        "id", "number", "date", "counterparty", "operation_type",
    ).iterator(chunk_size=CHUNK):
        lines = rc_lines.get(rc["id"])
        if not lines:
            continue
        goods = [l for l in lines if not l["is_expense"]]
        if not goods:
            continue
        exp_total = sum((_dec(l["line_sum"]) for l in lines if l["is_expense"]), Decimal("0"))
        internal = allocate(exp_total, [_dec(g["line_sum"]) for g in goods])
        qty_by_code = defaultdict(lambda: Decimal("0"))
        base_by_code = defaultdict(lambda: Decimal("0"))
        int_by_code = defaultdict(lambda: Decimal("0"))
        for g, extra in zip(goods, internal):
            qty_by_code[g["code"]] += _dec(g["quantity"])
            base_by_code[g["code"]] += _dec(g["line_sum"])
            int_by_code[g["code"]] += extra
        for c in list(qty_by_code):
            if code and c != code:
                continue
            key = (rc["number"], rc["date"], c)
            fr = freight.get(key, Decimal("0"))
            qty = qty_by_code[c]
            if qty <= 0:
                continue
            cost = base_by_code[c] + int_by_code[c] + fr
            records.append(InboundRecord(
                sortkey=(rc["date"], 0, rc["number"], c), code=c, date=rc["date"],
                number=rc["number"], source=RECEIPT, qty=qty, cost=cost,
                base=base_by_code[c], internal_exp=int_by_code[c], freight=fr,
                counterparty=rc["counterparty"], operation_type=rc["operation_type"],
            ))

    # Inventory-count surplus («Оприходование») at its line value.
    si_qs = StockAdjustmentLine.objects.filter(document__direction=StockAdjustment.INFLOW)
    if code:
        si_qs = si_qs.filter(code=code)
    for row in si_qs.values(
        "document__number", "document__date", "code", "quantity", "line_sum",
    ).iterator(chunk_size=CHUNK):
        qty = _dec(row["quantity"])
        if qty > 0:
            records.append(InboundRecord(
                sortkey=(row["document__date"], 1, row["document__number"], row["code"]),
                code=row["code"], date=row["document__date"], number=row["document__number"],
                source=STOCKIN, qty=qty, cost=_dec(row["line_sum"]), base=_dec(row["line_sum"]),
            ))

    # Average landed cost per code from the stock built above (opening + purchases +
    # surplus), used to value goods that re-enter the pool without their own cost (the
    # sale-correction return below). «Возврат от комиссионера» is no longer added here:
    # a «Передача на комиссию» hand-off keeps the goods in the pool (see REVENUE_SALE_TYPES
    # and assemble_commission_sales), so a return from the agent is stock-neutral.
    avg = {}  # code -> [qty, cost]
    for r in records:
        a = avg.get(r.code)
        if a is None:
            avg[r.code] = [r.qty, r.cost]
        else:
            a[0] += r.qty
            a[1] += r.cost

    # «Корректировка реализации» of an absent sale, quantity cut (delta < 0): the goods
    # return to stock. Value them at the product's average landed cost so a later resale
    # is costed, not flagged as shortfall.
    if orphan_corr:
        for (num, d, c), (qd, _sd) in orphan_corr.items():
            if (code and c != code) or qd >= 0:
                continue
            qty = -qd
            a = avg.get(c)
            cost = (a[1] / a[0] * qty) if (a and a[0] > 0) else Decimal("0")
            records.append(InboundRecord(
                sortkey=(d, 0, num, c), code=c, date=d, number=num,
                source=SALE_CORR_RETURN, qty=qty, cost=cost, base=cost,
                operation_type="Корректировка реализации",
            ))

    # «Корректировка поступления», quantity raised (delta > 0): the extra goods enter the
    # pool at the correction's own date, valued at the correction's own sum delta (fall
    # back to the product's average landed cost if it carries no positive value).
    if rcorr:
        for (num, d, c), (qd, sd) in rcorr.items():
            if (code and c != code) or qd <= 0:
                continue
            a = avg.get(c)
            cost = sd if sd > 0 else ((a[1] / a[0] * qd) if (a and a[0] > 0) else Decimal("0"))
            records.append(InboundRecord(
                sortkey=(d, 0, num, c), code=c, date=d, number=num,
                source=RECEIPT_CORR_IN, qty=qd, cost=cost, base=cost,
                operation_type="Корректировка поступления",
            ))

    records.sort(key=lambda r: r.sortkey)
    return records


# ---- outbound draws --------------------------------------------------------

def assemble_outbound(code=None, sales_corr=None, orphan_corr=None, rcorr=None):
    """Return ``(records, sale_no_code)`` — outbound :class:`OutboundRecord`s sorted
    into FIFO order (consumers assign the ``rank``), plus a count of sale lines with
    no product code. ``code`` restricts to one product.

    Revenue sales (``REVENUE_SALE_TYPES`` — direct «Продажа покупателю» and commission
    buyouts «Выкуп комиссионером») are aggregated per (number, date, code) — a sale never
    splits one code across warehouses, so this preserves every report dimension — and
    ``sales_corr`` (from :func:`sales_correction_deltas`) is folded into the matching
    sale retroactively: its quantity delta flows through FIFO (so COGS and the remaining
    stock follow) and its sum delta adjusts revenue, at the sale's own date. This is the
    revenue/COGS mirror of how a receipt correction folds into its lot.

    «Отчёт комиссионера» rows (:class:`~reports.models.CommissionReportLine`) are added
    as commission sales — the actual sales of consigned goods, which «Передача на комиссию»
    no longer provides — aggregated the same way, with folded returns netted per key.

    ``orphan_corr`` (from :func:`orphan_sales_corrections`) carries the corrections whose
    sale is absent from our books; its positive-delta entries become standalone extra
    sales here (the negative ones re-enter stock in :func:`assemble_inbound`).
    ``rcorr`` (from :func:`receipt_corrections`) carries every «Корректировка поступления»
    at its own date — its negative-delta entries (a receipt's quantity cut) become
    write-offs here with no revenue (the positive ones add stock in
    :func:`assemble_inbound`)."""
    records = []
    sale_no_code = 0
    sales_corr = sales_corr or {}

    sale_qs = SaleLine.objects.filter(document__operation_type__in=REVENUE_SALE_TYPES)
    if code:
        sale_qs = sale_qs.filter(code=code)
    sales_agg = {}  # (number, date, code) -> aggregated sale fields
    for row in sale_qs.values(
        "document__number", "document__date", "document__counterparty",
        "document__organization", "document__warehouse", "document__price_type",
        "code", "product", "warehouse", "quantity", "line_sum",
    ).iterator(chunk_size=CHUNK):
        if not row["code"]:
            sale_no_code += 1
        key = (row["document__number"], row["document__date"], row["code"])
        agg = sales_agg.get(key)
        if agg is None:
            agg = sales_agg[key] = {
                "number": row["document__number"], "date": row["document__date"],
                "code": row["code"], "product": row["product"],
                "counterparty": row["document__counterparty"],
                "organization": row["document__organization"],
                "warehouse": row["warehouse"] or row["document__warehouse"],
                "price_type": row["document__price_type"],
                "qty": Decimal("0"), "revenue": Decimal("0"),
            }
        agg["qty"] += _dec(row["quantity"])
        agg["revenue"] += _dec(row["line_sum"])
        if not agg["product"] and row["product"]:
            agg["product"] = row["product"]

    for key, agg in sales_agg.items():
        cq, cs = sales_corr.get(key, (Decimal("0"), Decimal("0")))
        qty = agg["qty"] + cq
        if qty <= 0:
            continue  # the sale was fully reversed by corrections — no sale, no COGS
        records.append(OutboundRecord(
            sortkey=(agg["date"], 0, agg["number"], agg["code"]),
            code=agg["code"], date=agg["date"], number=agg["number"],
            source=SALE, qty=qty, is_sale=True, product=agg["product"],
            counterparty=agg["counterparty"], organization=agg["organization"],
            warehouse=agg["warehouse"], price_type=agg["price_type"],
            revenue=agg["revenue"] + cs, corr_qty=cq, corr_sum=cs,
        ))

    # «Корректировка реализации» of an absent sale, quantity raised (delta > 0): extra
    # units left as a sale, at the correction's own date, booked as revenue with COGS
    # drawn FIFO (the negative-delta mirror re-enters stock in assemble_inbound).
    if orphan_corr:
        for (num, d, c), (qd, sd) in orphan_corr.items():
            if (code and c != code) or qd <= 0:
                continue
            records.append(OutboundRecord(
                sortkey=(d, 0, num, c), code=c, date=d, number=num,
                source=SALE_CORR_EXTRA, qty=qd, is_sale=True,
                revenue=sd, corr_qty=qd, corr_sum=sd,
            ))

    # «Корректировка поступления», quantity cut (delta < 0): the goods leave the pool as a
    # write-off (no revenue) at the correction's own date — the inbound mirror (delta > 0)
    # adds stock in assemble_inbound. Sorted in the stock-«Списание» tier (src 1) among
    # same-day outbounds.
    if rcorr:
        for (num, d, c), (qd, _sd) in rcorr.items():
            if (code and c != code) or qd >= 0:
                continue
            records.append(OutboundRecord(
                sortkey=(d, 1, num, c), code=c, date=d, number=num,
                source=RECEIPT_CORR_OUT, qty=-qd, is_sale=False,
            ))

    # «Отчёт комиссионера» — the commission agent's actual sales of consigned goods.
    # Each nets its folded returns per (number, date, code), then draws FIFO (COGS) and
    # books its sum as revenue, like a direct sale. This is the revenue that «Передача на
    # комиссию» no longer provides. A net-zero/negative report line (returns ≥ sales for
    # that code) draws nothing — the goods simply stay in the pool. (A return exceeding
    # the whole report is a rare edge handled when a real `returns` sample is available.)
    comm_agg = {}
    comm_qs = CommissionReportLine.objects.all()
    if code:
        comm_qs = comm_qs.filter(code=code)
    for row in comm_qs.values(
        "document__number", "document__date", "document__organization",
        "document__counterparty", "code", "product", "quantity", "line_sum",
    ).iterator(chunk_size=CHUNK):
        if not row["code"]:
            sale_no_code += 1
        key = (row["document__number"], row["document__date"], row["code"])
        agg = comm_agg.get(key)
        if agg is None:
            agg = comm_agg[key] = {
                "number": row["document__number"], "date": row["document__date"],
                "code": row["code"], "product": row["product"],
                "counterparty": row["document__counterparty"],
                "organization": row["document__organization"],
                "qty": Decimal("0"), "revenue": Decimal("0"),
            }
        agg["qty"] += _dec(row["quantity"])
        agg["revenue"] += _dec(row["line_sum"])
        if not agg["product"] and row["product"]:
            agg["product"] = row["product"]
    for key, agg in comm_agg.items():
        if agg["qty"] <= 0:
            continue
        records.append(OutboundRecord(
            sortkey=(agg["date"], 0, agg["number"], agg["code"]),
            code=agg["code"], date=agg["date"], number=agg["number"],
            source=COMMISSION_SALE, qty=agg["qty"], is_sale=True, product=agg["product"],
            counterparty=agg["counterparty"], organization=agg["organization"],
            revenue=agg["revenue"],
        ))

    # Write-offs: stock «Списание» ... (product/warehouse/organization carried so the
    # inventory movement report can label and filter each movement; FIFO itself is
    # company-wide per code and ignores them).
    so_qs = StockAdjustmentLine.objects.filter(document__direction=StockAdjustment.OUTFLOW)
    if code:
        so_qs = so_qs.filter(code=code)
    for row in so_qs.values(
        "document__number", "document__date", "document__warehouse",
        "document__organization", "document__comment", "code", "product", "quantity",
    ).iterator(chunk_size=CHUNK):
        qty = _dec(row["quantity"])
        if qty > 0:
            records.append(OutboundRecord(
                sortkey=(row["document__date"], 1, row["document__number"], row["code"]),
                code=row["code"], date=row["document__date"], number=row["document__number"],
                source=STOCKOUT, qty=qty, is_sale=False, product=row["product"],
                warehouse=row["document__warehouse"], organization=row["document__organization"],
                comment=row["document__comment"],
            ))

    # ... and «Списание на расходы» (transfer write-off to expenses). «Склад» is the
    # transfer's source warehouse (warehouse_to is meaningless for a write-off).
    wo_qs = TransferLine.objects.filter(document__operation_type=Transfer.WRITEOFF)
    if code:
        wo_qs = wo_qs.filter(code=code)
    for row in wo_qs.values(
        "document__number", "document__date", "document__warehouse_from",
        "document__organization", "document__comment", "code", "product", "quantity",
    ).iterator(chunk_size=CHUNK):
        qty = _dec(row["quantity"])
        if qty > 0:
            records.append(OutboundRecord(
                sortkey=(row["document__date"], 2, row["document__number"], row["code"]),
                code=row["code"], date=row["document__date"], number=row["document__number"],
                source=WRITEOFF, qty=qty, is_sale=False, product=row["product"],
                warehouse=row["document__warehouse_from"], organization=row["document__organization"],
                comment=row["document__comment"],
            ))

    records.sort(key=lambda r: r.sortkey)
    return records, sale_no_code


# ---- kitting «Комплектация запасов» ----------------------------------------

def assemble_transforms():
    """Build the kitting :class:`~reports.costing.Transform`s for the FULL FIFO
    replay, ordered by (date, document-number) and ranked by that order. «Сборка»
    consumes the ``items`` components and produces the kit (document level); «Разборка»
    consumes the kit and produces the components. ``compute_cogs`` replays these
    between inbound lots and outbound draws so a built kit gets the exact FIFO cost of
    the components consumed to make it. The per-product audit does NOT use these — it
    reads the materialized lot costs via :func:`kitting_for_code`."""
    docs = list(Kitting.objects.values(
        "id", "number", "date", "operation_type", "kit_code", "kit_quantity",
    ))
    lines_by_doc = defaultdict(list)
    for row in KittingLine.objects.values("document_id", "code", "quantity").iterator(chunk_size=CHUNK):
        q = _dec(row["quantity"])
        if row["code"] and q > 0:
            lines_by_doc[row["document_id"]].append((row["code"], q))

    docs.sort(key=lambda d: (d["date"], d["number"], d["id"]))
    transforms = []
    for rank, d in enumerate(docs):
        comps = tuple(lines_by_doc.get(d["id"], ()))
        kit = (d["kit_code"], _dec(d["kit_quantity"]))
        is_assembly = d["operation_type"] == Kitting.ASSEMBLY
        consume, produce = ((comps, (kit,)) if is_assembly else ((kit,), comps))
        if not comps or not kit[0] or kit[1] <= 0:
            continue  # need a valid kit and at least one component on both sides
        label = ("Сборка" if is_assembly else "Разборка") + f" {d['number']}"
        transforms.append(Transform(
            date=d["date"], rank=rank, consume=tuple(consume), produce=tuple(produce),
            ref=label, is_assembly=is_assembly,
        ))
    return transforms


def kitting_for_code(code):
    """Return ``(inbound, outbound)`` kitting movements for ONE product, for the
    per-product cost-audit. Inbound = lots this code was produced as, taken from the
    materialized :class:`~reports.models.KittingLotCost` (the cost the full replay
    assigned). Outbound = write-offs where this code was consumed by a kitting
    document (a component of a «Сборка», or the kit of a «Разборка»), costed from the
    code's own lots like any write-off. The sub-order places a produced lot after the
    day's receipts and a consumption before the day's sales — matching the full run's
    inbound → transform → outbound ordering. Empty until ``compute_cogs`` has run."""
    inbound, outbound = [], []
    for row in KittingLotCost.objects.filter(code=code).values(
        "number", "date", "is_assembly", "quantity", "cost",
    ).iterator(chunk_size=CHUNK):
        label = "Сборка" if row["is_assembly"] else "Разборка"
        inbound.append(InboundRecord(
            sortkey=(row["date"], 2, row["number"], code), code=code, date=row["date"],
            number=row["number"], source=KITTING, qty=_dec(row["quantity"]),
            cost=_dec(row["cost"]), base=_dec(row["cost"]), operation_type=label,
        ))

    comp_qs = KittingLine.objects.filter(
        code=code, document__operation_type=Kitting.ASSEMBLY,
    ).values("document__number", "document__date", "quantity")
    for row in comp_qs.iterator(chunk_size=CHUNK):
        qty = _dec(row["quantity"])
        if qty > 0:
            outbound.append(OutboundRecord(
                sortkey=(row["document__date"], -1, row["document__number"], code),
                code=code, date=row["document__date"], number=row["document__number"],
                source=KITTING, qty=qty, is_sale=False,
            ))

    kit_qs = Kitting.objects.filter(
        kit_code=code, operation_type=Kitting.DISASSEMBLY,
    ).values("number", "date", "kit_quantity")
    for row in kit_qs.iterator(chunk_size=CHUNK):
        qty = _dec(row["kit_quantity"])
        if qty > 0:
            outbound.append(OutboundRecord(
                sortkey=(row["date"], -1, row["number"], code),
                code=code, date=row["date"], number=row["number"],
                source=KITTING, qty=qty, is_sale=False,
            ))
    return inbound, outbound


# ---- inventory movement report ---------------------------------------------

def assemble_inventory_postings(code=None):
    """Return «Оприходование» (inventory-count surplus — ``StockAdjustment``
    ``direction=in``) movements aggregated per ``(number, date, code)``, for the
    inventory movement report. Unlike the write-offs — whose cost the FIFO replay
    computes — a posting is valued directly by the 1С feed, so each row carries the
    summed ``quantity`` and the summed feed ``value`` (Σ ``line_sum``) alongside
    number/date/code/product/warehouse/organization. ``code`` restricts to one
    product. (The write-off side of the report comes from the FIFO replay via
    :class:`~reports.costing.WriteoffCost`, keyed back to the records built in
    :func:`assemble_outbound`.)"""
    agg = {}
    qs = StockAdjustmentLine.objects.filter(document__direction=StockAdjustment.INFLOW)
    if code:
        qs = qs.filter(code=code)
    for row in qs.values(
        "document__number", "document__date", "document__warehouse",
        "document__organization", "document__comment", "code", "product",
        "quantity", "line_sum",
    ).iterator(chunk_size=CHUNK):
        key = (row["document__number"], row["document__date"], row["code"])
        rec = agg.get(key)
        if rec is None:
            rec = agg[key] = {
                "number": row["document__number"], "date": row["document__date"],
                "code": row["code"], "product": row["product"],
                "warehouse": row["document__warehouse"],
                "organization": row["document__organization"],
                "comment": row["document__comment"],
                "quantity": Decimal("0"), "value": Decimal("0"),
            }
        rec["quantity"] += _dec(row["quantity"])
        rec["value"] += _dec(row["line_sum"])
        if not rec["product"] and row["product"]:
            rec["product"] = row["product"]
    return [r for r in agg.values() if r["quantity"] > 0]
