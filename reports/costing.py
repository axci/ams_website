"""Pure FIFO costing engine for the profit report (no Django, no DB).

``compute_cogs`` (the management command) pulls the cost and revenue sides out of
the DB, turns them into the small value objects below, and calls :func:`run_fifo`
to replay every stock movement **per product code** in date order, assigning a
FIFO cost of goods sold to each sale line. Keeping the algorithm here — free of
the ORM — makes it unit-testable without a database.

Costing decisions (see the command and [[profit-report]] for the why):

* **Company-wide per product.** One FIFO queue per ``code`` across all
  warehouses/organizations; warehouse is only a reporting dimension on the sale.
  «Перемещение» (warehouse transfer) is therefore cost-neutral and never reaches
  this engine.
* **Landed cost.** A receipt lot's cost already includes allocated freight
  (the receipt's own expense lines + linked «Дополнительные расходы») and any
  receipt-correction delta — the command folds those in before building lots, so
  here a :class:`Lot` just carries a total ``cost`` for its ``qty``.
* **Write-offs consume lots** (stock «Списание», «Списание на расходы») so later
  sales draw from the correct remaining lots, but they produce no profit row.
* **Shortfall, not a guess.** When a sale runs out of lots (goods received before
  the data/opening-balance start), the uncosted quantity is reported as
  ``shortfall_qty`` rather than invented — it goes to zero once opening stock is
  loaded.

Ordering: on the same date, inbound is applied before outbound (so goods received
that day can be sold that day); ties beyond the date fall back to the integer
``rank`` the command assigns in a deterministic (date, number, line) order.
"""
from collections import deque
from dataclasses import dataclass, field
from datetime import date as _date
from decimal import ROUND_HALF_UP, Decimal

CENTS = Decimal("0.01")


def _dec(value):
    if isinstance(value, Decimal):
        return value
    if value in (None, ""):
        return Decimal("0")
    return Decimal(str(value))


def allocate(total, weights):
    """Split ``total`` into ``len(weights)`` parts proportional to ``weights``,
    each quantized to a cent, **conserving the total exactly** (the last part
    absorbs the rounding remainder). All-zero (or negative-sum) weights → an equal
    split. Used to distribute freight over a receipt's goods by value."""
    total = _dec(total)
    n = len(weights)
    if n == 0:
        return []
    if n == 1:
        return [total.quantize(CENTS, ROUND_HALF_UP)]
    weights = [_dec(w) for w in weights]
    wsum = sum(weights, Decimal("0"))
    out = []
    running = Decimal("0")
    if wsum <= 0:  # nothing to weight by — divide equally
        each = (total / n).quantize(CENTS, ROUND_HALF_UP)
        for _ in range(n - 1):
            out.append(each)
            running += each
        out.append((total - running).quantize(CENTS, ROUND_HALF_UP))
        return out
    for i, w in enumerate(weights):
        if i < n - 1:
            part = (total * w / wsum).quantize(CENTS, ROUND_HALF_UP)
            out.append(part)
            running += part
        else:
            out.append((total - running).quantize(CENTS, ROUND_HALF_UP))
    return out


@dataclass(frozen=True)
class Lot:
    """An inbound quantity of a product available for sale, at a total ``cost``
    (freight/corrections already folded in). ``rank`` breaks same-date ties.
    ``extra`` is the add-on portion contained in ``cost`` (a receipt's own expense
    lines + «Дополнительные расходы» freight) — carried so the replay can report how
    much of a sale's COGS is add-on cost; it is 0 for lots with no add-ons (opening
    balances, surplus, corrections)."""

    code: str
    date: _date
    rank: int
    qty: Decimal
    cost: Decimal
    ref: str = ""  # source-document label, for the per-product cost-audit trace
    extra: Decimal = Decimal("0")  # add-on (internal expenses + freight) within cost

    @property
    def unit_cost(self):
        return self.cost / self.qty if self.qty else Decimal("0")

    @property
    def extra_unit(self):
        return self.extra / self.qty if self.qty else Decimal("0")


@dataclass(frozen=True)
class Draw:
    """An outbound consumption of a product. ``is_sale`` marks a «Продажа
    покупателю» line (which gets a costed result keyed by ``uid``); otherwise it
    is a write-off, consumed to keep lots correct but not reported."""

    code: str
    date: _date
    rank: int
    qty: Decimal
    is_sale: bool
    uid: int = -1
    ref: str = ""  # source-document label, for the per-product cost-audit trace


