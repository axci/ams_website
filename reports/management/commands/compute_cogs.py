"""Recompute the FIFO profit report (``reports.ProfitEntry``) from the already-synced
cost and revenue mirrors.

This is the engine behind the profit report. It is **DB-only** — it reads no 1С
feed — so it runs wherever the database is (on the VPS after the office-side syncs
push data, or office-side over the tunnel right after ``sync_sales``). FIFO is
path-dependent from the very first movement, so every run is a **full replay**: it
rebuilds the whole ``ProfitEntry`` table (delete-all + bulk_create), like the 1С
mirrors full-refresh.

The lots and draws are assembled in :mod:`reports.cogs_assembly` (shared with the
per-product cost-audit report so the two always reconcile), and the FIFO replay
lives in :mod:`reports.costing` (no DB). In outline:

1. **Freight** — distribute each «Дополнительные расходы» document's total over its
   goods lines by value, keyed to a receipt line by (receipt number, date, code).
2. **Corrections** — net each receipt correction's quantity/sum delta by the same key.
3. **Inbound lots** — opening balances «Ввод начальных остатков» (the earliest lots,
   at their stated value), receipt goods lines (landed cost = line value + the
   receipt's own expense lines + the freight from step 1 ± the delta from step 2),
   inventory-count surplus («Оприходование»), plus commission returns «Возврат от
   комиссионера» re-entered at the product's average landed cost (the feed values them
   at retail).
4. **Outbound draws** — revenue sales (direct «Продажа покупателю» AND consignment
   «Передача на комиссию» to a commission agent) costed → a profit row; plus write-offs
   (stock «Списание» and «Списание на расходы») that consume lots but produce no row.
   «Перемещение» is skipped (company-wide FIFO is location-free); «Выкуп комиссионером»
   is excluded (would double-count consigned goods).
5. **Replay** per product ``code`` in date order → a FIFO COGS per sale line.

See [[profit-report]] for the costing decisions and their caveats (notably the
shortfall when a product predates the opening-balance start).
"""
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from reports.cogs_assembly import (
    addexpense_freight,
    assemble_inbound,
    assemble_outbound,
    correction_deltas,
    sales_correction_deltas,
)
from reports.costing import CostResult, Draw, Lot, run_fifo
from reports.models import ProfitEntry, ProfitProductYear
from reports.profit_report import summarize_entries_by_code_year


class Command(BaseCommand):
    help = "Пересчитать отчёт прибыли (FIFO): reports.ProfitEntry из поступлений и продаж."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Посчитать и показать итоги, но не записывать ProfitEntry в БД.",
        )

    def handle(self, *args, **opts):
        freight, orphan_freight = addexpense_freight()
        corr = correction_deltas()

        inbound = assemble_inbound(freight, corr)
        lots = [
            Lot(code=r.code, date=r.date, rank=i, qty=r.qty, cost=r.cost)
            for i, r in enumerate(inbound)
        ]

        sales_corr = sales_correction_deltas()
        outbound, sale_no_code = assemble_outbound(sales_corr=sales_corr)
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

        results, stats = run_fifo(lots, draws)

        revenue_total = sum((r.revenue for r in sales), Decimal("0"))
        corr_sales = sum(1 for r in sales if r.corr_qty or r.corr_sum)
        corr_qty_total = sum((r.corr_qty for r in sales), Decimal("0"))
        corr_sum_total = sum((r.corr_sum for r in sales), Decimal("0"))
        self.stdout.write(
            "FIFO-расчёт: "
            f"партий(lots) {stats.lots} по {stats.codes} кодам; "
            f"продажи {stats.sale_lines} строк, выручка {revenue_total}, "
            f"себестоимость {stats.sale_cogs}, прибыль {revenue_total - stats.sale_cogs}; "
            f"без себестоимости (shortfall) {stats.sale_shortfall_qty} ед.; "
            f"списания {stats.writeoff_moves} строк на {stats.writeoff_cost} "
            f"(без партии {stats.writeoff_shortfall_qty} ед.); "
            f"остаток на складе {stats.leftover_qty} ед. на {stats.leftover_cost}."
        )
        if corr_sales:
            self.stdout.write(
                f"Корректировки реализации: учтено в {corr_sales} продажах "
                f"(Δкол-во {corr_qty_total}, Δвыручка {corr_sum_total})."
            )
        if orphan_freight:
            self.stdout.write(self.style.WARNING(
                f"Доставка без привязки к поступлению: {orphan_freight} "
                f"(строки доп. расходов без распознанного поступления)."
            ))
        if sale_no_code:
            self.stdout.write(self.style.WARNING(
                f"Строк продаж без кода номенклатуры: {sale_no_code} "
                f"(не сопоставляются с себестоимостью)."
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
            entries.append(ProfitEntry(
                sale_number=r.number, sale_date=r.date, code=r.code, product=r.product,
                counterparty=r.counterparty, organization=r.organization,
                warehouse=r.warehouse, price_type=r.price_type, quantity=r.qty,
                revenue=r.revenue, cogs=res.cogs, costed_qty=res.costed_qty,
                shortfall_qty=res.shortfall_qty, profit=r.revenue - res.cogs,
                computed_at=now,
            ))

        # Pre-aggregated per-(code, year) summary — the fast source for the report's
        # product search and all-products / by-year views (an in-memory rollup of the
        # rows just computed, so it always agrees with ProfitEntry).
        summary = summarize_entries_by_code_year(entries, now)

        with transaction.atomic():
            deleted = ProfitEntry.objects.all().delete()[0]
            ProfitEntry.objects.bulk_create(entries, batch_size=1000)
            ProfitProductYear.objects.all().delete()
            ProfitProductYear.objects.bulk_create(summary, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f"Готово: удалено {deleted} старых строк, записано {len(entries)} строк прибыли "
            f"и {len(summary)} строк сводки (товар × год)."
        ))
