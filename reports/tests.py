"""Tests for the FIFO profit/stock assembly — focused on «Корректировка реализации»
of a sale that is absent from our mirror (an un-posted «не проведён» «Расходная
накладная» the sales feed never served).

1С posts such a correction as a real stock movement; our fold could only apply a
correction that landed on a matched sale draw, so these were silently dropped —
leaving the on-hand short (the УТ000014998 / «Корректировка 24» case: 10 шт missing).
:func:`reports.cogs_assembly.orphan_sales_corrections` now applies them standalone.
"""
from datetime import date
from decimal import Decimal

from django.test import TestCase

from reports.cogs_assembly import orphan_sales_corrections
from reports.models import (
    OpeningBalance,
    OpeningBalanceLine,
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

    def test_correction_of_excluded_buyout_is_ignored(self):
        """A correction of a «Выкуп комиссионером» sale (excluded from revenue to avoid
        double-counting consigned goods) is neither folded nor applied standalone."""
        _opening(qty="100", value="1000")
        _sale("00НФ-000200", date(2024, 11, 8), qty="7", line_sum="350",
              operation_type=Sale.BUYOUT)
        _correction(
            number="00НФ-000201", d=date(2024, 11, 12),
            corrected_number="00НФ-000200", corrected_date=date(2024, 11, 8),
            qty="0", qty_before="7",
        )

        self.assertEqual(orphan_sales_corrections(code=CODE), {})  # sale exists → not orphan

        s = build_product_ledger(CODE)["summary"]
        self.assertEqual(s["salecorr_in_qty"], Decimal("0"))
        self.assertEqual(s["sold_qty"], Decimal("0"))             # buyout not counted as revenue
        self.assertEqual(s["leftover_qty"], Decimal("100"))       # stock untouched