@dataclass(frozen=True)
class Transform:
    """A kitting transformation «Комплектация запасов» at a point in time: consume
    ``consume`` (a tuple of ``(code, qty)``) from stock by FIFO and create
    ``produce`` (a tuple of ``(code, qty)``), splitting the **exact** consumed cost
    across the produced lots in proportion to their quantity — so inventory value is
    conserved through the transformation. «Сборка» consumes the components and
    produces the kit; «Разборка» consumes the kit and produces the components.

    ``rank`` breaks same-date ties. In the replay a transform is applied AFTER that
    day's inbound lots (so components/kits received the same day are available) and
    BEFORE that day's outbound draws (so a kit built today can be sold today)."""

    date: _date
    rank: int
    consume: tuple   # ((code, qty), …) drawn by FIFO
    produce: tuple   # ((code, qty), …) created from the consumed cost
    ref: str = ""
    is_assembly: bool = True


@dataclass
class ProducedLot:
    """A lot created by a :class:`Transform` (the kit for «Сборка», a component for
    «Разборка») with the cost the FIFO replay assigned it. ``compute_cogs``
    materializes these so the per-product cost-audit can replay a single code
    without re-running every other code's kitting."""

    code: str
    date: _date
    rank: int
    qty: Decimal
    cost: Decimal
    ref: str = ""
    is_assembly: bool = True


@dataclass
class WriteoffCost:
    """The FIFO cost the replay assigned to one write-off draw (stock «Списание» or
    «Списание на расходы»). ``compute_cogs`` collects these to materialize the
    inventory movement report — the per-document cost that otherwise only shows up
    aggregated in :class:`FifoStats`. ``rank`` is the draw's rank (the command sets
    it to the draw's index in the outbound list, so it maps back to the source
    document). ``shortfall`` is the quantity that had no lot (uncosted)."""

    code: str
    date: _date
    rank: int
    qty: Decimal
    cost: Decimal
    shortfall: Decimal = Decimal("0")


@dataclass
class CostResult:
    """FIFO outcome for one sale line. ``cogs`` covers ``costed_qty`` only; a
    positive ``shortfall_qty`` means that many units had no lot (cost missing).
    ``extra_cogs`` is the add-on (internal expenses + «Дополнительные расходы»
    freight) portion contained in ``cogs``."""

    cogs: Decimal = Decimal("0.00")
    costed_qty: Decimal = Decimal("0")
    shortfall_qty: Decimal = Decimal("0")
    extra_cogs: Decimal = Decimal("0.00")


@dataclass
class FifoStats:
    """Run totals, for logging / sanity-checking."""

    sale_lines: int = 0
    sale_cogs: Decimal = Decimal("0.00")
    sale_shortfall_qty: Decimal = Decimal("0")
    writeoff_moves: int = 0
    writeoff_cost: Decimal = Decimal("0.00")
    writeoff_shortfall_qty: Decimal = Decimal("0")
    transforms: int = 0
    assembled_lots: int = 0
    assembled_cost: Decimal = Decimal("0.00")
    transform_shortfall_qty: Decimal = Decimal("0")
    lots: int = 0
    codes: int = 0
    leftover_qty: Decimal = Decimal("0")
    leftover_cost: Decimal = Decimal("0.00")


@dataclass
class TraceConsume:
    """One FIFO lot a draw drew from (for the per-product cost-audit report)."""

    lot_ref: str
    lot_date: _date
    qty: Decimal
    unit_cost: Decimal
    cost: Decimal


@dataclass
class TraceEvent:
    """One movement in the per-product cost-audit trace, in (date, phase, rank)
    order. ``bal_qty`` / ``bal_cost`` are the acting code's remaining stock right
    after this event (meaningful when the trace covers a single code)."""

    kind: str  # "in" | "out"
    date: _date
    rank: int
    code: str
    ref: str
    qty_in: Decimal = Decimal("0")
    cost_in: Decimal = Decimal("0")
    unit_in: Decimal = Decimal("0")
    qty_out: Decimal = Decimal("0")
    is_sale: bool = False
    uid: int = -1
    cogs: Decimal = Decimal("0.00")
    shortfall: Decimal = Decimal("0")
    consumed: list = field(default_factory=list)  # list[TraceConsume]
    bal_qty: Decimal = Decimal("0")
    bal_cost: Decimal = Decimal("0.00")


