"""Recompute the FIFO profit report (``reports.ProfitEntry``) from the already-synced
cost and revenue mirrors.

This is the engine behind the profit report. It is **DB-only** — it reads no 1С
feed — so it runs wherever the database is (on the VPS after the office-side syncs
push data, or office-side over the tunnel right after ``sync_sales``). FIFO is
path-dependent from the very first movement, so every run is a **full replay**: it
rebuilds the whole ``ProfitEntry`` table (delete-all + bulk_create), like the 1С
mirrors full-refresh.

Pipeline (the arithmetic lives in :mod:`reports.costing`, which has no DB):

1. **Freight** — distribute each «Дополнительные расходы» document's total over its
   goods lines by value, keyed to a receipt line by (receipt number, date, code).
2. **Corrections** — net each receipt correction's quantity/sum delta by the same key.
3. **Inbound lots** — opening balances «Ввод начальных остатков» (the earliest lots,
   at their stated value), receipt goods lines (landed cost = line value + the
   receipt's own expense lines + the freight from step 1 ± the delta from step 2),
   plus inventory-count surplus («Оприходование»).
4. **Outbound draws** — direct sales «Продажа покупателю» (costed → a profit row),
   plus write-offs (stock «Списание» and «Списание на расходы») that consume lots
   but produce no row. «Перемещение» is skipped (company-wide FIFO is location-free),
   and commission/OZON flows are out of scope (separate report).
5. **Replay** per product ``code`` in date order → a FIFO COGS per sale line.

See [[profit-report]] for the costing decisions and their caveats (notably the
shortfall when a product predates the opening-balance start).
"""
from collections import defaultdict
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from reports.costing import CostResult, Draw, Lot, allocate, run_fifo
from reports.models import (
    AddExpense,
    AddExpenseLine,
    OpeningBalanceLine,
    ProfitEntry,
    Receipt,
    ReceiptCorrection,
    ReceiptCorrectionLine,
    ReceiptLine,
    Sale,
    SaleLine,
    StockAdjustment,
    StockAdjustmentLine,
    Transfer,
    TransferLine,
)

# Receipt operation types that add inventory we cost here. «Возврат от комиссионера»
# is intentionally excluded — it is a commission/OZON flow, handled by a separate
# report (consistent with excluding «Передача на комиссию» / «Выкуп комиссионером»
# on the sales side).
PURCHASE = "Поступление от поставщика"
RETURN_FROM_CUSTOMER = "Возврат от покупателя"
INBOUND_RECEIPT_TYPES = (PURCHASE, RETURN_FROM_CUSTOMER)

CHUNK = 5000


def _dec(value):
    if isinstance(value, Decimal):
        return value
    if value in (None, ""):
        return Decimal("0")
    return Decimal(str(value))


