"""Recompute the **average-cost** profit report (``reports.AvgProfitEntry`` +
``reports.AvgProfitProductYear``) from the already-synced cost and revenue mirrors.

The average-cost twin of ``compute_cogs``: it assembles the exact same stock movements
(:mod:`reports.cogs_assembly` — receipts/landed cost, opening balances, corrections,
commission sales, write-offs, kitting) and replays them per product code in date order,
but through the moving (perpetual) weighted-average engine
(:func:`reports.costing.run_average`) instead of FIFO. So the two reports reconcile on
movements and revenue and differ only in the cost of goods sold.

DB-only (reads no 1С feed) and a full replay every run (delete-all + bulk_create), like
``compute_cogs``. It does NOT materialize the FIFO-specific audits (per-product cost
ledger, inventory movement, add-on-in-COGS) — those stay on ``compute_cogs``; kitting is
still replayed here so built kits are costed, but their lot costs are not materialized.

See [[profit-report]] for the costing decisions.
"""
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from reports.cogs_assembly import (
    COMMISSION_SALE,
    addexpense_freight,
    assemble_inbound,
    assemble_outbound,
    assemble_transforms,
    orphan_sales_corrections,
    receipt_corrections,
    sales_correction_deltas,
)
from reports.costing import CostResult, Draw, Lot, run_average
from reports.models import AvgProfitEntry, AvgProfitProductYear
from reports.profit_report import summarize_entries_by_code_year


class Command(BaseCommand):
    help = "Пересчитать отчёт прибыли (средняя себестоимость): reports.AvgProfitEntry из поступлений и продаж."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Посчитать и показать итоги, но не записывать в БД.",
        )

    def handle(self, *args, **opts):
        freight, orphan_freight = addexpense_freight()
        orphan_corr = orphan_sales_corrections()
        rcorr = receipt_corrections()

        inbound = assemble_inbound(freight, orphan_corr=orphan_corr, rcorr=rcorr)
        lots = [
            Lot(code=r.code, date=r.date, rank=i, qty=r.qty, cost=r.cost)
            for i, r in enumerate(inbound)
        ]

        sales_corr = sales_correction_deltas()
        outbound, sale_no_code = assemble_outbound(
            sales_corr=sales_corr, orphan_corr=orphan_corr, rcorr=rcorr,
        )
        draws = []
        sales = []  # uid -> OutboundRecord
        for i, r in enumerate(outbound):
            uid = -1
            if r.is_sale:
                uid = len(sales)
                sales.append(r)
            draws.append(Draw(
                code=r.code, date=r.date, rank=i, qty=r.qty, is_sale=r.is_sale, uid=uid,
            ))

        transforms = assemble_transforms()
        results, stats = run_average(lots, draws, transforms=transforms)

        revenue_total = sum((r.revenue for r in sales), Decimal("0"))
        comm_sales = [r for r in sales if r.source == COMMISSION_SALE]
        self.stdout.write(
            "Средняя себестоимость (скользящая): "
            f"партий(lots) {stats.lots} по {stats.codes} кодам; "
            f"продажи {stats.sale_lines} строк, выручка {revenue_total}, "
            f"себестоимость {stats.sale_cogs}, прибыль {revenue_total - stats.sale_cogs}; "
            f"без себестоимости (shortfall) {stats.sale_shortfall_qty} ед.; "
            f"списания {stats.writeoff_moves} строк на {stats.writeoff_cost}; "
            f"остаток на складе {stats.leftover_qty} ед. на {stats.leftover_cost}."
        )
        if stats.transforms:
            self.stdout.write(
                f"Комплектация запасов: {stats.transforms} документов, "
                f"собрано/разобрано {stats.assembled_lots} партий на {stats.assembled_cost}."
            )
        if comm_sales:
            comm_revenue = sum((r.revenue for r in comm_sales), Decimal("0"))
            self.stdout.write(
                f"Отчёты комиссионера: {len(comm_sales)} строк продаж, выручка {comm_revenue}."
            )
        if orphan_freight:
            self.stdout.write(self.style.WARNING(
                f"Доставка без привязки к поступлению: {orphan_freight}."
            ))
        if sale_no_code:
            self.stdout.write(self.style.WARNING(
                f"Строк продаж без кода номенклатуры: {sale_no_code}."
            ))

        if opts["dry_run"]:
            self.stdout.write(self.style.SUCCESS(
                f"Готово (dry-run): рассчитано бы {stats.sale_lines} строк прибыли. "
                f"В БД ничего не записано."
            ))
            return

        now = timezone.now()
        entries = []
        for uid, r in enumerate(sales):
            res = results.get(uid) or CostResult()
            entries.append(AvgProfitEntry(
                sale_number=r.number, sale_date=r.date, code=r.code, product=r.product,
                counterparty=r.counterparty, organization=r.organization,
                warehouse=r.warehouse, price_type=r.price_type, quantity=r.qty,
                revenue=r.revenue, cogs=res.cogs, costed_qty=res.costed_qty,
                shortfall_qty=res.shortfall_qty, profit=r.revenue - res.cogs,
                computed_at=now,
            ))

        summary = summarize_entries_by_code_year(entries, now, model=AvgProfitProductYear)

        with transaction.atomic():
            deleted = AvgProfitEntry.objects.all().delete()[0]
            AvgProfitEntry.objects.bulk_create(entries, batch_size=1000)
            AvgProfitProductYear.objects.all().delete()
            AvgProfitProductYear.objects.bulk_create(summary, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f"Готово: удалено {deleted} старых строк, записано {len(entries)} строк прибыли "
            f"и {len(summary)} строк сводки (товар × год) по средней себестоимости."
        ))
