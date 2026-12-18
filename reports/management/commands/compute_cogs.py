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
2. **Receipt corrections** — net each «Корректировка поступления» quantity/sum delta by
   the correction's own (number, date, code); applied as a fresh stock move on the
   correction's date (steps 3–4), NOT folded back into the corrected receipt — folding
   moved the delta retroactively and starved the intervening sales of cost.
3. **Inbound lots** — opening balances «Ввод начальных остатков» (the earliest lots,
   at their stated value), receipt goods lines (landed cost = line value + the
   receipt's own expense lines + the freight from step 1), inventory-count surplus
   («Оприходование»), plus goods that enter the pool from a correction: a «Корректировка
   реализации» that cut an absent («не проведён») sale's quantity (back at average landed
   cost) or a «Корректировка поступления» that raised a receipt's quantity (at its own
   value, on the correction's date).
4. **Outbound draws** — revenue sales (direct «Продажа покупателю» AND commission buyouts
   «Выкуп комиссионером») and «Отчёт комиссионера» rows (the agent's actual sales of
   consigned goods) costed → a profit row; plus write-offs (stock «Списание», «Списание на
   расходы», and a «Корректировка поступления» that cut a receipt's quantity, on the
   correction's date) that consume lots but produce no row, and extra units a «Корректировка
   реализации» added to an absent sale booked as a sale. «Передача на комиссию» is only a
   stock hand-off — the goods stay in the pool until the agent reports them sold — and
   «Перемещение» / «Возврат от комиссионера» are stock-neutral, so none of these draw.
5. **Replay** per product ``code`` in date order → a FIFO COGS per sale line.

See [[profit-report]] for the costing decisions and their caveats (notably the
shortfall when a product predates the opening-balance start).
"""
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from reports.cogs_assembly import (
    COMMISSION_SALE,
    STOCKOUT,
    WRITEOFF,
    addexpense_freight,
    assemble_inbound,
    assemble_inventory_postings,
    assemble_outbound,
    assemble_transforms,
    orphan_sales_corrections,
    receipt_corrections,
    sales_correction_deltas,
)
from reports.costing import CostResult, Draw, Lot, run_fifo
from reports.inventory_report import is_prior_year_loss
from reports.models import (
    ExtraCostInCogs,
    InventoryMovement,
    KittingLotCost,
    ProfitEntry,
    ProfitProductYear,
)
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
        orphan_corr = orphan_sales_corrections()
        rcorr = receipt_corrections()

        inbound = assemble_inbound(
            freight, orphan_corr=orphan_corr, rcorr=rcorr,
        )
        lots = [
            Lot(code=r.code, date=r.date, rank=i, qty=r.qty, cost=r.cost,
                extra=r.internal_exp + r.freight)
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

        # Kitting «Комплектация запасов»: build/break kits between inbound and
        # outbound. A built kit takes the exact FIFO cost of the components consumed,
        # so its later sales are costed instead of flagged as shortfall. The lots
        # these produce (with their replay-assigned cost) are captured in `produced`
        # and materialized so the per-product audit can replay a single code.
        transforms = assemble_transforms()
        produced = []
        writeoffs = []  # WriteoffCost per write-off draw — for the inventory movement report
        results, stats = run_fifo(
            lots, draws, transforms=transforms,
            produced_out=produced, writeoff_out=writeoffs,
        )

        # Inventory movements (materialized report), built from the same replay:
        #   * write-offs «Списание» / «Списание на расходы» — at the FIFO cost just drawn,
        #     mapped back to their source document by draw rank (= index into `outbound`);
        #     a draw's rank uniquely identifies its OutboundRecord. Receipt-correction
        #     write-offs (RECEIPT_CORR_OUT) are also captured by the collector but excluded
        #     here — only the two inventory write-off kinds are inventory movements.
        #   * postings «Оприходование» — valued by the 1С feed (no FIFO), added below.
        writeoff_mtype = {
            STOCKOUT: InventoryMovement.WRITEOFF_STOCK,
            WRITEOFF: InventoryMovement.WRITEOFF_EXPENSE,
        }
        inv_agg = {}  # (movement_type, number, date, code) -> aggregated movement
        for wc in writeoffs:
            rec = outbound[wc.rank]
            mtype = writeoff_mtype.get(rec.source)
            if mtype is None:
                continue
            key = (mtype, rec.number, rec.date, rec.code)
            agg = inv_agg.get(key)
            if agg is None:
                # comment/prior_year_loss are document-level, so constant within a key.
                agg = inv_agg[key] = {
                    "product": rec.product, "warehouse": rec.warehouse,
                    "organization": rec.organization, "comment": rec.comment,
                    "prior_year_loss": is_prior_year_loss(rec.comment),
                    "quantity": Decimal("0"), "value": Decimal("0"), "shortfall": Decimal("0"),
                }
            agg["quantity"] += wc.qty
            agg["value"] += wc.cost
            agg["shortfall"] += wc.shortfall
            if not agg["product"] and rec.product:
                agg["product"] = rec.product
        postings = assemble_inventory_postings()

        revenue_total = sum((r.revenue for r in sales), Decimal("0"))
        comm_sales = [r for r in sales if r.source == COMMISSION_SALE]
        comm_revenue = sum((r.revenue for r in comm_sales), Decimal("0"))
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
        if stats.transforms:
            self.stdout.write(
                f"Комплектация запасов: {stats.transforms} документов, "
                f"собрано/разобрано {stats.assembled_lots} партий на {stats.assembled_cost} "
                f"(компонентов не хватило на {stats.transform_shortfall_qty} ед.)."
            )
        if comm_sales:
            self.stdout.write(
                f"Отчёты комиссионера: {len(comm_sales)} строк продаж, "
                f"выручка {comm_revenue} (себестоимость в общем итоге выше)."
            )
        if corr_sales:
            self.stdout.write(
                f"Корректировки реализации: учтено в {corr_sales} продажах "
                f"(Δкол-во {corr_qty_total}, Δвыручка {corr_sum_total})."
            )
        if orphan_corr:
            back = sum((-v[0] for v in orphan_corr.values() if v[0] < 0), Decimal("0"))
            extra = sum((v[0] for v in orphan_corr.values() if v[0] > 0), Decimal("0"))
            self.stdout.write(
                f"Корректировки реализации без исходной продажи (не проведена): "
                f"{len(orphan_corr)} документо-строк — возвращено на склад {back} ед., "
                f"доп. продаж {extra} ед."
            )
        if rcorr:
            removed = sum((-v[0] for v in rcorr.values() if v[0] < 0), Decimal("0"))
            added = sum((v[0] for v in rcorr.values() if v[0] > 0), Decimal("0"))
            self.stdout.write(
                f"Корректировки поступления (на дату корректировки): "
                f"{len(rcorr)} документо-строк — списано со склада {removed} ед., "
                f"оприходовано {added} ед."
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

        post_qty = sum((p["quantity"] for p in postings), Decimal("0"))
        post_val = sum((p["value"] for p in postings), Decimal("0"))
        wo_stock = [a for (mt, *_r), a in inv_agg.items()
                    if mt == InventoryMovement.WRITEOFF_STOCK and not a["prior_year_loss"]]
        wo_exp = [a for (mt, *_r), a in inv_agg.items()
                  if mt == InventoryMovement.WRITEOFF_EXPENSE and not a["prior_year_loss"]]
        ply = [a for a in inv_agg.values() if a["prior_year_loss"]]  # both kinds
        wo_stock_cost = sum((a["value"] for a in wo_stock), Decimal("0"))
        wo_exp_cost = sum((a["value"] for a in wo_exp), Decimal("0"))
        ply_cost = sum((a["value"] for a in ply), Decimal("0"))
        inv_shortfall = sum((a["shortfall"] for a in inv_agg.values()), Decimal("0"))
        self.stdout.write(
            "Движение запасов: "
            f"оприходование {len(postings)} документо-строк на {post_val} ({post_qty} ед.); "
            f"списание {len(wo_stock)} на {wo_stock_cost}; "
            f"списание на расходы {len(wo_exp)} на {wo_exp_cost}; "
            f"убытки прошлых лет {len(ply)} на {ply_cost}"
            + (f"; без себестоимости {inv_shortfall} ед." if inv_shortfall else "") + "."
        )

        # Add-on («Дополнительные расходы») cost embedded in COGS, per month of sale —
        # the standalone monthly report. res.extra_cogs is the add-on portion (receipt
        # internal expense lines + «Дополнительные расходы» freight) of this sale's FIFO
        # cost, recognized in the sale's month.
        month_agg = {}  # (year, month) -> {"extra": Decimal, "cogs": Decimal}
        for uid, r in enumerate(sales):
            res = results.get(uid)
            if res is None:
                continue
            key = (r.date.year, r.date.month)
            m = month_agg.get(key)
            if m is None:
                m = month_agg[key] = {"extra": Decimal("0"), "cogs": Decimal("0")}
            m["extra"] += res.extra_cogs
            m["cogs"] += res.cogs
        extra_total = sum((m["extra"] for m in month_agg.values()), Decimal("0"))
        self.stdout.write(
            f"Доп. расходы в себестоимости: {len(month_agg)} мес., всего {extra_total}."
        )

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

        # Materialize the kitting-produced lot costs for the single-code audit path.
        lot_costs = [
            KittingLotCost(
                code=p.code, number=(p.ref.split()[-1] if p.ref else ""), date=p.date,
                is_assembly=p.is_assembly, quantity=p.qty, cost=p.cost, computed_at=now,
            )
            for p in produced
        ]

        # Materialize the inventory movement report (postings + costed write-offs).
        movements = [
            InventoryMovement(
                movement_type=mt, number=number, date=d, code=c,
                product=agg["product"], warehouse=agg["warehouse"],
                organization=agg["organization"], quantity=agg["quantity"],
                value=agg["value"], shortfall_qty=agg["shortfall"],
                comment=agg["comment"], prior_year_loss=agg["prior_year_loss"],
                computed_at=now,
            )
            for (mt, number, d, c), agg in inv_agg.items()
        ]
        movements += [
            InventoryMovement(
                movement_type=InventoryMovement.POSTING, number=p["number"], date=p["date"],
                code=p["code"], product=p["product"], warehouse=p["warehouse"],
                organization=p["organization"], quantity=p["quantity"], value=p["value"],
                shortfall_qty=Decimal("0"), comment=p.get("comment", ""),
                prior_year_loss=False, computed_at=now,
            )
            for p in postings
        ]

        # Materialize the monthly add-on-in-COGS report (standalone; one row per month).
        extra_months = [
            ExtraCostInCogs(
                year=y, month=mo, extra_cogs=m["extra"], cogs=m["cogs"], computed_at=now,
            )
            for (y, mo), m in month_agg.items()
        ]

        with transaction.atomic():
            deleted = ProfitEntry.objects.all().delete()[0]
            ProfitEntry.objects.bulk_create(entries, batch_size=1000)
            ProfitProductYear.objects.all().delete()
            ProfitProductYear.objects.bulk_create(summary, batch_size=1000)
            KittingLotCost.objects.all().delete()
            KittingLotCost.objects.bulk_create(lot_costs, batch_size=1000)
            InventoryMovement.objects.all().delete()
            InventoryMovement.objects.bulk_create(movements, batch_size=1000)
            ExtraCostInCogs.objects.all().delete()
            ExtraCostInCogs.objects.bulk_create(extra_months, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f"Готово: удалено {deleted} старых строк, записано {len(entries)} строк прибыли, "
            f"{len(summary)} строк сводки (товар × год), {len(lot_costs)} партий комплектации, "
            f"{len(movements)} движений запасов и {len(extra_months)} строк доп. расходов "
            f"в себестоимости (по месяцам)."
        ))