class Command(BaseCommand):
    help = "Пересчитать отчёт прибыли (FIFO): reports.ProfitEntry из поступлений и продаж."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Посчитать и показать итоги, но не записывать ProfitEntry в БД.",
        )

    def handle(self, *args, **opts):
        freight, orphan_freight = self._addexpense_freight()
        corr = self._correction_deltas()
        lots, lot_stats = self._inbound_lots(freight, corr)
        draws, sale_meta, draw_stats = self._outbound_draws()

        results, stats = run_fifo(lots, draws)

        revenue_total = sum((m[9] for m in sale_meta), Decimal("0"))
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
        if orphan_freight:
            self.stdout.write(self.style.WARNING(
                f"Доставка без привязки к поступлению: {orphan_freight} "
                f"(строки доп. расходов без распознанного поступления)."
            ))
        if draw_stats["sale_no_code"]:
            self.stdout.write(self.style.WARNING(
                f"Строк продаж без кода номенклатуры: {draw_stats['sale_no_code']} "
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
        for uid, m in enumerate(sale_meta):
            r = results.get(uid) or CostResult()
            number, date, code, product, counterparty, organization, warehouse, \
                price_type, quantity, revenue = m
            entries.append(ProfitEntry(
                sale_number=number, sale_date=date, code=code, product=product,
                counterparty=counterparty, organization=organization,
                warehouse=warehouse, price_type=price_type, quantity=quantity,
                revenue=revenue, cogs=r.cogs, costed_qty=r.costed_qty,
                shortfall_qty=r.shortfall_qty, profit=revenue - r.cogs,
                computed_at=now,
            ))

        with transaction.atomic():
            deleted = ProfitEntry.objects.all().delete()[0]
            ProfitEntry.objects.bulk_create(entries, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f"Готово: удалено {deleted} старых строк, записано {len(entries)} строк прибыли."
        ))

    # ---- step 1: freight from «Дополнительные расходы» --------------------------

    def _addexpense_freight(self):
        """``{(receipt_number, receipt_date, code): freight}`` — each addexpense
        document's total distributed over its goods lines by value. Returns that
        map plus the freight that could not be tied to a receipt (orphan)."""
        amounts = {r["id"]: _dec(r["amount"]) for r in AddExpense.objects.values("id", "amount")}
        goods = defaultdict(list)
        qs = AddExpenseLine.objects.filter(is_expense=False).values(
            "document_id", "receipt_number", "receipt_date", "code", "line_sum",
        )
        for row in qs.iterator(chunk_size=CHUNK):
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

    # ---- step 2: receipt-correction deltas -------------------------------------

    def _correction_deltas(self):
        """``{(receipt_number, receipt_date, code): [qty_delta, sum_delta]}`` for
        corrections of goods receipts (folded into the receipt lot)."""
        corr = defaultdict(lambda: [Decimal("0"), Decimal("0")])
        qs = ReceiptCorrectionLine.objects.filter(
            is_expense=False,
            document__corrected_type=ReceiptCorrection.CORRECTED_RECEIPT,
        ).values(
            "document__corrected_number", "document__corrected_date", "code",
            "quantity", "quantity_before", "line_sum", "sum_before",
        )
        for row in qs.iterator(chunk_size=CHUNK):
            key = (row["document__corrected_number"], row["document__corrected_date"], row["code"])
            corr[key][0] += _dec(row["quantity"]) - _dec(row["quantity_before"])
            corr[key][1] += _dec(row["line_sum"]) - _dec(row["sum_before"])
        return corr

    # ---- step 3: inbound lots --------------------------------------------------

    def _inbound_lots(self, freight, corr):
        raw = []  # (sortkey, code, date, qty, cost)

        # Opening balances «Ввод начальных остатков» — the earliest lots (src -1 so
        # they precede same-day receipts). Aggregated to one lot per code across all
        # warehouses/orgs (company-wide FIFO); value is taken as-is (unit cost =
        # value / quantity).
        opening = {}  # code -> [earliest_date, qty, value]
        for row in OpeningBalanceLine.objects.values(
            "document__date", "code", "quantity", "line_sum",
        ).iterator(chunk_size=CHUNK):
            rec = opening.get(row["code"])
            d = row["document__date"]
            if rec is None:
                opening[row["code"]] = [d, _dec(row["quantity"]), _dec(row["line_sum"])]
            else:
                if d < rec[0]:
                    rec[0] = d
                rec[1] += _dec(row["quantity"])
                rec[2] += _dec(row["line_sum"])
        for code, (d, qty, value) in opening.items():
            if qty > 0:
                raw.append(((d, -1, "", code), code, d, qty, value))

        # Receipts: landed cost = line value + receipt's own expense lines (spread
        # by value) + addexpense freight ± correction delta, aggregated per code.
        rc_lines = defaultdict(list)
        line_qs = ReceiptLine.objects.filter(
            receipt__operation_type__in=INBOUND_RECEIPT_TYPES,
        ).values("receipt_id", "is_expense", "code", "quantity", "line_sum")
        for row in line_qs.iterator(chunk_size=CHUNK):
            rc_lines[row["receipt_id"]].append(row)

        for rc in Receipt.objects.filter(
            operation_type__in=INBOUND_RECEIPT_TYPES,
        ).values("id", "number", "date").iterator(chunk_size=CHUNK):
            lines = rc_lines.get(rc["id"])
            if not lines:
                continue
            goods = [l for l in lines if not l["is_expense"]]
            if not goods:
                continue
            exp_total = sum((_dec(l["line_sum"]) for l in lines if l["is_expense"]), Decimal("0"))
            internal = allocate(exp_total, [_dec(g["line_sum"]) for g in goods])
            qty_by_code = defaultdict(lambda: Decimal("0"))
            val_by_code = defaultdict(lambda: Decimal("0"))
            for g, extra in zip(goods, internal):
                qty_by_code[g["code"]] += _dec(g["quantity"])
                val_by_code[g["code"]] += _dec(g["line_sum"]) + extra
            for code in list(qty_by_code):
                key = (rc["number"], rc["date"], code)
                val_by_code[code] += freight.get(key, Decimal("0"))
                if key in corr:
                    qd, sd = corr[key]
                    qty_by_code[code] += qd
                    val_by_code[code] += sd
            for code, qty in qty_by_code.items():
                if qty > 0:
                    raw.append(((rc["date"], 0, rc["number"], code), code, rc["date"], qty, val_by_code[code]))

        # Inventory-count surplus («Оприходование») at its line value.
        si_lines = defaultdict(list)
        for row in StockAdjustmentLine.objects.filter(
            document__direction=StockAdjustment.INFLOW,
        ).values("document_id", "code", "quantity", "line_sum").iterator(chunk_size=CHUNK):
            si_lines[row["document_id"]].append(row)
        for doc in StockAdjustment.objects.filter(
            direction=StockAdjustment.INFLOW,
        ).values("id", "number", "date").iterator(chunk_size=CHUNK):
            for l in si_lines.get(doc["id"], []):
                qty = _dec(l["quantity"])
                if qty > 0:
                    raw.append(((doc["date"], 1, doc["number"], l["code"]), l["code"], doc["date"], qty, _dec(l["line_sum"])))

        raw.sort(key=lambda t: t[0])
        lots = [Lot(code=t[1], date=t[2], rank=i, qty=t[3], cost=t[4]) for i, t in enumerate(raw)]
        return lots, {"receipts": len(rc_lines)}

    # ---- step 4: outbound draws ------------------------------------------------

    def _outbound_draws(self):
        raw = []  # (sortkey, code, date, qty, is_sale, uid)
        sale_meta = []  # uid -> tuple(number,date,code,product,counterparty,org,warehouse,price_type,qty,revenue)
        sale_no_code = 0

        sale_qs = SaleLine.objects.filter(document__operation_type=Sale.SALE).values(
            "document__number", "document__date", "document__counterparty",
            "document__organization", "document__warehouse", "document__price_type",
            "code", "product", "warehouse", "quantity", "line_sum",
        )
        for row in sale_qs.iterator(chunk_size=CHUNK):
            uid = len(sale_meta)
            warehouse = row["warehouse"] or row["document__warehouse"]
            qty = _dec(row["quantity"])
            if not row["code"]:
                sale_no_code += 1
            sale_meta.append((
                row["document__number"], row["document__date"], row["code"],
                row["product"], row["document__counterparty"],
                row["document__organization"], warehouse,
                row["document__price_type"], qty, _dec(row["line_sum"]),
            ))
            raw.append(((row["document__date"], 0, row["document__number"], row["code"]),
                        row["code"], row["document__date"], qty, True, uid))

        # Write-offs: stock «Списание» ...
        so_lines = defaultdict(list)
        for row in StockAdjustmentLine.objects.filter(
            document__direction=StockAdjustment.OUTFLOW,
        ).values("document_id", "code", "quantity").iterator(chunk_size=CHUNK):
            so_lines[row["document_id"]].append(row)
        for doc in StockAdjustment.objects.filter(
            direction=StockAdjustment.OUTFLOW,
        ).values("id", "number", "date").iterator(chunk_size=CHUNK):
            for l in so_lines.get(doc["id"], []):
                qty = _dec(l["quantity"])
                if qty > 0:
                    raw.append(((doc["date"], 1, doc["number"], l["code"]), l["code"], doc["date"], qty, False, -1))

        # ... and «Списание на расходы» (transfer write-off to expenses).
        wo_lines = defaultdict(list)
        for row in TransferLine.objects.filter(
            document__operation_type=Transfer.WRITEOFF,
        ).values("document_id", "code", "quantity").iterator(chunk_size=CHUNK):
            wo_lines[row["document_id"]].append(row)
        for doc in Transfer.objects.filter(
            operation_type=Transfer.WRITEOFF,
        ).values("id", "number", "date").iterator(chunk_size=CHUNK):
            for l in wo_lines.get(doc["id"], []):
                qty = _dec(l["quantity"])
                if qty > 0:
                    raw.append(((doc["date"], 2, doc["number"], l["code"]), l["code"], doc["date"], qty, False, -1))

        raw.sort(key=lambda t: t[0])
        draws = [Draw(code=t[1], date=t[2], rank=i, qty=t[3], is_sale=t[4], uid=t[5])
                 for i, t in enumerate(raw)]
        return draws, sale_meta, {"sale_no_code": sale_no_code}
