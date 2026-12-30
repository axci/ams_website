"""Tests for the FIFO profit/stock assembly.

Six areas:

* **Orphaned sales corrections** — a «Корректировка реализации» of a sale absent from
  our mirror (an un-posted «не проведён» «Расходная накладная») was silently dropped,
  leaving on-hand short (the УТ000014998 / «Корректировка 24» case: 10 шт missing).
  :func:`reports.cogs_assembly.orphan_sales_corrections` now applies them standalone.

* **Receipt corrections at their own date** — every «Корректировка поступления» posts a
  stock move on the CORRECTION's own date (a quantity cut → write-off, a raise → stock-in)
  instead of folding back into the corrected receipt's lot. Folding moved the delta
  retroactively and reported the intervening sales with zero cost; dating it to the
  correction (as 1С does — the УТ000003091 case: «Корректировка 43 (вх. УТ000001426)»
  removes 69 шт on 2024-12-10) keeps those sales costed. This covers both a correction of
  a posted receipt and one of an absent («не проведён») receipt the feed never served
  (:func:`reports.cogs_assembly.receipt_corrections`).

* **Commission revenue from «Отчёт комиссионера»** — consigned goods are recognized as
  sold when the agent reports them (Option A): «Передача на комиссию» and «Возврат от
  комиссионера» are stock-neutral (goods stay in the FIFO pool), «Выкуп комиссионером»
  is revenue, and «Отчёт комиссионера» `items` are the actual sales drawing FIFO.

* **Inventory movement report** — «Оприходование» (valued by the 1С feed) and the
  write-offs «Списание» / «Списание на расходы» (valued at FIFO cost) are materialized
  into :class:`reports.models.InventoryMovement` by ``compute_cogs``; plain «Перемещение»
  is cost-neutral and not recorded (:func:`reports.cogs_assembly.assemble_inventory_postings`,
  :class:`reports.costing.WriteoffCost`).

* **Add-on cost in COGS, by month** — the add-on portion of a receipt lot's landed cost
  (the receipt's own expense lines + «Дополнительные расходы» documents) is threaded
  through the FIFO replay (and kitting) so each sale exposes it, then aggregated by month
  of sale into :class:`reports.models.ExtraCostInCogs` by ``compute_cogs``.

* **Ozon sales profit** — the uploaded Ozon «Отчёт по начислениям» is parsed and stored
  (:func:`reports.ozon_report.parse_ozon_workbook` / ``store_report``), then per product
  ``ozon_net`` (Σ all accruals — revenue minus Ozon fees) minus ``cogs`` = ``profit`` is
  materialized into :class:`reports.models.OzonSaleProfit` (``compute_report``). COGS is the
  product's Ozon units valued at the profit report's own period unit cost
  (:func:`reports.ozon_report.period_cogs_by_code`, reading ``ProfitEntry``), so the Ozon
  report reconciles with «Отчёт прибыли (FIFO)» instead of drawing the oldest lots.
  Account-level rows (без артикула) are excluded from the P&L; a product with no costed
  profit line surfaces ``shortfall_qty``; re-uploading a period replaces it. A sold набор
  (bundle) with no cost of its own is costed from its components via an uploaded «состав
  наборов» (:func:`reports.ozon_report.parse_bundle_workbook`, :class:`reports.models.
  OzonBundle`).
"""
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO

import openpyxl

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from reports.cogs_assembly import (
    PURCHASE,
    RETURN_FROM_COMMISSION,
    assemble_inventory_postings,
    orphan_sales_corrections,
    receipt_corrections,
)
from reports.costing import Draw, Lot, Transform, WriteoffCost, run_average, run_fifo
from reports.inventory_report import build_inventory_rows, is_prior_year_loss
from reports.models import (
    AddExpense,
    AddExpenseLine,
    AvgProfitEntry,
    AvgProfitProductYear,
    CommissionReport,
    CommissionReportLine,
    ExtraCostInCogs,
    InventoryMovement,
    OpeningBalance,
    OpeningBalanceLine,
    OzonAccrual,
    OzonAdSpend,
    OzonBundle,
    OzonReport,
    OzonSaleProfit,
    ProfitEntry,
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
from reports.product_ledger import build_product_ledger
from reports.profit_report import build_profit_rows
from reports.ozon_report import (
    account_level_breakdown,
    account_level_fees_total,
    ad_spend_by_code,
    compute_report as compute_ozon_report,
    parse_bundle_workbook,
    parse_ozon_ad_workbook,
    parse_ozon_workbook,
    store_ad_spend,
    store_bundles,
    store_report as store_ozon_report,
)
from django.core.files.uploadedfile import SimpleUploadedFile

CODE = "УТ000014998"


def _opening(code=CODE, qty="100", value="1000", d=date(2024, 10, 31)):
    ob = OpeningBalance.objects.create(number="ВНО-1", date=d, amount=Decimal(value))
    OpeningBalanceLine.objects.create(
        document=ob, code=code, quantity=Decimal(qty), line_sum=Decimal(value),
    )
    return ob


def _sale(number, d, qty, line_sum, operation_type=Sale.SALE, code=CODE):
    sale = Sale.objects.create(
        number=number, date=d, operation_type=operation_type, amount=Decimal(line_sum),
    )
    SaleLine.objects.create(
        document=sale, code=code, quantity=Decimal(qty), line_sum=Decimal(line_sum),
    )
    return sale


def _correction(number, d, corrected_number, corrected_date, qty, qty_before,
                line_sum="0", sum_before="0", code=CODE):
    doc = SalesCorrection.objects.create(
        number=number, date=d, corrected_type=SalesCorrection.CORRECTED_SALE,
        corrected_number=corrected_number, corrected_date=corrected_date,
        operation_type="Исправление в первичных документах",
    )
    SalesCorrectionLine.objects.create(
        document=doc, code=code, quantity=Decimal(qty), quantity_before=Decimal(qty_before),
        line_sum=Decimal(line_sum), sum_before=Decimal(sum_before),
    )
    return doc


def _commission_report(number, d, items, operation_type=CommissionReport.SALE_RETURN):
    """`items` is a list of (code, quantity, line_sum) — signs as stored (a folded
    return is already negative)."""
    doc = CommissionReport.objects.create(
        number=number, date=d, operation_type=operation_type,
        amount=sum((Decimal(s) for _c, _q, s in items), Decimal("0")),
    )
    for c, q, s in items:
        CommissionReportLine.objects.create(
            document=doc, code=c, quantity=Decimal(q), line_sum=Decimal(s),
        )
    return doc


def _return_from_commission(number, d, qty, line_sum, code=CODE):
    rc = Receipt.objects.create(
        number=number, date=d, operation_type=RETURN_FROM_COMMISSION, amount=Decimal(line_sum),
    )
    ReceiptLine.objects.create(
        receipt=rc, is_expense=False, code=code, quantity=Decimal(qty),
        line_sum=Decimal(line_sum), price=Decimal("0"),
    )
    return rc


def _receipt(number, d, qty, line_sum, operation_type=PURCHASE, code=CODE):
    rc = Receipt.objects.create(
        number=number, date=d, operation_type=operation_type, amount=Decimal(line_sum),
    )
    ReceiptLine.objects.create(
        receipt=rc, is_expense=False, code=code, quantity=Decimal(qty),
        line_sum=Decimal(line_sum), price=Decimal("0"),
    )
    return rc


def _receipt_correction(number, d, corrected_number, corrected_date, qty, qty_before,
                        line_sum="0", sum_before="0", code=CODE):
    doc = ReceiptCorrection.objects.create(
        number=number, date=d, corrected_type=ReceiptCorrection.CORRECTED_RECEIPT,
        corrected_number=corrected_number, corrected_date=corrected_date,
        operation_type="Корректировка по согласованию сторон",
    )
    ReceiptCorrectionLine.objects.create(
        document=doc, is_expense=False, code=code,
        quantity=Decimal(qty), quantity_before=Decimal(qty_before),
        line_sum=Decimal(line_sum), sum_before=Decimal(sum_before),
    )
    return doc


class OrphanSalesCorrectionTests(TestCase):
    def test_reversal_of_absent_sale_returns_to_stock_at_avg_cost(self):
        """«Корректировка 24»-style case: the corrected «Расходная накладная» is absent,
        quantity cut 10→0 → 10 units return to stock, valued at average landed cost."""
        _opening(qty="100", value="1000")  # avg unit cost = 10
        _correction(
            number="00НФ-000024", d=date(2024, 11, 21),
            corrected_number="00НФ-002322", corrected_date=date(2024, 10, 30),
            qty="0", qty_before="10",
        )

        orphan = orphan_sales_corrections(code=CODE)
        self.assertEqual(
            orphan, {("00НФ-000024", date(2024, 11, 21), CODE): [Decimal("-10"), Decimal("0")]},
        )

        s = build_product_ledger(CODE)["summary"]
        self.assertEqual(s["salecorr_in_qty"], Decimal("10"))
        self.assertEqual(s["salecorr_in_val"], Decimal("100"))   # 10 × avg 10
        self.assertEqual(s["in_qty"], Decimal("110"))            # counted in «Итого приход»
        self.assertEqual(s["leftover_qty"], Decimal("110"))      # 100 opening + 10 back

    def test_increase_on_absent_sale_becomes_extra_sale(self):
        """A positive delta on an absent sale → extra units leave as a revenue sale."""
        _opening(qty="100", value="1000")  # avg unit cost = 10
        _correction(
            number="00НФ-000050", d=date(2024, 11, 25),
            corrected_number="00НФ-002500", corrected_date=date(2024, 11, 1),
            qty="3", qty_before="0", line_sum="150", sum_before="0",
        )

        s = build_product_ledger(CODE)["summary"]
        self.assertEqual(s["salecorr_in_qty"], Decimal("0"))
        self.assertEqual(s["sold_qty"], Decimal("3"))
        self.assertEqual(s["revenue"], Decimal("150"))
        self.assertEqual(s["cogs"], Decimal("30"))               # 3 × avg 10
        self.assertEqual(s["leftover_qty"], Decimal("97"))       # 100 − 3

    def test_correction_of_existing_revenue_sale_folds_not_doubled(self):
        """When the corrected sale IS in our books it folds into that draw as before —
        it must NOT also be applied standalone."""
        _opening(qty="100", value="1000")
        _sale("00НФ-000100", date(2024, 11, 5), qty="10", line_sum="500")
        _correction(
            number="00НФ-000101", d=date(2024, 11, 10),
            corrected_number="00НФ-000100", corrected_date=date(2024, 11, 5),
            qty="5", qty_before="10", line_sum="250", sum_before="500",
        )

        self.assertEqual(orphan_sales_corrections(code=CODE), {})  # not an orphan

        s = build_product_ledger(CODE)["summary"]
        self.assertEqual(s["salecorr_in_qty"], Decimal("0"))
        self.assertEqual(s["sold_qty"], Decimal("5"))             # 10 folded down to 5
        self.assertEqual(s["revenue"], Decimal("250"))
        self.assertEqual(s["leftover_qty"], Decimal("95"))        # 100 − 5, not 100−5+5


class ReceiptCorrectionTests(TestCase):
    def test_reduction_on_absent_receipt_removes_from_stock(self):
        """УТ000003091 / «Корректировка 43 (вх. УТ000001426)» case: the corrected «Приходная
        накладная (не проведён)» is absent, quantity cut 200→131 → 69 units leave the pool
        as a write-off (no revenue), at the correction's own date."""
        _opening(qty="200", value="2000")  # avg unit cost = 10
        _receipt_correction(
            number="00НФ-000043", d=date(2024, 12, 10),
            corrected_number="00НФ-000491", corrected_date=date(2024, 8, 7),
            qty="131", qty_before="200",
        )

        rcorr = receipt_corrections(code=CODE)
        self.assertEqual(
            rcorr, {("00НФ-000043", date(2024, 12, 10), CODE): [Decimal("-69"), Decimal("0")]},
        )

        data = build_product_ledger(CODE)
        s = data["summary"]
        self.assertEqual(s["rcorr_out_qty"], Decimal("69"))
        self.assertEqual(s["writeoff_qty"], Decimal("69"))        # counted among write-offs
        self.assertEqual(s["revenue"], Decimal("0"))              # a write-off, not a sale
        self.assertEqual(s["leftover_qty"], Decimal("131"))       # 200 − 69
        self.assertIn(
            "Корректировка поступления (списание)",
            [ev["doc_type"] for ev in data["events"] if ev["kind"] == "out"],
        )

    def test_increase_on_absent_receipt_adds_to_stock(self):
        """A positive delta on an absent receipt → extra goods enter the pool, valued at
        the correction's own sum delta."""
        _opening(qty="100", value="1000")
        _receipt_correction(
            number="00НФ-000055", d=date(2024, 12, 12),
            corrected_number="00НФ-000492", corrected_date=date(2024, 8, 8),
            qty="15", qty_before="10", line_sum="300", sum_before="200",  # +5 units, +100 value
        )

        s = build_product_ledger(CODE)["summary"]
        self.assertEqual(s["rcorr_in_qty"], Decimal("5"))
        self.assertEqual(s["rcorr_in_val"], Decimal("100"))       # sum delta 300 − 200
        self.assertEqual(s["in_qty"], Decimal("105"))             # counted in «Итого приход»
        self.assertEqual(s["leftover_qty"], Decimal("105"))       # 100 + 5

    def test_correction_of_existing_receipt_applies_on_own_date(self):
        """A correction of a receipt that IS in our books is no longer folded into that
        lot — it posts a standalone stock move on the correction's own date. The receipt
        keeps its original quantity; the final balance is unchanged (50 + 20 − 8 = 62),
        only the timing of the −8 differs (which is what keeps intervening sales costed —
        see test_decrease_after_sale_keeps_sale_costed)."""
        _opening(qty="50", value="500")
        _receipt("00НФ-000600", date(2024, 11, 5), qty="20", line_sum="200")
        _receipt_correction(
            number="00НФ-000601", d=date(2024, 11, 10),
            corrected_number="00НФ-000600", corrected_date=date(2024, 11, 5),
            qty="12", qty_before="20", line_sum="120", sum_before="200",  # receipt 20 → 12
        )

        self.assertEqual(
            receipt_corrections(code=CODE),
            {("00НФ-000601", date(2024, 11, 10), CODE): [Decimal("-8"), Decimal("-80")]},
        )

        s = build_product_ledger(CODE)["summary"]
        self.assertEqual(s["purchase_qty"], Decimal("20"))        # receipt stays 20, not folded to 12
        self.assertEqual(s["rcorr_out_qty"], Decimal("8"))        # −8 posts as a write-off
        self.assertEqual(s["rcorr_in_qty"], Decimal("0"))
        self.assertEqual(s["leftover_qty"], Decimal("62"))        # 50 + 20 − 8

    def test_decrease_after_sale_keeps_sale_costed(self):
        """The reported «продажи без себестоимости» bug: a receipt is sold out, then a later
        «Корректировка поступления» cuts that receipt. Folding the −3 back to the receipt's
        date shrank the lot under the earlier sale, costing 3 units at zero. Dating the
        correction to itself keeps the sale fully costed; the −3 becomes a later write-off
        (which now finds no stock left to draw)."""
        _receipt("00НФ-000700", date(2024, 8, 7), qty="10", line_sum="1000")   # 10 @ 100
        _sale("00НФ-000800", date(2024, 9, 1), qty="10", line_sum="2000")      # sell all 10
        _receipt_correction(
            number="00НФ-000043", d=date(2024, 12, 10),
            corrected_number="00НФ-000700", corrected_date=date(2024, 8, 7),
            qty="7", qty_before="10",                                          # receipt 10 → 7
        )

        s = build_product_ledger(CODE)["summary"]
        self.assertEqual(s["shortfall_qty"], Decimal("0"))        # the sale is fully costed — the fix
        self.assertEqual(s["cogs"], Decimal("1000"))              # 10 × 100, not 7 × 100
        self.assertEqual(s["revenue"], Decimal("2000"))
        self.assertEqual(s["rcorr_out_qty"], Decimal("3"))        # the −3 posts later as a write-off
        self.assertEqual(s["writeoff_shortfall_qty"], Decimal("3"))  # nothing left for it to draw
        self.assertEqual(s["leftover_qty"], Decimal("0"))


class CommissionReportCostingTests(TestCase):
    def test_commission_item_is_revenue_sale_drawing_fifo(self):
        """«Отчёт комиссионера» item → a revenue sale that draws FIFO for its quantity."""
        _opening(qty="100", value="1000")  # avg unit cost = 10
        _commission_report("00НФ-000089", date(2026, 10, 31), [(CODE, "4", "2000")])

        data = build_product_ledger(CODE)
        s = data["summary"]
        self.assertEqual(s["sold_qty"], Decimal("4"))
        self.assertEqual(s["revenue"], Decimal("2000"))
        self.assertEqual(s["cogs"], Decimal("40"))               # 4 × avg 10
        self.assertEqual(s["leftover_qty"], Decimal("96"))       # 100 − 4
        self.assertIn(
            "Продажа (отчёт комиссионера)",
            [ev["doc_type"] for ev in data["events"] if ev["kind"] == "out"],
        )

    def test_peredacha_na_komissiyu_is_stock_neutral(self):
        """«Передача на комиссию» is no longer a revenue sale — it draws nothing, so the
        consigned goods stay in the pool until the agent reports them sold."""
        _opening(qty="100", value="1000")
        _sale("00НФ-000300", date(2026, 10, 15), qty="30", line_sum="9000",
              operation_type=Sale.COMMISSION)

        s = build_product_ledger(CODE)["summary"]
        self.assertEqual(s["sold_qty"], Decimal("0"))
        self.assertEqual(s["revenue"], Decimal("0"))
        self.assertEqual(s["leftover_qty"], Decimal("100"))

    def test_vozvrat_ot_komissionera_is_stock_neutral(self):
        """«Возврат от комиссионера» no longer re-enters stock (the goods never left the
        pool), so on-hand is unchanged by it."""
        _opening(qty="100", value="1000")
        _return_from_commission("ПР-000001", date(2026, 10, 20), qty="5", line_sum="1500")

        s = build_product_ledger(CODE)["summary"]
        self.assertEqual(s["retcomm_qty"], Decimal("0"))
        self.assertEqual(s["leftover_qty"], Decimal("100"))

    def test_buyout_is_revenue_sale(self):
        """«Выкуп комиссионером» now counts as a revenue sale (it was excluded before)."""
        _opening(qty="100", value="1000")  # avg unit cost = 10
        _sale("00НФ-000200", date(2026, 10, 8), qty="7", line_sum="3500",
              operation_type=Sale.BUYOUT)

        s = build_product_ledger(CODE)["summary"]
        self.assertEqual(s["sold_qty"], Decimal("7"))
        self.assertEqual(s["revenue"], Decimal("3500"))
        self.assertEqual(s["cogs"], Decimal("70"))               # 7 × avg 10
        self.assertEqual(s["leftover_qty"], Decimal("93"))       # 100 − 7

    def test_report_returns_net_against_items(self):
        """A report's `returns` fold in as negative lines; `services` (fee) is ignored."""
        from reports.management.commands.sync_commissionreport import build_objects

        rows = [{
            "number": "00НФ-000090", "date": "2026-11-30", "operationType": "Продажа и возврат",
            "items": [{"code": CODE, "quantity": 5, "sum": 2500}],
            "returns": [{"code": CODE, "quantity": 2, "sum": 1000}],
            "services": [{"sum": 300}],
        }]
        pairs, skipped = build_objects(rows)
        self.assertEqual(skipped, 0)
        doc, lines = pairs[0]
        self.assertEqual(sum(l["quantity"] for l in lines), Decimal("3"))   # 5 − 2
        self.assertEqual(sum(l["line_sum"] for l in lines), Decimal("1500"))  # 2500 − 1000
        self.assertEqual(doc.amount, Decimal("1500"))                        # services ignored

    def test_report_item_strips_code_whitespace(self):
        """1С pads codes with spaces (e.g. '012289     ') — they must be stripped so the
        line matches the cost side."""
        from reports.management.commands.sync_commissionreport import build_objects

        rows = [{
            "number": "00НФ-000091", "date": "2026-11-30",
            "items": [{"code": "012289     ", "quantity": 1, "sum": 972}],
        }]
        pairs, _skipped = build_objects(rows)
        self.assertEqual(pairs[0][1][0]["code"], "012289")


def _stock_adjustment(number, d, direction, lines, warehouse="Основной",
                      organization="ООО", comment=""):
    """`lines` = [(code, quantity, line_sum)]. For «Списание» (out) line_sum is 0."""
    doc = StockAdjustment.objects.create(
        direction=direction, number=number, date=d, warehouse=warehouse,
        organization=organization, comment=comment,
        amount=sum((Decimal(s) for _c, _q, s in lines), Decimal("0")),
    )
    for c, q, s in lines:
        StockAdjustmentLine.objects.create(
            document=doc, code=c, product=f"Товар {c}", quantity=Decimal(q),
            price=Decimal("0"), line_sum=Decimal(s),
        )
    return doc


def _transfer_writeoff(number, d, lines, warehouse="Основной", organization="ООО", comment=""):
    """«Списание на расходы» — `lines` = [(code, quantity)] (the feed has no value)."""
    doc = Transfer.objects.create(
        operation_type=Transfer.WRITEOFF, number=number, date=d,
        warehouse_from=warehouse, organization=organization, comment=comment,
    )
    for c, q in lines:
        TransferLine.objects.create(
            document=doc, code=c, product=f"Товар {c}", quantity=Decimal(q),
        )
    return doc


class InventoryMovementReportTests(TestCase):
    """The inventory movement report: «Оприходование» valued by the feed, «Списание» and
    «Списание на расходы» valued at FIFO cost, materialized by compute_cogs."""

    def test_run_fifo_emits_writeoff_cost(self):
        """The optional writeoff_out collector gets one WriteoffCost per write-off draw,
        with the FIFO cost and the uncosted shortfall; the sales path is unaffected."""
        lots = [Lot(code=CODE, date=date(2024, 8, 1), rank=0, qty=Decimal("100"), cost=Decimal("1000"))]
        draws = [
            Draw(code=CODE, date=date(2024, 8, 10), rank=0, qty=Decimal("15"), is_sale=False),
            Draw(code="NOLOT", date=date(2024, 8, 11), rank=1, qty=Decimal("4"), is_sale=False),
        ]
        wo = []
        _results, stats = run_fifo(lots, draws, writeoff_out=wo)
        self.assertEqual(len(wo), 2)
        self.assertTrue(all(isinstance(w, WriteoffCost) for w in wo))
        by_code = {w.code: w for w in wo}
        self.assertEqual(by_code[CODE].cost, Decimal("150.00"))      # 15 × 10
        self.assertEqual(by_code[CODE].shortfall, Decimal("0"))
        self.assertEqual(by_code["NOLOT"].cost, Decimal("0.00"))
        self.assertEqual(by_code["NOLOT"].shortfall, Decimal("4"))   # no lot
        self.assertEqual(stats.writeoff_cost, Decimal("150.00"))

    def test_postings_aggregate_per_document_code(self):
        """assemble_inventory_postings sums a document's lines of the same code into one
        row with the feed value; only «Оприходование» (direction=in) is included."""
        _stock_adjustment("ОПР-1", date(2024, 8, 5), StockAdjustment.INFLOW,
                          [(CODE, "12", "180"), (CODE, "8", "120")])
        _stock_adjustment("СП-1", date(2024, 8, 6), StockAdjustment.OUTFLOW, [(CODE, "5", "0")])
        postings = assemble_inventory_postings()
        self.assertEqual(len(postings), 1)   # the OUTFLOW doc is excluded
        p = postings[0]
        self.assertEqual((p["number"], p["code"]), ("ОПР-1", CODE))
        self.assertEqual(p["quantity"], Decimal("20"))
        self.assertEqual(p["value"], Decimal("300"))

    def test_compute_cogs_materializes_movements(self):
        """End-to-end: compute_cogs records a posting (feed value) and both write-off
        kinds (FIFO cost), and the summary rolls them up per code."""
        _receipt("00НФ-000600", date(2024, 8, 1), qty="100", line_sum="1000")   # unit 10
        _stock_adjustment("ОПР-1", date(2024, 8, 5), StockAdjustment.INFLOW, [(CODE, "20", "300")])
        _stock_adjustment("СП-1", date(2024, 8, 10), StockAdjustment.OUTFLOW, [(CODE, "15", "0")])
        _transfer_writeoff("ПЕР-1", date(2024, 8, 15), [(CODE, "10")])

        call_command("compute_cogs", stdout=StringIO())

        rows = {(m.movement_type, m.number): m for m in InventoryMovement.objects.all()}
        self.assertEqual(len(rows), 3)
        post = rows[(InventoryMovement.POSTING, "ОПР-1")]
        self.assertEqual((post.quantity, post.value), (Decimal("20"), Decimal("300")))
        self.assertEqual((post.warehouse, post.organization), ("Основной", "ООО"))
        wos = rows[(InventoryMovement.WRITEOFF_STOCK, "СП-1")]
        self.assertEqual((wos.quantity, wos.value, wos.shortfall_qty),
                         (Decimal("15"), Decimal("150"), Decimal("0")))   # 15 × 10
        woe = rows[(InventoryMovement.WRITEOFF_EXPENSE, "ПЕР-1")]
        self.assertEqual((woe.quantity, woe.value, woe.shortfall_qty),
                         (Decimal("10"), Decimal("100"), Decimal("0")))   # 10 × 10

        srows, totals, _meta = build_inventory_rows({})
        srow = next(r for r in srows if r["code"] == CODE)
        self.assertEqual(srow["post_val"], Decimal("300"))
        self.assertEqual(srow["wos_val"], Decimal("150"))
        self.assertEqual(srow["woe_val"], Decimal("100"))
        self.assertEqual(totals["shortfall"], Decimal("0"))

    def test_writeoff_without_lot_reports_shortfall(self):
        """A «Списание» of a product with no stock is costed 0 and flagged as shortfall."""
        _stock_adjustment("СП-2", date(2024, 8, 10), StockAdjustment.OUTFLOW, [(CODE, "7", "0")])
        call_command("compute_cogs", stdout=StringIO())
        m = InventoryMovement.objects.get(movement_type=InventoryMovement.WRITEOFF_STOCK)
        self.assertEqual((m.quantity, m.value, m.shortfall_qty),
                         (Decimal("7"), Decimal("0"), Decimal("7")))

    def test_plain_transfer_not_recorded(self):
        """Plain «Перемещение» (warehouse→warehouse) is cost-neutral — no movement row."""
        _receipt("00НФ-000700", date(2024, 8, 1), qty="50", line_sum="500")
        t = Transfer.objects.create(
            operation_type=Transfer.TRANSFER, number="ПРМ-1", date=date(2024, 8, 9),
            warehouse_from="A", warehouse_to="B",
        )
        TransferLine.objects.create(document=t, code=CODE, quantity=Decimal("5"))
        call_command("compute_cogs", stdout=StringIO())
        self.assertEqual(InventoryMovement.objects.count(), 0)

    def test_is_prior_year_loss_matching(self):
        """The «убыт…прошл» rule matches wording variants, case-insensitively."""
        self.assertTrue(is_prior_year_loss("Списание убытков прошлых лет"))
        self.assertTrue(is_prior_year_loss("УБЫТОК ПРОШЛОГО ГОДА"))
        self.assertTrue(is_prior_year_loss("убытки прошлых периодов"))
        self.assertFalse(is_prior_year_loss("обычное списание брака"))
        self.assertFalse(is_prior_year_loss(""))
        self.assertFalse(is_prior_year_loss(None))

    def test_prior_year_loss_split_into_own_category(self):
        """A write-off whose comment says «убытки прошлых лет» is flagged and pulled into
        its own category (both kinds), out of the ordinary «Списание» / «Списание на
        расходы» figures."""
        _receipt("00НФ-000800", date(2024, 8, 1), qty="100", line_sum="1000")   # unit 10
        _stock_adjustment("СП-A", date(2024, 8, 10), StockAdjustment.OUTFLOW,
                          [(CODE, "4", "0")])                                     # ordinary
        _stock_adjustment("СП-B", date(2024, 8, 11), StockAdjustment.OUTFLOW,
                          [(CODE, "6", "0")], comment="Списание убытков прошлых лет")
        _transfer_writeoff("ПЕР-A", date(2024, 8, 12), [(CODE, "5")],
                           comment="убытки прошлых лет по инвентаризации")

        call_command("compute_cogs", stdout=StringIO())

        self.assertFalse(InventoryMovement.objects.get(number="СП-A").prior_year_loss)
        ply_stock = InventoryMovement.objects.get(number="СП-B")
        self.assertTrue(ply_stock.prior_year_loss)
        self.assertEqual(ply_stock.value, Decimal("60"))        # 6 × 10
        self.assertEqual(ply_stock.comment, "Списание убытков прошлых лет")
        ply_exp = InventoryMovement.objects.get(number="ПЕР-A")
        self.assertTrue(ply_exp.prior_year_loss)
        self.assertEqual(ply_exp.value, Decimal("50"))          # 5 × 10

        srows, totals, _meta = build_inventory_rows({})
        row = next(r for r in srows if r["code"] == CODE)
        self.assertEqual(row["wos_val"], Decimal("40"))         # only the ordinary СП-A (4×10)
        self.assertEqual(row["woe_val"], Decimal("0"))          # ПЕР-A is prior-year → excluded
        self.assertEqual(row["ply_val"], Decimal("110"))        # 60 + 50, both kinds combined
        self.assertEqual(totals["ply_val"], Decimal("110"))


def _movement(mtype, number, d, qty, value, shortfall="0", code=CODE):
    return InventoryMovement.objects.create(
        movement_type=mtype, number=number, date=d, code=code, product=f"Товар {code}",
        warehouse="Основной", organization="ООО", quantity=Decimal(qty),
        value=Decimal(value), shortfall_qty=Decimal(shortfall), computed_at=timezone.now(),
    )


class InventoryReportAdminViewTests(TestCase):
    """The admin report view + templates + .xlsx export render (on SQLite, no 1С data)."""

    def setUp(self):
        user = get_user_model().objects.create_superuser("admin", "a@example.com", "pw")
        self.client = Client()
        self.client.force_login(user)
        self.url = reverse("admin:reports_inventory_report")

    def test_report_page_renders_empty_form(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Товар (код или название)")  # the filter form always shows

    def test_report_page_renders_summary_with_data(self):
        _movement(InventoryMovement.POSTING, "ОПР-1", date(2024, 8, 5), "20", "300")
        _movement(InventoryMovement.WRITEOFF_STOCK, "СП-1", date(2024, 8, 10), "15", "150")
        resp = self.client.get(self.url, {"all_products": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, CODE)           # the product summary row
        self.assertContains(resp, "300.00")       # posting value formatted

    def test_xlsx_export(self):
        _movement(InventoryMovement.POSTING, "ОПР-1", date(2024, 8, 5), "2", "20")
        resp = self.client.get(self.url, {"all_products": "1", "format": "xlsx"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        self.assertTrue(resp["Content-Disposition"].endswith('.xlsx"'))

        # The summary sheet carries the product code in its own column (A), separate
        # from the product name (B).
        wb = openpyxl.load_workbook(BytesIO(resp.content))
        ws = wb["Сводка"]
        self.assertEqual(ws["A3"].value, "Код")
        self.assertEqual(ws["B3"].value, "Номенклатура")
        self.assertEqual(ws["A4"].value, CODE)
        self.assertEqual(ws["B4"].value, f"Товар {CODE}")


def _receipt_with_extra(number, d, qty, goods_sum, internal_exp="0", code=CODE):
    """A purchase receipt with a goods line plus an optional internal expense line
    (``is_expense=True``, e.g. freight booked on the приходная накладная itself)."""
    rc = Receipt.objects.create(
        number=number, date=d, operation_type=PURCHASE,
        amount=Decimal(goods_sum) + Decimal(internal_exp),
    )
    ReceiptLine.objects.create(
        receipt=rc, is_expense=False, code=code, quantity=Decimal(qty),
        line_sum=Decimal(goods_sum), price=Decimal("0"),
    )
    if Decimal(internal_exp) != 0:
        ReceiptLine.objects.create(
            receipt=rc, is_expense=True, code="", quantity=Decimal("0"),
            line_sum=Decimal(internal_exp), price=Decimal("0"),
        )
    return rc


def _add_expense(number, d, amount, receipt_number, receipt_date, code=CODE):
    """A «Дополнительные расходы» document attaching ``amount`` of freight to a receipt
    line, keyed by (receipt_number, receipt_date, code)."""
    doc = AddExpense.objects.create(number=number, date=d, amount=Decimal(amount))
    AddExpenseLine.objects.create(
        document=doc, is_expense=False, code=code, receipt_number=receipt_number,
        receipt_date=receipt_date, line_sum=Decimal("1000"), quantity=Decimal("0"),
    )
    return doc


class AddExpenseInCogsTests(TestCase):
    """The add-on («Дополнительные расходы» + receipt expense lines) portion of a lot's
    landed cost is threaded through the FIFO replay and aggregated into
    :class:`ExtraCostInCogs` by month of sale."""

    def test_engine_extra_cogs_is_proportional(self):
        """A sale's ``extra_cogs`` is the add-on share of the lots it draws."""
        lots = [Lot(code=CODE, date=date(2024, 8, 1), rank=0, qty=Decimal("100"),
                    cost=Decimal("1200"), extra=Decimal("200"))]  # unit 12, extra_unit 2
        draws = [Draw(code=CODE, date=date(2024, 8, 10), rank=0, qty=Decimal("25"),
                      is_sale=True, uid=0)]
        results, _stats = run_fifo(lots, draws)
        self.assertEqual(results[0].cogs, Decimal("300.00"))       # 25 × 12
        self.assertEqual(results[0].extra_cogs, Decimal("50.00"))  # 25 × 2

    def test_engine_extra_threads_through_kitting(self):
        """A kit built from a freight-bearing component carries the add-on cost, so its
        sale reports it."""
        comp = Lot(code="COMP", date=date(2024, 8, 1), rank=0, qty=Decimal("10"),
                   cost=Decimal("100"), extra=Decimal("40"))
        tf = Transform(date=date(2024, 8, 2), rank=0,
                       consume=(("COMP", Decimal("10")),), produce=(("KIT", Decimal("5")),))
        draw = Draw(code="KIT", date=date(2024, 8, 3), rank=0, qty=Decimal("5"),
                    is_sale=True, uid=0)
        results, _stats = run_fifo([comp], [draw], transforms=[tf])
        self.assertEqual(results[0].cogs, Decimal("100.00"))        # all consumed cost
        self.assertEqual(results[0].extra_cogs, Decimal("40.00"))   # all consumed add-on

    def test_compute_cogs_splits_extra_by_month(self):
        """End-to-end: a lot's base + internal expense line + «Дополнительные расходы»
        freight is split across two sales in different months, add-on recognized in each
        sale's month."""
        # goods 1000 (100 ед.) + internal expense 100 + freight 200 → total 1300,
        # extra 300; unit 13, extra_unit 3.
        _receipt_with_extra("00НФ-000900", date(2024, 8, 1), qty="100",
                            goods_sum="1000", internal_exp="100")
        _add_expense("ДР-1", date(2024, 8, 2), amount="200",
                     receipt_number="00НФ-000900", receipt_date=date(2024, 8, 1))
        _sale("00НФ-001000", date(2024, 8, 10), qty="40", line_sum="2000")  # август
        _sale("00НФ-001001", date(2024, 9, 5), qty="60", line_sum="3000")   # сентябрь

        call_command("compute_cogs", stdout=StringIO())

        aug = ExtraCostInCogs.objects.get(year=2024, month=8)
        sep = ExtraCostInCogs.objects.get(year=2024, month=9)
        self.assertEqual(aug.extra_cogs, Decimal("120.00"))  # 40 × 3
        self.assertEqual(aug.cogs, Decimal("520.00"))        # 40 × 13
        self.assertEqual(sep.extra_cogs, Decimal("180.00"))  # 60 × 3
        self.assertEqual(sep.cogs, Decimal("780.00"))        # 60 × 13
        # The whole add-on (100 ед. sold) flows through and never exceeds COGS.
        self.assertEqual(aug.extra_cogs + sep.extra_cogs, Decimal("300.00"))
        self.assertLessEqual(aug.extra_cogs + sep.extra_cogs, aug.cogs + sep.cogs)


def _extra_month(year, month, extra, cogs):
    return ExtraCostInCogs.objects.create(
        year=year, month=month, extra_cogs=Decimal(extra), cogs=Decimal(cogs),
        computed_at=timezone.now(),
    )


class AddExpenseInCogsAdminViewTests(TestCase):
    """The monthly add-on-in-COGS admin report view + templates + .xlsx render."""

    def setUp(self):
        user = get_user_model().objects.create_superuser("admin2", "a2@example.com", "pw")
        self.client = Client()
        self.client.force_login(user)
        self.url = reverse("admin:reports_addexpense_cogs_report")

    def test_report_page_renders_without_data(self):
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Доп. расходы в себестоимости")  # the heading text

    def test_report_page_renders_months(self):
        _extra_month(2024, 8, "120", "520")
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Август")      # month name
        self.assertContains(resp, "120.00")       # add-on cost formatted

    def test_xlsx_export(self):
        _extra_month(2024, 8, "120", "520")
        resp = self.client.get(self.url, {"format": "xlsx"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        self.assertTrue(resp["Content-Disposition"].endswith('.xlsx"'))

        wb = openpyxl.load_workbook(BytesIO(resp.content))
        ws = wb["По месяцам"]
        self.assertEqual(ws["A3"].value, "Год")
        self.assertEqual(ws["C3"].value, "Доп. расходы в себест.")
        self.assertEqual(ws["A4"].value, 2024)


# --- Ozon sales profit report -----------------------------------------------

OZON_HEADER = [
    "ID начисления", "Дата начисления", "Группа услуг", "Тип начисления",
    "Артикул", "SKU", "Название товара", "Количество", "Сумма итого, руб.", "Схема работы",
]
CODE2 = "УТ000099999"  # a code that has no receipt lots / no profit line


def _profit_entry(code, d, qty, cogs, costed=None, revenue="0"):
    """A materialized FIFO profit line (``reports.ProfitEntry``). The Ozon report values
    the sold units at this line's unit cost (``cogs ÷ costed_qty``) for the period, so the
    two reports reconcile. ``costed`` defaults to ``qty`` (fully costed)."""
    return ProfitEntry.objects.create(
        sale_number=f"S-{code}-{d}", sale_date=d, code=code, product="",
        quantity=Decimal(qty), revenue=Decimal(revenue), cogs=Decimal(cogs),
        costed_qty=Decimal(costed if costed is not None else qty),
        shortfall_qty=Decimal("0"), profit=Decimal(revenue) - Decimal(cogs),
        computed_at=timezone.now(),
    )


def _ozon_row(charge_type, code="", qty="0", amount="0", product="", group="Продажи",
              d=date(2026, 12, 2), sku="", accrual_id="1", scheme="FBS"):
    return [accrual_id, d, group, charge_type, code, sku, product,
            float(Decimal(qty)), float(Decimal(amount)), scheme]


def _ozon_xlsx_bytes(rows, title="Период: 01.12.2026-27.12.2026"):
    """A minimal Ozon accruals workbook: title row 1, header row 2, then data rows."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Начисления"
    ws.append([title])
    ws.append(OZON_HEADER)
    for r in rows:
        ws.append(r)
    stream = BytesIO()
    wb.save(stream)
    return stream.getvalue()


# One product sold on Ozon (CODE — has a receipt lot), one product with no lots (CODE2),
# per-product fees, and an account-level ad charge with no Артикул.
def _sample_ozon_rows():
    # CODE carries SKU 111, CODE2 carries SKU 222 (the accruals' SKU→code map).
    return [
        _ozon_row("Сумма реализации", CODE, qty="10", amount="5000", product="Масло", sku="111"),
        _ozon_row("Вознаграждение за продажу", CODE, amount="-500", sku="111"),
        _ozon_row("Логистика", CODE, amount="-200", sku="111"),
        _ozon_row("Эквайринг", CODE, amount="-50", sku="111"),
        _ozon_row("Сумма реализации", CODE2, qty="3", amount="300", product="Фильтр", sku="222"),
        _ozon_row("Оплата за клик", "", amount="-1000", group="Реклама"),  # account-level
    ]


# Ad report («Аналитика продвижения»): SKU + «Расход, ₽», summed per SKU.
AD_HEADER = ["SKU", "Название товара", "Инструмент", "Расход, ₽", "Клики"]


def _ozon_ad_xlsx_bytes(spend_rows, title="Период: 01.12.2026 - 27.12.2026"):
    """spend_rows: list of (sku, product, spend). Title + header on a 'Statistics' sheet."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Statistics"
    ws.append([title])
    ws.append(AD_HEADER)
    for sku, product, spend in spend_rows:
        ws.append([sku, product, "Оплата за клик", float(Decimal(spend)), 0])
    stream = BytesIO()
    wb.save(stream)
    return stream.getvalue()


# Bundle composition «состав наборов»: a 1С grouping export — header + sub-header, then a
# bundle-header row («Это набор»=«Да»/«Нет») followed by its component rows (qty in col 3).
BUNDLE_HEADER = ["Набор", "Набор.Код", "Набор.Это набор", "Количество"]
BUNDLE_SUBHEADER = ["Номенклатура", "Номенклатура.Код"]


def _bundle_xlsx_bytes(groups):
    """groups: list of (bundle_code, bundle_name, flag, [(comp_code, comp_name, qty), …]).
    flag is «Да» (active set) or «Нет» (deprecated — dropped by the parser)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Лист_1"
    ws.append(BUNDLE_HEADER)
    ws.append(BUNDLE_SUBHEADER)
    for bcode, bname, flag, comps in groups:
        ws.append([bname, bcode, flag])
        for ccode, cname, qty in comps:
            ws.append([cname, ccode, None, float(Decimal(qty))])
    stream = BytesIO()
    wb.save(stream)
    return stream.getvalue()


def _bundle(bundle_code, components, bundle_product="Набор"):
    """Store a bundle composition directly. components: list of (component_code, qty)."""
    for code, qty in components:
        OzonBundle.objects.create(
            bundle_code=bundle_code, bundle_product=bundle_product,
            code=code, product="", quantity=Decimal(qty),
        )


class OzonParseTests(TestCase):
    """The workbook parser: header (name-based), period, rows."""

    def test_parse_period_and_rows(self):
        data = _ozon_xlsx_bytes(_sample_ozon_rows())
        (pf, pt), rows = parse_ozon_workbook(BytesIO(data))
        self.assertEqual(pf, date(2026, 12, 1))
        self.assertEqual(pt, date(2026, 12, 27))
        self.assertEqual(len(rows), 6)
        sale = next(r for r in rows if r["charge_type"] == "Сумма реализации" and r["code"] == CODE)
        self.assertEqual(sale["quantity"], Decimal("10.000"))
        self.assertEqual(sale["amount"], Decimal("5000.00"))
        self.assertEqual(sale["product"], "Масло")

    def test_column_order_independent(self):
        # Reversed header order: the parser maps by name, not position.
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Период: 01.12.2026-27.12.2026"])
        ws.append(list(reversed(OZON_HEADER)))
        ws.append(list(reversed(_ozon_row("Сумма реализации", CODE, qty="4", amount="99"))))
        stream = BytesIO()
        wb.save(stream)
        _period, rows = parse_ozon_workbook(BytesIO(stream.getvalue()))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["code"], CODE)
        self.assertEqual(rows[0]["amount"], Decimal("99.00"))
        self.assertEqual(rows[0]["quantity"], Decimal("4.000"))

    def test_missing_columns_raise(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Период: 01.12.2026-27.12.2026"])
        ws.append(["Что-то", "Другое"])  # no Артикул / Сумма итого
        ws.append(["a", "b"])
        stream = BytesIO()
        wb.save(stream)
        with self.assertRaises(ValueError):
            parse_ozon_workbook(BytesIO(stream.getvalue()))


class OzonComputeTests(TestCase):
    """Aggregation + COGS (from the profit report's unit cost) → OzonSaleProfit."""

    def setUp(self):
        # CODE's profit-report cost for the period: unit cost 10.00 (50.00 over 5 units).
        _profit_entry(CODE, date(2026, 12, 5), qty="5", cogs="50.00")
        (self.period, self.rows) = parse_ozon_workbook(BytesIO(_ozon_xlsx_bytes(_sample_ozon_rows())))
        self.report = store_ozon_report(self.period, "accruals.xlsx", self.rows)
        compute_ozon_report(self.report)

    def test_account_level_rows_stored_but_excluded(self):
        # The no-article ad row is stored raw…
        self.assertEqual(OzonAccrual.objects.filter(report=self.report, code="").count(), 1)
        self.assertEqual(account_level_fees_total(self.report), Decimal("-1000.00"))
        # …but gets no per-product profit row.
        self.assertFalse(OzonSaleProfit.objects.filter(report=self.report, code="").exists())

    def test_product_with_lots(self):
        p = OzonSaleProfit.objects.get(report=self.report, code=CODE)
        self.assertEqual(p.units, Decimal("10.000"))
        self.assertEqual(p.revenue, Decimal("5000.00"))
        self.assertEqual(p.commission, Decimal("-500.00"))
        self.assertEqual(p.logistics, Decimal("-200.00"))
        self.assertEqual(p.acquiring, Decimal("-50.00"))
        self.assertEqual(p.promotion, Decimal("0.00"))
        self.assertEqual(p.advertising, Decimal("0.00"))  # no ad report uploaded here
        # ozon_net = Σ accruals for the code (no advertising yet).
        self.assertEqual(p.ozon_net, Decimal("4250.00"))
        # other is the residual → all buckets sum back to the net exactly.
        self.assertEqual(
            p.revenue + p.commission + p.logistics + p.acquiring + p.promotion
            + p.advertising + p.other,
            p.ozon_net,
        )
        # COGS: 10 Ozon units × the profit report's 10.00 unit cost = 100.00.
        self.assertEqual(p.cogs, Decimal("100.00"))
        self.assertEqual(p.shortfall_qty, Decimal("0.000"))
        self.assertEqual(p.profit, Decimal("4150.00"))

    def test_product_without_cost_has_shortfall(self):
        p = OzonSaleProfit.objects.get(report=self.report, code=CODE2)
        self.assertEqual(p.units, Decimal("3.000"))
        self.assertEqual(p.cogs, Decimal("0.00"))
        self.assertEqual(p.shortfall_qty, Decimal("3.000"))  # no profit line → cost missing
        self.assertEqual(p.ozon_net, Decimal("300.00"))
        self.assertEqual(p.profit, Decimal("300.00"))

    def test_reupload_replaces_period(self):
        # Re-storing the same period keeps a single report (delete-and-recreate).
        report2 = store_ozon_report(self.period, "accruals-v2.xlsx", self.rows)
        compute_ozon_report(report2)
        self.assertEqual(OzonReport.objects.filter(period_from=self.period[0],
                                                   period_to=self.period[1]).count(), 1)
        self.assertEqual(OzonReport.objects.get().filename, "accruals-v2.xlsx")


class OzonProfitAdminViewTests(TestCase):
    """Upload view stores + computes; report view renders + exports .xlsx."""

    def setUp(self):
        user = get_user_model().objects.create_superuser("ozon_admin", "oz@example.com", "pw")
        self.client = Client()
        self.client.force_login(user)
        _profit_entry(CODE, date(2026, 12, 5), qty="5", cogs="50.00")  # unit cost 10.00

    def test_upload_creates_report_and_profit(self):
        data = _ozon_xlsx_bytes(_sample_ozon_rows())
        upload = SimpleUploadedFile(
            "accruals.xlsx", data,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp = self.client.post(
            reverse("admin:reports_ozon_upload"), {"accruals_file": upload},
        )
        self.assertEqual(resp.status_code, 302)  # redirect to the report view
        report = OzonReport.objects.get()
        self.assertEqual(report.row_count, 6)
        self.assertResponseRedirectsToReport(resp, report)
        self.assertEqual(OzonSaleProfit.objects.filter(report=report).count(), 2)  # CODE + CODE2
        self.assertEqual(OzonSaleProfit.objects.get(code=CODE).profit, Decimal("4150.00"))

    def assertResponseRedirectsToReport(self, resp, report):
        self.assertEqual(resp.url, reverse("admin:reports_ozon_report", args=[report.pk]))

    def test_report_view_renders_and_xlsx(self):
        period, rows = parse_ozon_workbook(BytesIO(_ozon_xlsx_bytes(_sample_ozon_rows())))
        report = store_ozon_report(period, "accruals.xlsx", rows)
        compute_ozon_report(report)
        url = reverse("admin:reports_ozon_report", args=[report.pk])

        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, CODE)
        self.assertContains(resp, "4 150.00")  # profit, space-grouped
        self.assertContains(resp, "Аналитику продвижения")  # no-ads footnote prompt

        resp = self.client.get(url, {"format": "xlsx"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        self.assertTrue(resp["Content-Disposition"].endswith('.xlsx"'))
        wb = openpyxl.load_workbook(BytesIO(resp.content))
        ws = wb["Прибыль Ozon"]
        self.assertEqual(ws["A3"].value, "Код")
        self.assertEqual(ws["I3"].value, "Реклама")  # advertising column present


class OzonAdParseTests(TestCase):
    """Parsing «Аналитика продвижения»: period, per-SKU spend (summed, non read-only)."""

    def test_parse_sums_spend_per_sku(self):
        data = _ozon_ad_xlsx_bytes([
            ("111", "Масло", "300"),
            ("111", "Масло", "50"),     # same SKU, second campaign row → summed
            ("999", "Прочее", "25"),
        ])
        (pf, pt), spend_by_sku, product_by_sku = parse_ozon_ad_workbook(BytesIO(data))
        self.assertEqual((pf, pt), (date(2026, 12, 1), date(2026, 12, 27)))
        self.assertEqual(spend_by_sku["111"], Decimal("350.00"))
        self.assertEqual(spend_by_sku["999"], Decimal("25.00"))
        self.assertEqual(product_by_sku["111"], "Масло")

    def test_missing_table_raises(self):
        wb = openpyxl.Workbook()
        wb.active.append(["Период: 01.12.2026 - 27.12.2026"])
        wb.active.append(["Нет", "нужных", "колонок"])
        stream = BytesIO()
        wb.save(stream)
        with self.assertRaises(ValueError):
            parse_ozon_ad_workbook(BytesIO(stream.getvalue()))


class OzonAdvertisingComputeTests(TestCase):
    """Advertising folded into the per-product profit, matched by SKU."""

    def setUp(self):
        _profit_entry(CODE, date(2026, 12, 5), qty="5", cogs="50.00")  # CODE unit cost 10.00
        period, rows = parse_ozon_workbook(BytesIO(_ozon_xlsx_bytes(_sample_ozon_rows())))
        self.report = store_ozon_report(period, "accruals.xlsx", rows)
        # SKU 111 → CODE (matched, 300); SKU 999 → no code (unmatched, 20).
        _p, spend_by_sku, product_by_sku = parse_ozon_ad_workbook(
            BytesIO(_ozon_ad_xlsx_bytes([("111", "Масло", "300"), ("999", "X", "20")]))
        )
        store_ad_spend(self.report, spend_by_sku, product_by_sku)
        compute_ozon_report(self.report)

    def test_advertising_reduces_profit_for_matched_code(self):
        p = OzonSaleProfit.objects.get(report=self.report, code=CODE)
        self.assertEqual(p.advertising, Decimal("-300.00"))       # spend → negative cost
        self.assertEqual(p.ozon_net, Decimal("3950.00"))          # 4250 − 300
        self.assertEqual(p.profit, Decimal("3850.00"))            # 3950 − 100 cogs
        # Buckets (incl. advertising) still sum to ozon_net.
        self.assertEqual(
            p.revenue + p.commission + p.logistics + p.acquiring + p.promotion
            + p.advertising + p.other,
            p.ozon_net,
        )

    def test_unmatched_sku_not_attributed(self):
        # CODE2 (SKU 222) got no ad spend; SKU 999 matched no code at all.
        self.assertEqual(OzonSaleProfit.objects.get(code=CODE2).advertising, Decimal("0.00"))
        by_code, matched, unmatched = ad_spend_by_code(self.report)
        self.assertEqual(matched, Decimal("300.00"))
        self.assertEqual(unmatched, Decimal("20.00"))
        self.assertEqual(by_code, {CODE: Decimal("300.00")})

    def test_reupload_accruals_clears_ad_spend(self):
        # Re-uploading accruals replaces the period (cascade) → ad spend must be re-uploaded.
        period, rows = parse_ozon_workbook(BytesIO(_ozon_xlsx_bytes(_sample_ozon_rows())))
        report2 = store_ozon_report(period, "accruals-v2.xlsx", rows)
        compute_ozon_report(report2)
        self.assertFalse(OzonAdSpend.objects.filter(report=report2).exists())
        self.assertEqual(OzonSaleProfit.objects.get(report=report2, code=CODE).advertising,
                         Decimal("0.00"))


class OzonAdvertisingAdminTests(TestCase):
    """Uploading both files together, and the advertising footnote split."""

    def setUp(self):
        user = get_user_model().objects.create_superuser("ozon_ad", "ozad@example.com", "pw")
        self.client = Client()
        self.client.force_login(user)
        _profit_entry(CODE, date(2026, 12, 5), qty="5", cogs="50.00")  # unit cost 10.00

    def test_upload_both_files_attributes_advertising(self):
        accruals = SimpleUploadedFile("accruals.xlsx", _ozon_xlsx_bytes(_sample_ozon_rows()))
        ads = SimpleUploadedFile(
            "ads.xlsx", _ozon_ad_xlsx_bytes([("111", "Масло", "300"), ("999", "X", "20")]),
        )
        resp = self.client.post(
            reverse("admin:reports_ozon_upload"),
            {"accruals_file": accruals, "ad_file": ads},
        )
        self.assertEqual(resp.status_code, 302)
        report = OzonReport.objects.get()
        self.assertEqual(OzonAdSpend.objects.filter(report=report).count(), 2)
        self.assertEqual(OzonSaleProfit.objects.get(code=CODE).advertising, Decimal("-300.00"))

        # Footnote now splits ad spend (matched/unmatched) from other account fees.
        resp = self.client.get(reverse("admin:reports_ozon_report", args=[report.pk]))
        self.assertContains(resp, "распределена по товарам по SKU")

    def test_ad_only_upload_requires_existing_period(self):
        ads = SimpleUploadedFile("ads.xlsx", _ozon_ad_xlsx_bytes([("111", "Масло", "300")]))
        resp = self.client.post(reverse("admin:reports_ozon_upload"), {"ad_file": ads})
        self.assertEqual(resp.status_code, 200)  # re-render with an error, no report created
        self.assertFalse(OzonReport.objects.exists())

    def test_account_level_breakdown_excludes_click(self):
        period, rows = parse_ozon_workbook(BytesIO(_ozon_xlsx_bytes(_sample_ozon_rows())))
        report = store_ozon_report(period, "accruals.xlsx", rows)
        click, other = account_level_breakdown(report)
        self.assertEqual(click, Decimal("-1000.00"))  # the «Оплата за клик» account-level row
        self.assertEqual(other, Decimal("0.00"))       # nothing else account-level in the sample


class OzonCogsReconcilesWithProfitReportTests(TestCase):
    """The Ozon report's COGS must agree with «Отчёт прибыли (FIFO)» — it draws the lots
    that *remained* when the goods sold, not the oldest lots. This is the 3220-vs-4120 bug:
    the standalone replay used to cost each product's Ozon units from the start of history
    (its cheapest lots), under-stating COGS whenever the cost had risen."""

    def test_cogs_uses_remaining_dec_lot_not_oldest(self):
        # Two lots, cost rising: 10 @ 10.00 (Jan), then 10 @ 15.00 (Nov).
        _receipt("R1", date(2026, 1, 10), qty="10", line_sum="100")   # unit 10.00 (oldest)
        _receipt("R2", date(2026, 11, 10), qty="10", line_sum="150")  # unit 15.00 (remaining in Dec)
        # A non-Ozon sale in June consumes the whole cheap Jan lot, so only the 15.00 lot
        # is left by December.
        _sale("S-JUN", date(2026, 6, 1), qty="10", line_sum="200")
        # The December sale (recorded in 1С too) draws 5 from the remaining 15.00 lot → 75.00.
        _sale("S-DEC", date(2026, 12, 5), qty="5", line_sum="400")
        call_command("compute_cogs", stdout=StringIO())

        # Sanity: the profit report cost the December sale at the remaining (dearer) lot.
        dec = ProfitEntry.objects.filter(code=CODE, sale_date=date(2026, 12, 5))
        self.assertEqual(sum((e.cogs for e in dec), Decimal("0")), Decimal("75.00"))

        # Ozon sold the same 5 units that December; its COGS must match the profit report.
        rows = [_ozon_row("Сумма реализации", CODE, qty="5", amount="400",
                          product="X", sku="111", d=date(2026, 12, 5))]
        period, orows = parse_ozon_workbook(BytesIO(_ozon_xlsx_bytes(rows)))
        report = store_ozon_report(period, "accruals.xlsx", orows)
        compute_ozon_report(report)

        p = OzonSaleProfit.objects.get(report=report, code=CODE)
        self.assertEqual(p.units, Decimal("5.000"))
        self.assertEqual(p.cogs, Decimal("75.00"))      # remaining Dec lot @15 — NOT 50 (oldest @10)
        self.assertEqual(p.shortfall_qty, Decimal("0.000"))

    def test_fallback_to_most_recent_costed_unit_when_no_in_period_sale(self):
        # The product was sold (and costed) only in November; Ozon reports it sold in December
        # but 1С has no December sale → fall back to the most-recent costed unit cost (15.00).
        _profit_entry(CODE, date(2026, 11, 20), qty="4", cogs="60.00")  # unit 15.00
        rows = [_ozon_row("Сумма реализации", CODE, qty="2", amount="100",
                          product="X", sku="111", d=date(2026, 12, 3))]
        period, orows = parse_ozon_workbook(BytesIO(_ozon_xlsx_bytes(rows)))
        report = store_ozon_report(period, "accruals.xlsx", orows)
        compute_ozon_report(report)

        p = OzonSaleProfit.objects.get(report=report, code=CODE)
        self.assertEqual(p.cogs, Decimal("30.00"))      # 2 × 15.00 (fallback)
        self.assertEqual(p.shortfall_qty, Decimal("0.000"))


class OzonBundleParseTests(TestCase):
    """Parsing «состав наборов»: active sets kept, «Нет» groups dropped without bleeding,
    duplicate component lines summed."""

    def test_parse_active_and_skips_deprecated(self):
        data = _bundle_xlsx_bytes([
            ("НФ-001", "Набор А", "Да", [("УТ1", "к1", "5")]),
            ("НФ-002", "Набор Б", "Да", [("УТ2", "к2", "1"), ("УТ3", "к3", "2")]),
            ("НФ-003", "НЕ ИСПОЛЬЗОВАТЬ", "Нет", [("УТ9", "старое", "4")]),  # deprecated
            ("НФ-004", "Набор В", "Да", [("УТ4", "к4", "1")]),  # must NOT absorb УТ9
        ])
        rows = parse_bundle_workbook(BytesIO(data))
        bundles = {}
        for r in rows:
            bundles.setdefault(r["bundle_code"], []).append((r["code"], r["quantity"]))
        self.assertEqual(set(bundles), {"НФ-001", "НФ-002", "НФ-004"})  # НФ-003 dropped
        self.assertEqual(
            bundles["НФ-002"], [("УТ2", Decimal("1.000")), ("УТ3", Decimal("2.000"))],
        )
        self.assertEqual(bundles["НФ-004"], [("УТ4", Decimal("1.000"))])  # not polluted by УТ9

    def test_parse_sums_duplicate_component(self):
        data = _bundle_xlsx_bytes([
            ("НФ-001", "Набор", "Да", [("УТ1", "к1", "2"), ("УТ1", "к1", "3")]),
        ])
        rows = parse_bundle_workbook(BytesIO(data))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["quantity"], Decimal("5.000"))

    def test_store_bundles_replaces_all(self):
        store_bundles([{"bundle_code": "НФ-1", "bundle_product": "", "code": "УТ1",
                        "product": "", "quantity": Decimal("1")}])
        store_bundles([{"bundle_code": "НФ-2", "bundle_product": "", "code": "УТ2",
                        "product": "", "quantity": Decimal("1")}])
        self.assertEqual(OzonBundle.objects.count(), 1)  # full replace, not append
        self.assertEqual(OzonBundle.objects.get().bundle_code, "НФ-2")


class OzonBundleCostTests(TestCase):
    """A набор with no FIFO cost of its own is costed from its components' unit costs."""

    def _report_with_bundle(self, bundle_code, qty):
        rows = [_ozon_row("Сумма реализации", bundle_code, qty=qty, amount="900",
                          product="Набор", sku="555")]
        period, orows = parse_ozon_workbook(BytesIO(_ozon_xlsx_bytes(rows)))
        report = store_ozon_report(period, "accruals.xlsx", orows)
        compute_ozon_report(report)
        return report

    def test_single_component_bundle(self):
        _profit_entry(CODE, date(2026, 12, 5), qty="5", cogs="50.00")  # component unit 10.00
        _bundle("НФ-00000628", [(CODE, "5")])                          # 1 набор = 5 × CODE → 50.00
        report = self._report_with_bundle("НФ-00000628", "2")
        p = OzonSaleProfit.objects.get(report=report, code="НФ-00000628")
        self.assertEqual(p.units, Decimal("2.000"))
        self.assertEqual(p.cogs, Decimal("100.00"))          # 2 × (5 × 10.00)
        self.assertEqual(p.shortfall_qty, Decimal("0.000"))

    def test_multi_component_bundle(self):
        _profit_entry(CODE, date(2026, 12, 5), qty="5", cogs="50.00")   # unit 10.00
        _profit_entry(CODE2, date(2026, 12, 6), qty="2", cogs="30.00")  # unit 15.00
        _bundle("НФ-0013384", [(CODE, "1"), (CODE2, "1")])              # unit 10 + 15 = 25.00
        report = self._report_with_bundle("НФ-0013384", "3")
        p = OzonSaleProfit.objects.get(report=report, code="НФ-0013384")
        self.assertEqual(p.cogs, Decimal("75.00"))           # 3 × 25.00
        self.assertEqual(p.shortfall_qty, Decimal("0.000"))

    def test_missing_component_cost_is_shortfall(self):
        # Only CODE is costed; CODE2 has no profit line → the bundle cannot be fully costed.
        _profit_entry(CODE, date(2026, 12, 5), qty="5", cogs="50.00")
        _bundle("НФ-0013384", [(CODE, "1"), (CODE2, "1")])
        report = self._report_with_bundle("НФ-0013384", "3")
        p = OzonSaleProfit.objects.get(report=report, code="НФ-0013384")
        self.assertEqual(p.cogs, Decimal("0.00"))            # all-or-nothing, not partial
        self.assertEqual(p.shortfall_qty, Decimal("3.000"))

    def test_fractional_component_quantity(self):
        _profit_entry(CODE, date(2026, 12, 5), qty="100", cogs="1000.00")  # unit 10.00
        _bundle("НФ-00000260", [(CODE, "18.86")])                          # unit 188.60
        report = self._report_with_bundle("НФ-00000260", "1")
        p = OzonSaleProfit.objects.get(report=report, code="НФ-00000260")
        self.assertEqual(p.cogs, Decimal("188.60"))          # 1 × 18.86 × 10.00
        self.assertEqual(p.shortfall_qty, Decimal("0.000"))


class OzonBundleAdminUploadTests(TestCase):
    """Uploading «состав наборов» alone stores it globally and recomputes every report."""

    def setUp(self):
        user = get_user_model().objects.create_superuser("ozb", "ozb@example.com", "pw")
        self.client = Client()
        self.client.force_login(user)

    def test_bundle_only_upload_recomputes_existing_report(self):
        # A report where the bundle shows «без себестоимости» before the composition is known.
        _profit_entry(CODE, date(2026, 12, 5), qty="5", cogs="50.00")  # component unit 10.00
        rows = [_ozon_row("Сумма реализации", "НФ-00000628", qty="2", amount="900",
                          product="Набор", sku="555")]
        period, orows = parse_ozon_workbook(BytesIO(_ozon_xlsx_bytes(rows)))
        report = store_ozon_report(period, "accruals.xlsx", orows)
        compute_ozon_report(report)
        self.assertEqual(
            OzonSaleProfit.objects.get(report=report, code="НФ-00000628").shortfall_qty,
            Decimal("2.000"),
        )

        bundle = SimpleUploadedFile("bundles.xlsx", _bundle_xlsx_bytes([
            ("НФ-00000628", "Набор", "Да", [(CODE, "масло", "5")]),
        ]))
        resp = self.client.post(reverse("admin:reports_ozon_upload"), {"bundle_file": bundle})
        self.assertEqual(resp.status_code, 302)
        # No single period to open → back to the change list.
        self.assertEqual(resp.url, reverse("admin:reports_ozonreport_changelist"))
        self.assertEqual(OzonBundle.objects.count(), 1)

        p = OzonSaleProfit.objects.get(report=report, code="НФ-00000628")
        self.assertEqual(p.cogs, Decimal("100.00"))          # now costed from components
        self.assertEqual(p.shortfall_qty, Decimal("0.000"))


# --- Average-cost profit report ---------------------------------------------

class AverageCostEngineTests(TestCase):
    """The moving (perpetual) weighted-average engine `run_average`, contrasted with FIFO."""

    def test_moving_average_vs_fifo(self):
        # Two receipts, rising cost: 10@10 then 10@20. One sale of 5.
        lots = [
            Lot(code="X", date=date(2026, 1, 1), rank=0, qty=Decimal("10"), cost=Decimal("100")),
            Lot(code="X", date=date(2026, 2, 1), rank=1, qty=Decimal("10"), cost=Decimal("200")),
        ]
        draws = [Draw(code="X", date=date(2026, 3, 1), rank=0, qty=Decimal("5"), is_sale=True, uid=0)]
        avg, _ = run_average(lots, draws)
        fifo, _ = run_fifo(lots, draws)
        self.assertEqual(avg[0].cogs, Decimal("75.00"))   # 5 × (300/20) = 5 × 15
        self.assertEqual(fifo[0].cogs, Decimal("50.00"))  # 5 × 10 (oldest lot)

    def test_average_updates_after_receipt(self):
        # Draw before the second receipt is at the old average; after, at the blended one.
        lots = [
            Lot(code="X", date=date(2026, 1, 1), rank=0, qty=Decimal("10"), cost=Decimal("100")),
            Lot(code="X", date=date(2026, 3, 1), rank=1, qty=Decimal("10"), cost=Decimal("200")),
        ]
        draws = [
            Draw(code="X", date=date(2026, 2, 1), rank=0, qty=Decimal("4"), is_sale=True, uid=0),
            Draw(code="X", date=date(2026, 4, 1), rank=1, qty=Decimal("2"), is_sale=True, uid=1),
        ]
        res, _ = run_average(lots, draws)
        self.assertEqual(res[0].cogs, Decimal("40.00"))    # 4 × 10
        self.assertEqual(res[1].cogs, Decimal("32.50"))    # 2 × ((60+200)/16) = 2 × 16.25

    def test_shortfall_when_stock_runs_out(self):
        lots = [Lot(code="X", date=date(2026, 1, 1), rank=0, qty=Decimal("3"), cost=Decimal("30"))]
        draws = [Draw(code="X", date=date(2026, 2, 1), rank=0, qty=Decimal("5"), is_sale=True, uid=0)]
        res, _ = run_average(lots, draws)
        self.assertEqual(res[0].cogs, Decimal("30.00"))         # only the 3 on hand, @10
        self.assertEqual(res[0].costed_qty, Decimal("3"))
        self.assertEqual(res[0].shortfall_qty, Decimal("2"))

    def test_writeoff_consumes_at_average(self):
        lots = [Lot(code="X", date=date(2026, 1, 1), rank=0, qty=Decimal("10"), cost=Decimal("100"))]
        draws = [
            Draw(code="X", date=date(2026, 2, 1), rank=0, qty=Decimal("4"), is_sale=False, uid=-1),
            Draw(code="X", date=date(2026, 3, 1), rank=1, qty=Decimal("3"), is_sale=True, uid=0),
        ]
        res, stats = run_average(lots, draws)
        self.assertEqual(stats.writeoff_cost, Decimal("40.00"))  # 4 × 10, not a profit row
        self.assertEqual(res[0].cogs, Decimal("30.00"))          # avg unchanged → 3 × 10

    def test_kitting_costs_components_at_average(self):
        lots = [
            Lot(code="A", date=date(2026, 1, 1), rank=0, qty=Decimal("10"), cost=Decimal("100")),  # @10
            Lot(code="B", date=date(2026, 1, 1), rank=1, qty=Decimal("10"), cost=Decimal("200")),  # @20
        ]
        transforms = [Transform(
            date=date(2026, 2, 1), rank=0,
            consume=(("A", Decimal("2")), ("B", Decimal("1"))), produce=(("KIT", Decimal("1")),),
            ref="Сборка 1", is_assembly=True,
        )]
        draws = [Draw(code="KIT", date=date(2026, 3, 1), rank=0, qty=Decimal("1"), is_sale=True, uid=0)]
        res, _ = run_average(lots, draws, transforms=transforms)
        self.assertEqual(res[0].cogs, Decimal("40.00"))   # 2×10 + 1×20, carried into the kit


class AverageCostComputeTests(TestCase):
    """`compute_avg_cogs` end-to-end: AvgProfitEntry + summary, independent of the FIFO tables."""

    def setUp(self):
        _receipt("R1", date(2026, 1, 10), qty="10", line_sum="100")   # CODE @10
        _receipt("R2", date(2026, 2, 10), qty="10", line_sum="300")   # CODE @30
        _sale("S1", date(2026, 3, 1), qty="5", line_sum="500")        # CODE, 5 sold
        call_command("compute_avg_cogs", stdout=StringIO())

    def test_entry_uses_moving_average(self):
        e = AvgProfitEntry.objects.get(code=CODE)
        self.assertEqual(e.quantity, Decimal("5.000"))
        self.assertEqual(e.revenue, Decimal("500.00"))
        self.assertEqual(e.cogs, Decimal("100.00"))     # 5 × ((100+300)/20) = 5 × 20
        self.assertEqual(e.costed_qty, Decimal("5.000"))
        self.assertEqual(e.shortfall_qty, Decimal("0.000"))
        self.assertEqual(e.profit, Decimal("400.00"))

    def test_summary_row(self):
        s = AvgProfitProductYear.objects.get(code=CODE, year=2026)
        self.assertEqual(s.revenue, Decimal("500.00"))
        self.assertEqual(s.cogs, Decimal("100.00"))
        self.assertEqual(s.profit, Decimal("400.00"))
        self.assertEqual(s.quantity, Decimal("5.000"))
        self.assertEqual(s.lines, 1)

    def test_independent_from_fifo(self):
        # The FIFO report costs the same sale at the oldest lot (@10) → 50; average → 100.
        call_command("compute_cogs", stdout=StringIO())
        from reports.models import ProfitEntry
        self.assertEqual(ProfitEntry.objects.get(code=CODE).cogs, Decimal("50.00"))
        self.assertEqual(AvgProfitEntry.objects.get(code=CODE).cogs, Decimal("100.00"))


class ProfitReportRenderTests(TestCase):
    """The shared `build_profit_rows` renders both reports from their own models."""

    def setUp(self):
        _receipt("R1", date(2026, 1, 10), qty="10", line_sum="100")   # @10
        _receipt("R2", date(2026, 2, 10), qty="10", line_sum="300")   # @30
        _sale("S1", date(2026, 3, 1), qty="5", line_sum="500")
        call_command("compute_cogs", stdout=StringIO())
        call_command("compute_avg_cogs", stdout=StringIO())

    def test_fifo_rows_default_models(self):
        _rows, totals, _meta = build_profit_rows("code", {"product": CODE})
        self.assertEqual(totals["revenue"], Decimal("500.00"))
        self.assertEqual(totals["cogs"], Decimal("50.00"))     # FIFO (oldest lot)

    def test_average_rows_with_avg_models(self):
        _rows, totals, _meta = build_profit_rows(
            "code", {"product": CODE},
            entry_model=AvgProfitEntry, summary_model=AvgProfitProductYear,
        )
        self.assertEqual(totals["revenue"], Decimal("500.00"))
        self.assertEqual(totals["cogs"], Decimal("100.00"))    # moving average


class AvgProfitReportViewTests(TestCase):
    """The average-cost report admin view renders on-screen and as .xlsx; FIFO still works."""

    def setUp(self):
        user = get_user_model().objects.create_superuser("avg", "avg@example.com", "pw")
        self.client = Client()
        self.client.force_login(user)
        _receipt("R1", date(2026, 1, 10), qty="10", line_sum="100")
        _receipt("R2", date(2026, 2, 10), qty="10", line_sum="300")
        _sale("S1", date(2026, 3, 1), qty="5", line_sum="500")
        call_command("compute_cogs", stdout=StringIO())
        call_command("compute_avg_cogs", stdout=StringIO())

    def test_avg_report_renders(self):
        resp = self.client.get(reverse("admin:reports_avgprofit_report"), {"product": CODE})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, CODE)
        self.assertContains(resp, "500.00")   # revenue
        self.assertContains(resp, "100.00")   # average cogs
        self.assertContains(resp, "средней")  # the method note

    def test_avg_report_xlsx(self):
        resp = self.client.get(
            reverse("admin:reports_avgprofit_report"), {"product": CODE, "format": "xlsx"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        self.assertTrue(resp["Content-Disposition"].endswith('.xlsx"'))
        wb = openpyxl.load_workbook(BytesIO(resp.content))
        self.assertIn("средн", wb["profit"]["A1"].value.casefold())

    def test_fifo_report_still_renders(self):
        resp = self.client.get(reverse("admin:reports_profit_report"), {"product": CODE})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "50.00")    # FIFO cogs, unaffected by the parameterization
