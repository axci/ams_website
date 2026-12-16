"""Tests for the FIFO profit/stock assembly.

Three areas:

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
"""
from datetime import date
from decimal import Decimal

from django.test import TestCase

from reports.cogs_assembly import (
    PURCHASE,
    RETURN_FROM_COMMISSION,
    orphan_sales_corrections,
    receipt_corrections,
)
from reports.models import (
    CommissionReport,
    CommissionReportLine,
    OpeningBalance,
    OpeningBalanceLine,
    Receipt,
    ReceiptCorrection,
    ReceiptCorrectionLine,
    ReceiptLine,
    Sale,
    SaleLine,
    SalesCorrection,
    SalesCorrectionLine,
)
from reports.product_ledger import build_product_ledger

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