def _queue_balance(q):
    """Remaining (qty, value) of a per-code FIFO queue of ``[qty, unit_cost, …]``."""
    if not q:
        return Decimal("0"), Decimal("0.00")
    qty = sum((item[0] for item in q), Decimal("0"))
    cost = sum((item[0] * item[1] for item in q), Decimal("0"))
    return qty, cost.quantize(CENTS, ROUND_HALF_UP)


def _consume_fifo(q, need, want_trace):
    """Draw ``need`` units from FIFO queue ``q`` (a deque of ``[qty, unit_cost, ref,
    date, extra_unit]``, or ``None``/empty). Returns ``(cost, costed_qty, shortfall,
    consumed, extra_cost)``; ``consumed`` is a list of :class:`TraceConsume` when
    ``want_trace`` else ``[]``, and ``extra_cost`` is the add-on (internal expenses +
    freight) portion contained in ``cost``. Neither ``cost`` nor ``extra_cost`` is
    quantized (callers round). Mutates ``q`` in place."""
    need = _dec(need)
    cost = Decimal("0")
    extra = Decimal("0")
    costed = Decimal("0")
    consumed = []
    while need > 0 and q:
        front = q[0]
        take = front[0] if front[0] < need else need
        cost += take * front[1]
        extra += take * front[4]
        costed += take
        if want_trace:
            consumed.append(TraceConsume(
                lot_ref=front[2], lot_date=front[3], qty=take, unit_cost=front[1],
                cost=(take * front[1]).quantize(CENTS, ROUND_HALF_UP),
            ))
        front[0] -= take
        need -= take
        if front[0] <= 0:
            q.popleft()
    shortfall = need if need > 0 else Decimal("0")
    return cost, costed, shortfall, consumed, extra


