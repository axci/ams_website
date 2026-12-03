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
    (freight/corrections already folded in). ``rank`` breaks same-date ties."""

    code: str
    date: _date
    rank: int
    qty: Decimal
    cost: Decimal
    ref: str = ""  # source-document label, for the per-product cost-audit trace

    @property
    def unit_cost(self):
        return self.cost / self.qty if self.qty else Decimal("0")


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


@dataclass
class CostResult:
    """FIFO outcome for one sale line. ``cogs`` covers ``costed_qty`` only; a
    positive ``shortfall_qty`` means that many units had no lot (cost missing)."""

    cogs: Decimal = Decimal("0.00")
    costed_qty: Decimal = Decimal("0")
    shortfall_qty: Decimal = Decimal("0")


@dataclass
class FifoStats:
    """Run totals, for logging / sanity-checking."""

    sale_lines: int = 0
    sale_cogs: Decimal = Decimal("0.00")
    sale_shortfall_qty: Decimal = Decimal("0")
    writeoff_moves: int = 0
    writeoff_cost: Decimal = Decimal("0.00")
    writeoff_shortfall_qty: Decimal = Decimal("0")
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


def run_fifo(lots, draws, trace=None):
    """Replay ``lots`` (inbound) and ``draws`` (outbound) per code in date order.

    Returns ``(results, stats)`` where ``results`` maps each sale draw's ``uid``
    to a :class:`CostResult`, and ``stats`` is a :class:`FifoStats` summary.
    Inputs are not mutated.

    If ``trace`` is a list, a :class:`TraceEvent` is appended for every movement
    (in processing order), recording the lots each draw consumed and the acting
    code's running balance — this powers the per-product cost-audit report.
    Passing no ``trace`` (the default) leaves the behaviour and return value
    exactly as the costing path uses them.
    """
    # One ordered event stream: phase 0 = inbound (applied first on a given day),
    # phase 1 = outbound. Sort is total and deterministic via (date, phase, rank).
    events = [(lot.date, 0, lot.rank, lot) for lot in lots]
    events += [(dr.date, 1, dr.rank, dr) for dr in draws]
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    queues = {}  # code -> deque of [qty_remaining, unit_cost, ref, date]
    results = {}
    stats = FifoStats(lots=len(lots))

    for _d, phase, rank, obj in events:
        if phase == 0:  # inbound lot
            if obj.qty > 0:
                queues.setdefault(obj.code, deque()).append(
                    [obj.qty, obj.unit_cost, obj.ref, obj.date]
                )
            if trace is not None:
                bq, bc = _queue_balance(queues.get(obj.code))
                trace.append(TraceEvent(
                    kind="in", date=obj.date, rank=rank, code=obj.code, ref=obj.ref,
                    qty_in=obj.qty, cost_in=obj.cost, unit_in=obj.unit_cost,
                    bal_qty=bq, bal_cost=bc,
                ))
            continue
        # outbound draw — consume FIFO
        need = obj.qty
        cost = Decimal("0")
        costed = Decimal("0")
        consumed = []
        q = queues.get(obj.code)
        while need > 0 and q:
            front = q[0]
            take = front[0] if front[0] < need else need
            cost += take * front[1]
            costed += take
            if trace is not None:
                consumed.append(TraceConsume(
                    lot_ref=front[2], lot_date=front[3], qty=take, unit_cost=front[1],
                    cost=(take * front[1]).quantize(CENTS, ROUND_HALF_UP),
                ))
            front[0] -= take
            need -= take
            if front[0] <= 0:
                q.popleft()
        shortfall = need if need > 0 else Decimal("0")
        cost = cost.quantize(CENTS, ROUND_HALF_UP)
        if obj.is_sale:
            results[obj.uid] = CostResult(cogs=cost, costed_qty=costed, shortfall_qty=shortfall)
            stats.sale_lines += 1
            stats.sale_cogs += cost
            stats.sale_shortfall_qty += shortfall
        else:
            stats.writeoff_moves += 1
            stats.writeoff_cost += cost
            stats.writeoff_shortfall_qty += shortfall
        if trace is not None:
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