def run_fifo(lots, draws, transforms=(), trace=None, produced_out=None, writeoff_out=None):
    """Replay ``lots`` (inbound), ``transforms`` (kitting) and ``draws`` (outbound)
    per code in date order.

    Returns ``(results, stats)`` where ``results`` maps each sale draw's ``uid``
    to a :class:`CostResult`, and ``stats`` is a :class:`FifoStats` summary.
    Inputs are not mutated.

    ``transforms`` (a sequence of :class:`Transform`) are kitting «Комплектация
    запасов» moves: each consumes some codes by FIFO and produces others, carrying
    the exact consumed cost across so a built kit gets a real cost instead of a
    shortfall. On a given day they apply after inbound lots and before outbound
    draws. Default empty — the plain cost/ledger paths pass none.

    If ``trace`` is a list, a :class:`TraceEvent` is appended for every movement
    (in processing order), recording the lots each draw consumed and the acting
    code's running balance — this powers the per-product cost-audit report.
    If ``produced_out`` is a list, a :class:`ProducedLot` is appended for every lot
    a transform creates (with the cost the replay assigned it) — ``compute_cogs``
    materializes these for the single-code audit path.
    If ``writeoff_out`` is a list, a :class:`WriteoffCost` is appended for every
    write-off draw (``is_sale=False``) with the FIFO cost the replay assigned it —
    ``compute_cogs`` materializes these for the inventory movement report.
    Passing none of the optional args leaves the behaviour and return value exactly
    as the plain costing path uses them.
    """
    # One ordered event stream: phase 0 = inbound (applied first on a given day),
    # phase 1 = kitting transform, phase 2 = outbound. Total, deterministic order
    # via (date, phase, rank); ranks need only be unique within their own phase.
    want_trace = trace is not None
    events = [(lot.date, 0, lot.rank, lot) for lot in lots]
    events += [(tf.date, 1, tf.rank, tf) for tf in transforms]
    events += [(dr.date, 2, dr.rank, dr) for dr in draws]
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    queues = {}  # code -> deque of [qty_remaining, unit_cost, ref, date]
    results = {}
    stats = FifoStats(lots=len(lots))

    for _d, phase, rank, obj in events:
        if phase == 0:  # inbound lot
            if obj.qty > 0:
                queues.setdefault(obj.code, deque()).append(
                    [obj.qty, obj.unit_cost, obj.ref, obj.date, obj.extra_unit]
                )
            if want_trace:
                bq, bc = _queue_balance(queues.get(obj.code))
                trace.append(TraceEvent(
                    kind="in", date=obj.date, rank=rank, code=obj.code, ref=obj.ref,
                    qty_in=obj.qty, cost_in=obj.cost, unit_in=obj.unit_cost,
                    bal_qty=bq, bal_cost=bc,
                ))
            continue
        if phase == 1:  # kitting transform — consume codes by FIFO, then produce
            stats.transforms += 1
            total_cost = Decimal("0")
            total_extra = Decimal("0")
            for ccode, cqty in obj.consume:
                cost, _costed, shortfall, consumed, extra = _consume_fifo(
                    queues.get(ccode), cqty, want_trace)
                total_cost += cost
                total_extra += extra
                stats.transform_shortfall_qty += shortfall
                if want_trace:
                    bq, bc = _queue_balance(queues.get(ccode))
                    trace.append(TraceEvent(
                        kind="out", date=obj.date, rank=rank, code=ccode, ref=obj.ref,
                        qty_out=_dec(cqty), is_sale=False,
                        cogs=cost.quantize(CENTS, ROUND_HALF_UP), shortfall=shortfall,
                        consumed=consumed, bal_qty=bq, bal_cost=bc,
                    ))
            produce = [(pc, _dec(pq)) for pc, pq in obj.produce if _dec(pq) > 0]
            splits = allocate(total_cost, [pq for _pc, pq in produce])
            # Carry the consumed add-on cost forward across the produced lots the same
            # way the total cost is split, so a kit built from freight-bearing
            # components reports that add-on when it is later sold.
            extra_splits = allocate(total_extra, [pq for _pc, pq in produce])
            for (pcode, pqty), pcost, pextra in zip(produce, splits, extra_splits):
                unit = pcost / pqty if pqty else Decimal("0")
                extra_unit = pextra / pqty if pqty else Decimal("0")
                queues.setdefault(pcode, deque()).append(
                    [pqty, unit, obj.ref, obj.date, extra_unit])
                stats.assembled_lots += 1
                stats.assembled_cost += pcost
                if produced_out is not None:
                    produced_out.append(ProducedLot(
                        code=pcode, date=obj.date, rank=rank, qty=pqty,
                        cost=pcost.quantize(CENTS, ROUND_HALF_UP), ref=obj.ref,
                        is_assembly=obj.is_assembly,
                    ))
                if want_trace:
                    bq, bc = _queue_balance(queues.get(pcode))
                    trace.append(TraceEvent(
                        kind="in", date=obj.date, rank=rank, code=pcode, ref=obj.ref,
                        qty_in=pqty, cost_in=pcost.quantize(CENTS, ROUND_HALF_UP),
                        unit_in=unit, bal_qty=bq, bal_cost=bc,
                    ))
            continue
        # phase 2: outbound draw — consume FIFO
        cost, costed, shortfall, consumed, extra = _consume_fifo(
            queues.get(obj.code), obj.qty, want_trace)
        cost = cost.quantize(CENTS, ROUND_HALF_UP)
        extra = extra.quantize(CENTS, ROUND_HALF_UP)
        if obj.is_sale:
            results[obj.uid] = CostResult(
                cogs=cost, costed_qty=costed, shortfall_qty=shortfall, extra_cogs=extra)
            stats.sale_lines += 1
            stats.sale_cogs += cost
            stats.sale_shortfall_qty += shortfall
        else:
            stats.writeoff_moves += 1
            stats.writeoff_cost += cost
            stats.writeoff_shortfall_qty += shortfall
            if writeoff_out is not None:
                writeoff_out.append(WriteoffCost(
                    code=obj.code, date=obj.date, rank=rank, qty=obj.qty,
                    cost=cost, shortfall=shortfall,
                ))
        if want_trace:
            bq, bc = _queue_balance(queues.get(obj.code))
            trace.append(TraceEvent(
                kind="out", date=obj.date, rank=rank, code=obj.code, ref=obj.ref,
                qty_out=obj.qty, is_sale=obj.is_sale, uid=obj.uid, cogs=cost,
                shortfall=shortfall, consumed=consumed, bal_qty=bq, bal_cost=bc,
            ))

    stats.codes = len(queues)
    for q in queues.values():
        for item in q:
            stats.leftover_qty += item[0]
            stats.leftover_cost += (item[0] * item[1])
    stats.leftover_cost = stats.leftover_cost.quantize(CENTS, ROUND_HALF_UP)
    return results, stats


def run_average(lots, draws, transforms=()):
    """Replay ``lots`` (inbound), ``transforms`` (kitting) and ``draws`` (outbound) per
    code in date order under **moving (perpetual) weighted-average** costing.

    Each code keeps a running ``[qty, value]``: a receipt adds to both; a draw (sale or
    write-off) takes units at the current average unit cost (``value / qty``), leaving the
    average unchanged; a kitting transform consumes its components at the running average
    and produces the kit(s) at that exact consumed cost (value conserved through the
    transformation). Same inputs and the same ``(date, phase, rank)`` ordering as
    :func:`run_fifo` — inbound (phase 0) before transforms (1) before outbound (2) on a
    given day — so the two engines reconcile on movements and differ only in the costing
    rule.

    Returns ``(results, stats)`` like :func:`run_fifo`: ``results`` maps each sale draw's
    ``uid`` to a :class:`CostResult` (``extra_cogs`` is not tracked here, left 0) and
    ``stats`` is a :class:`FifoStats`. Inputs are not mutated. A draw that exceeds the
    running quantity costs what is on hand and reports the remainder as ``shortfall_qty``
    (stock received before the opening-balance start), exactly as FIFO does.
    """
    events = [(lot.date, 0, lot.rank, lot) for lot in lots]
    events += [(tf.date, 1, tf.rank, tf) for tf in transforms]
    events += [(dr.date, 2, dr.rank, dr) for dr in draws]
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    bal = {}  # code -> [qty_on_hand, value_on_hand]
    results = {}
    stats = FifoStats(lots=len(lots))

    def _take(code, need):
        """Draw ``need`` of ``code`` at the current average. Returns ``(cost, costed,
        shortfall)``; ``cost`` is unquantized (callers round). Mutates ``bal``."""
        need = _dec(need)
        b = bal.get(code)
        if need <= 0 or not b or b[0] <= 0:
            return Decimal("0"), Decimal("0"), (need if need > 0 else Decimal("0"))
        qty, value = b[0], b[1]
        unit = value / qty
        take = qty if qty < need else need
        cost = take * unit
        b[0] = qty - take
        b[1] = value - cost
        if b[0] <= 0:  # fully drawn — clear any residual value from rounding
            b[0] = Decimal("0")
            b[1] = Decimal("0")
        shortfall = need - take
        return cost, take, (shortfall if shortfall > 0 else Decimal("0"))

    for _d, phase, rank, obj in events:
        if phase == 0:  # inbound lot
            if obj.qty > 0:
                b = bal.setdefault(obj.code, [Decimal("0"), Decimal("0")])
                b[0] += obj.qty
                b[1] += obj.cost
            continue
        if phase == 1:  # kitting transform — consume at average, produce at consumed cost
            stats.transforms += 1
            total_cost = Decimal("0")
            for ccode, cqty in obj.consume:
                cost, _costed, shortfall = _take(ccode, cqty)
                total_cost += cost
                stats.transform_shortfall_qty += shortfall
            produce = [(pc, _dec(pq)) for pc, pq in obj.produce if _dec(pq) > 0]
            for (pcode, pqty), pcost in zip(produce, allocate(total_cost, [pq for _pc, pq in produce])):
                b = bal.setdefault(pcode, [Decimal("0"), Decimal("0")])
                b[0] += pqty
                b[1] += pcost
                stats.assembled_lots += 1
                stats.assembled_cost += pcost
            continue
        # phase 2: outbound draw
        cost, costed, shortfall = _take(obj.code, obj.qty)
        cost = cost.quantize(CENTS, ROUND_HALF_UP)
        if obj.is_sale:
            results[obj.uid] = CostResult(
                cogs=cost, costed_qty=costed, shortfall_qty=shortfall, extra_cogs=Decimal("0.00"))
            stats.sale_lines += 1
            stats.sale_cogs += cost
            stats.sale_shortfall_qty += shortfall
        else:
            stats.writeoff_moves += 1
            stats.writeoff_cost += cost
            stats.writeoff_shortfall_qty += shortfall

    stats.codes = len(bal)
    for q, v in bal.values():
        stats.leftover_qty += q
        stats.leftover_cost += v
    stats.leftover_cost = stats.leftover_cost.quantize(CENTS, ROUND_HALF_UP)
    return results, stats
