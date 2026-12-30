"""Detailed Ozon-sales profit report, built from the uploaded Ozon «Отчёт по
начислениям» (accruals ledger) xlsx.

Pipeline (all here; the admin just calls these):

1. ``parse_ozon_workbook`` — read the xlsx (name-based column mapping, tolerant of
   reordering), returning the period and raw accrual dicts.
2. ``store_report`` — persist :class:`~reports.models.OzonReport` + raw
   :class:`~reports.models.OzonAccrual` rows (replacing any report for the same period).
3. ``compute_report`` — aggregate per product (``code`` = Артикул), cost the sold units
   at the FIFO profit report's own unit cost for the period, and materialize
   :class:`~reports.models.OzonSaleProfit`.
4. ``build_rows`` / ``build_ozon_xlsx`` — render the per-product report.

``ozon_net`` per product is Σ of all that code's accruals (revenue minus every Ozon
fee); COGS is each product's Ozon units valued at the FIFO profit report's own unit
cost for the period, so this report reconciles with «Отчёт прибыли (FIFO)» (see
:func:`period_cogs_by_code`); profit = ``ozon_net − cogs``. A **bundle** («набор») sold on
Ozon has no FIFO cost of its own, so it is costed from its components via an uploaded
«состав наборов» (:func:`parse_bundle_workbook` / :func:`store_bundles`, stored as
:class:`~reports.models.OzonBundle` — standing master data, not per-period). Account-level
charges (no Артикул — advertising, subscriptions, …) are stored but excluded from the
per-product P&L; their total is offered separately (:func:`account_level_fees_total`).
"""
import datetime
import re
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO

import openpyxl
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .profit_report import _money, _qty  # shared formatting

# --- charge-type classification (display buckets; `other` is the residual) ----
SALE_TYPE = "Сумма реализации"          # gross sale proceeds (+), carries sold qty
RETURN_SALE_TYPE = "Возврат суммы реализации"  # return of proceeds (−), reduces qty
REVENUE_TYPES = {SALE_TYPE, RETURN_SALE_TYPE}
COMMISSION_TYPES = {"Вознаграждение за продажу", "Возврат вознаграждения"}
ACQUIRING_TYPES = {"Эквайринг"}
PROMOTION_TYPES = {
    "Продвижение бренда", "Звёздные товары", "Продвижение с оплатой за заказ",
    "Ускоренный сбор отзывов",
}
# Logistics is matched by keyword — the family is large and Ozon adds variants.
LOGISTICS_KEYWORDS = ("логистик", "доставк", "drop-off")
# Click-payment advertising: in the accruals file it appears only as account-level rows
# (no Артикул); the per-SKU breakdown comes from the separate «Аналитика продвижения».
AD_CHARGE_TYPE = "Оплата за клик"


def _bucket(charge_type):
    """Display bucket for a charge type, or ``None`` (→ folded into the residual
    ``other``). Never used to compute the net — that is always Σ amount."""
    if charge_type in REVENUE_TYPES:
        return "revenue"
    if charge_type in COMMISSION_TYPES:
        return "commission"
    if charge_type in ACQUIRING_TYPES:
        return "acquiring"
    if charge_type in PROMOTION_TYPES:
        return "promotion"
    c = (charge_type or "").casefold()
    if any(k in c for k in LOGISTICS_KEYWORDS):
        return "logistics"
    return None


# --- parsing ----------------------------------------------------------------

_HEADER_KEYS = {  # model field -> substrings that identify its header cell (casefolded)
    "accrual_id": ("id начисл",),
    "date": ("дата начисл",),
    "service_group": ("группа услуг",),
    "charge_type": ("тип начисл",),
    "code": ("артикул",),
    "sku": ("sku",),
    "product": ("название товар",),
    "quantity": ("количество",),
    "scheme": ("схема работы",),
    "amount": ("сумма итого",),
}
_REQUIRED = ("charge_type", "code", "quantity", "amount")
_PERIOD_RE = re.compile(r"(\d{2}\.\d{2}\.\d{4})\s*[-–—]\s*(\d{2}\.\d{2}\.\d{4})")


def _dec(v, places="0.01"):
    if v in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(v)).quantize(Decimal(places), ROUND_HALF_UP)
    except (ArithmeticError, ValueError):
        return Decimal("0")


def _as_date(v):
    if isinstance(v, datetime.datetime):
        return v.date()
    if isinstance(v, datetime.date):
        return v
    if isinstance(v, str) and v.strip():
        for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
            try:
                return datetime.datetime.strptime(v.strip()[:10], fmt).date()
            except ValueError:
                pass
    return None


def _norm_sku(v):
    """Normalize a SKU cell to a string for joining (Ozon stores SKU as an integer)."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return ""
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else str(v)
    return str(v).strip()


def _build_header_map(cells):
    """Map model field -> column index from a header row, by matching substrings."""
    mapping = {}
    for idx, cell in enumerate(cells):
        text = str(cell or "").casefold().strip()
        if not text:
            continue
        for field, subs in _HEADER_KEYS.items():
            if field in mapping:
                continue
            if any(s in text for s in subs):
                mapping[field] = idx
                break
    return mapping


def _looks_like_header(cells):
    text = " | ".join(str(c or "").casefold() for c in cells)
    return "артикул" in text and "сумма итого" in text


def parse_ozon_workbook(f):
    """Parse an Ozon accruals xlsx file object. Returns ``((period_from, period_to),
    rows)`` where each row is a dict of :class:`~reports.models.OzonAccrual` field
    values. Raises ``ValueError`` if the header or period cannot be found."""
    wb = openpyxl.load_workbook(f, read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        header_map = None
        title = None
        rows = []
        for raw in ws.iter_rows(values_only=True):
            if raw is None:
                continue
            cells = list(raw)
            if header_map is None:
                if _looks_like_header(cells):
                    header_map = _build_header_map(cells)
                    missing = [k for k in _REQUIRED if k not in header_map]
                    if missing:
                        raise ValueError(
                            "В файле не найдены обязательные колонки: "
                            + ", ".join(missing)
                        )
                    continue
                if title is None:
                    for c in cells:
                        if isinstance(c, str) and "период" in c.casefold():
                            title = c
                            break
                continue
            rec = _row_to_record(cells, header_map)
            if rec is not None:
                rows.append(rec)
    finally:
        wb.close()

    if header_map is None:
        raise ValueError("Не найден заголовок таблицы (нет колонок «Артикул»/«Сумма итого»).")
    period = _parse_period(title, rows)
    return period, rows


def _get(cells, idx):
    return cells[idx] if idx is not None and idx < len(cells) else None


def _row_to_record(cells, hm):
    charge_type = str(_get(cells, hm.get("charge_type")) or "").strip()
    code = str(_get(cells, hm.get("code")) or "").strip()
    amount = _dec(_get(cells, hm.get("amount")))
    # Skip blank / footer rows (no type, no money, no product).
    if not charge_type and amount == 0 and not code:
        return None
    return {
        "accrual_id": str(_get(cells, hm.get("accrual_id")) or "").strip()[:64],
        "date": _as_date(_get(cells, hm.get("date"))),
        "service_group": str(_get(cells, hm.get("service_group")) or "").strip()[:128],
        "charge_type": charge_type[:255],
        "code": code[:64],
        "sku": _norm_sku(_get(cells, hm.get("sku")))[:64],
        "product": str(_get(cells, hm.get("product")) or "").strip()[:255],
        "quantity": _dec(_get(cells, hm.get("quantity")), "0.001"),
        "amount": amount,
        "scheme": str(_get(cells, hm.get("scheme")) or "").strip()[:16],
    }


def _parse_period(title, rows):
    if title:
        m = _PERIOD_RE.search(title)
        if m:
            pf = datetime.datetime.strptime(m.group(1), "%d.%m.%Y").date()
            pt = datetime.datetime.strptime(m.group(2), "%d.%m.%Y").date()
            return pf, pt
    dates = [r["date"] for r in rows if r["date"]]
    if dates:
        return min(dates), max(dates)
    raise ValueError("Не удалось определить период отчёта (ни заголовок, ни даты строк).")


# --- storage ----------------------------------------------------------------

def store_report(period, filename, rows):
    """Replace any report for ``period`` and store the raw rows. Returns the report."""
    from .models import OzonAccrual, OzonReport

    pf, pt = period
    with transaction.atomic():
        OzonReport.objects.filter(period_from=pf, period_to=pt).delete()
        report = OzonReport.objects.create(
            period_from=pf, period_to=pt, filename=(filename or "")[:255], row_count=len(rows),
        )
        OzonAccrual.objects.bulk_create(
            [OzonAccrual(report=report, **r) for r in rows], batch_size=2000,
        )
    return report


# --- advertising report («Аналитика продвижения») ---------------------------

def _ad_header_cols(header):
    """(sku_index, spend_index) from an ad-report header row, or ``None`` if it is not
    the data header (missing SKU or «Расход»)."""
    sku_j = spend_j = None
    for j, cell in enumerate(header):
        text = str(cell or "").casefold().strip()
        if sku_j is None and text == "sku":
            sku_j = j
        elif spend_j is None and text.startswith("расход"):
            spend_j = j
    if sku_j is None or spend_j is None:
        return None
    return sku_j, spend_j


def parse_ozon_ad_workbook(f):
    """Parse an Ozon «Аналитика продвижения» .xlsx. Returns ``((period_from, period_to),
    spend_by_sku, product_by_sku)`` where ``spend_by_sku`` sums «Расход, ₽» per SKU (one
    SKU can span several campaign rows). Uses normal (non read-only) mode: these files
    are small and their stored sheet dimensions under-report rows in read-only mode."""
    wb = openpyxl.load_workbook(f, data_only=True)
    try:
        title = None
        for name in wb.sheetnames:  # find the sheet with a SKU + «Расход» table
            ws = wb[name]
            rows = list(ws.iter_rows(values_only=True))
            hdr_idx = None
            cols = None
            for i, raw in enumerate(rows[:12]):
                if raw is None:
                    continue
                if title is None:
                    for c in raw:
                        if isinstance(c, str) and "период" in c.casefold():
                            title = c
                            break
                cols = _ad_header_cols(list(raw))
                if cols is not None:
                    hdr_idx = i
                    break
            if hdr_idx is None:
                continue
            sku_j, spend_j = cols
            spend_by_sku, product_by_sku = {}, {}
            for raw in rows[hdr_idx + 1:]:
                if raw is None:
                    continue
                cells = list(raw)
                sku = _norm_sku(_get(cells, sku_j))[:64]
                if not sku:
                    continue
                spend_by_sku[sku] = spend_by_sku.get(sku, Decimal("0")) + _dec(_get(cells, spend_j))
                if sku not in product_by_sku:
                    product_by_sku[sku] = str(_get(cells, sku_j + 1) or "").strip()[:255]
            period = _parse_period(title, [])
            return period, spend_by_sku, product_by_sku
    finally:
        wb.close()
    raise ValueError("Не найден лист с колонками «SKU» и «Расход, ₽» (ожидается «Аналитика продвижения»).")


def store_ad_spend(report, spend_by_sku, product_by_sku):
    """Replace ``report``'s advertising rows with ``spend_by_sku``. Returns the count."""
    from .models import OzonAdSpend

    rows = [
        OzonAdSpend(report=report, sku=sku, product=product_by_sku.get(sku, ""), spend=spend)
        for sku, spend in spend_by_sku.items()
    ]
    with transaction.atomic():
        OzonAdSpend.objects.filter(report=report).delete()
        OzonAdSpend.objects.bulk_create(rows, batch_size=2000)
    return len(rows)


def _sku_to_code(report):
    """SKU → code map from the report's accruals (product rows carry both). 1:1 in
    practice; a conflicting SKU takes its most frequent code."""
    counts = {}
    for r in report.accruals.exclude(sku="").exclude(code="").values("sku", "code"):
        counts.setdefault(r["sku"], Counter())[r["code"]] += 1
    return {sku: c.most_common(1)[0][0] for sku, c in counts.items()}


def ad_spend_by_code(report):
    """Attribute per-SKU ad spend to product codes via the accruals' SKU→code map.
    Returns ``(spend_by_code, matched_total, unmatched_total)`` with positive spends;
    unmatched = SKUs with no code in this report's accruals."""
    sku_code = _sku_to_code(report)
    by_code = {}
    matched = unmatched = Decimal("0")
    for sku, spend in report.ad_spend.values_list("sku", "spend"):
        code = sku_code.get(sku)
        if code is None:
            unmatched += spend
        else:
            by_code[code] = by_code.get(code, Decimal("0")) + spend
            matched += spend
    return by_code, matched, unmatched


# --- bundle composition («состав наборов») ----------------------------------

def _bundle_header_cols(header):
    """``(name_j, code_j, flag_j, qty_j)`` from the «состав наборов» header row, or
    ``None`` if it is not that header. The export is a 1С grouping: «Набор» / «Набор.Код» /
    «Набор.Это набор» / «Количество», with component rows reusing the name/code columns."""
    name_j = code_j = flag_j = qty_j = None
    for j, cell in enumerate(header):
        t = str(cell or "").casefold().strip()
        if not t:
            continue
        if code_j is None and t in ("набор.код", "код набора", "код"):
            code_j = j
        elif flag_j is None and "это набор" in t:
            flag_j = j
        elif qty_j is None and "количество" in t:
            qty_j = j
        elif name_j is None and t == "набор":
            name_j = j
    if code_j is None or flag_j is None or qty_j is None:
        return None
    return (name_j if name_j is not None else 0), code_j, flag_j, qty_j


def parse_bundle_workbook(f):
    """Parse a «состав наборов» .xlsx (bundle compositions). Returns a list of dicts
    ``{bundle_code, bundle_product, code, product, quantity}`` — one per component line,
    with duplicate (bundle, component) lines summed. Only active sets («Это набор» = «Да»)
    are returned; a «Нет» group (a deprecated / non-set item) starts a new group whose lines
    are discarded, so they never bleed into the previous bundle. Normal (non read-only) mode:
    these files are small and 1С's stored sheet dimensions are unreliable in read-only."""
    wb = openpyxl.load_workbook(f, data_only=True)
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            rows = list(ws.iter_rows(values_only=True))
            cols = hdr_idx = None
            for i, raw in enumerate(rows[:10]):
                if raw is None:
                    continue
                cols = _bundle_header_cols(list(raw))
                if cols is not None:
                    hdr_idx = i
                    break
            if hdr_idx is None:
                continue
            name_j, code_j, flag_j, qty_j = cols
            agg = {}  # (bundle_code, component_code) -> row (quantities summed)
            cur_code = cur_name = None  # active bundle, or None inside a discarded group
            for raw in rows[hdr_idx + 1:]:
                if raw is None:
                    continue
                cells = list(raw)
                nm = str(_get(cells, name_j) or "").strip()
                code = str(_get(cells, code_j) or "").strip()
                flag = str(_get(cells, flag_j) or "").strip()
                if code in ("Набор.Код", "Номенклатура.Код"):
                    continue  # a header / repeated sub-header row (never a real code)
                if flag:  # a group header row (the flag is set only on bundle headers)
                    if flag.casefold() == "да":
                        cur_code, cur_name = code, nm
                    else:  # «Нет» — not a set; discard this group's component lines
                        cur_code = cur_name = None
                    continue
                if cur_code is None or not code:
                    continue
                qty = _dec(_get(cells, qty_j), "0.001")
                if qty <= 0:
                    continue
                key = (cur_code[:64], code[:64])
                row = agg.get(key)
                if row is None:
                    agg[key] = {
                        "bundle_code": key[0], "bundle_product": (cur_name or "")[:255],
                        "code": key[1], "product": nm[:255], "quantity": qty,
                    }
                else:
                    row["quantity"] += qty
            return list(agg.values())
    finally:
        wb.close()
    raise ValueError(
        "Не найден лист с составом наборов (ожидаются колонки «Набор.Код», «Это набор», «Количество»)."
    )


def store_bundles(rows):
    """Replace ALL stored bundle compositions with ``rows`` (standing master data, not
    tied to a period). Returns the number of component rows stored."""
    from .models import OzonBundle

    objs = [OzonBundle(**r) for r in rows]
    with transaction.atomic():
        OzonBundle.objects.all().delete()
        OzonBundle.objects.bulk_create(objs, batch_size=2000)
    return len(objs)


def bundle_components(bundle_codes):
    """``{bundle_code: [(component_code, quantity), …]}`` for the given bundle codes,
    from the stored composition. Empty when no «состав наборов» has been uploaded."""
    from .models import OzonBundle

    out = {}
    for b in OzonBundle.objects.filter(bundle_code__in=list(bundle_codes)).values(
        "bundle_code", "code", "quantity",
    ):
        out.setdefault(b["bundle_code"], []).append((b["code"], b["quantity"]))
    return out


# --- aggregation + FIFO COGS ------------------------------------------------

def _blank_agg(code):
    return {
        "code": code, "product": "", "units": Decimal("0"),
        "revenue": Decimal("0"), "commission": Decimal("0"), "logistics": Decimal("0"),
        "acquiring": Decimal("0"), "promotion": Decimal("0"), "ozon_net": Decimal("0"),
    }


def aggregate_by_code(report):
    """Per product (code ≠ ''): ``ozon_net`` (Σ amount), the display buckets, and net
    sold ``units`` (sale qty − return qty). ``other`` is left for the caller as the
    residual so the buckets always sum to ``ozon_net``."""
    agg = {}
    qs = report.accruals.exclude(code="").values(
        "code", "product", "charge_type", "quantity", "amount",
    )
    for r in qs.iterator(chunk_size=5000):
        code = r["code"]
        a = agg.get(code)
        if a is None:
            a = agg[code] = _blank_agg(code)
        amt = r["amount"] or Decimal("0")
        a["ozon_net"] += amt
        if r["product"] and not a["product"]:
            a["product"] = r["product"]
        bucket = _bucket(r["charge_type"])
        if bucket is not None:
            a[bucket] += amt
        ct = r["charge_type"]
        if ct == SALE_TYPE:
            a["units"] += r["quantity"] or Decimal("0")
        elif ct == RETURN_SALE_TYPE:
            a["units"] -= r["quantity"] or Decimal("0")
    return agg


def period_cogs_by_code(units_by_code, period_from, period_to):
    """COGS for each code's Ozon ``units`` ({code: qty}), valued at the **FIFO profit
    report's own unit cost** for the period so the Ozon report reconciles with «Отчёт
    прибыли (FIFO)». Returns ``{code: (cogs, shortfall_qty)}``.

    For each code the unit cost is ``Σcogs / Σcosted_qty`` over that product's costed
    :class:`~reports.models.ProfitEntry` sale lines dated within the period, and the Ozon
    units are multiplied by it. A product's FIFO unit cost does not depend on which channel
    sold it, so this is exactly the cost the profit report assigns that product's sales in
    the period — which is why the two agree. (The earlier standalone replay drew each
    product's Ozon units from its *oldest* lots, because it replayed no prior consumption,
    and so systematically under-stated COGS for any product whose cost had risen.)

    Falls back, for a code Ozon sold but 1С booked no *costed* sale of in the period, to
    that code's most-recent costed unit cost at or before ``period_to``.

    A code with no cost of its own that is a **bundle** («набор», :class:`~reports.models.
    OzonBundle`) is costed from its components: ``Σ component_qty × component_unit_cost``,
    using the same per-component period/most-recent unit costs. This is all-or-nothing — a
    bundle whose components are not *all* costed yields no cost (its quantity becomes
    ``shortfall_qty``) rather than a misleading partial one.

    A code with no own cost and no (fully-costable) composition has no basis in the books,
    so its whole quantity is returned as ``shortfall_qty`` rather than guessed.

    Requires ``compute_cogs`` to have populated ``ProfitEntry``; ``compute_ozon_profit``
    re-runs this after a cost refresh.
    """
    from .models import ProfitEntry

    wanted = {c: q for c, q in units_by_code.items() if q and q > 0}
    if not wanted:
        return {}

    # Bundle compositions for any sold code that is a набор. The component codes also need a
    # unit cost, so fold them into the set we price below.
    comps = bundle_components(wanted)
    need = set(wanted)
    for lines in comps.values():
        need.update(c for c, _q in lines)

    # Unit cost from the profit report's costed sale lines dated inside the period.
    unit = {}
    for r in (
        ProfitEntry.objects
        .filter(code__in=need, sale_date__gte=period_from, sale_date__lte=period_to)
        .values("code").annotate(c=Sum("cogs"), q=Sum("costed_qty"))
    ):
        if r["q"] and r["q"] > 0:
            unit[r["code"]] = r["c"] / r["q"]

    # Fallback for codes with no costed in-period sale: the most-recent costed day's unit
    # cost at/under period_to (grouped per day, ordered ascending → last write per code wins).
    missing = [c for c in need if c not in unit]
    if missing:
        for r in (
            ProfitEntry.objects
            .filter(code__in=missing, sale_date__lte=period_to, costed_qty__gt=0)
            .values("code", "sale_date").annotate(c=Sum("cogs"), q=Sum("costed_qty"))
            .order_by("code", "sale_date")
        ):
            if r["q"] and r["q"] > 0:
                unit[r["code"]] = r["c"] / r["q"]

    cents = Decimal("0.01")
    out = {}
    for code, qty in wanted.items():
        u = unit.get(code)
        if u is not None:  # the code has its own FIFO cost
            out[code] = ((u * qty).quantize(cents, ROUND_HALF_UP), Decimal("0"))
            continue
        lines = comps.get(code)
        if lines and all(cc in unit for cc, _q in lines):  # bundle, every component costed
            bundle_unit = sum((cq * unit[cc] for cc, cq in lines), Decimal("0"))
            out[code] = ((bundle_unit * qty).quantize(cents, ROUND_HALF_UP), Decimal("0"))
            continue
        out[code] = (Decimal("0.00"), qty)  # no own cost, not a (fully-costable) bundle
    return out


def compute_report(report):
    """Aggregate + cost (at the profit report's period unit cost) + materialize
    :class:`OzonSaleProfit` for ``report``. Returns the number of product rows written."""
    from .models import OzonSaleProfit

    agg = aggregate_by_code(report)
    cogs_map = period_cogs_by_code(
        {c: a["units"] for c, a in agg.items()}, report.period_from, report.period_to,
    )
    ad_by_code, _matched, _unmatched = ad_spend_by_code(report)
    now = timezone.now()
    out = []
    for code, a in agg.items():
        accrual_net = a["ozon_net"]  # Σ this code's accruals (before advertising)
        other = accrual_net - (
            a["revenue"] + a["commission"] + a["logistics"] + a["acquiring"] + a["promotion"]
        )
        advertising = -ad_by_code.get(code, Decimal("0"))  # spend → negative cost
        ozon_net = accrual_net + advertising
        cogs, shortfall = cogs_map.get(code, (Decimal("0.00"), Decimal("0")))
        out.append(OzonSaleProfit(
            report=report, code=code, product=a["product"], units=a["units"],
            revenue=a["revenue"], commission=a["commission"], logistics=a["logistics"],
            acquiring=a["acquiring"], promotion=a["promotion"], advertising=advertising,
            other=other, ozon_net=ozon_net, cogs=cogs, shortfall_qty=shortfall,
            profit=ozon_net - cogs, computed_at=now,
        ))
    with transaction.atomic():
        OzonSaleProfit.objects.filter(report=report).delete()
        OzonSaleProfit.objects.bulk_create(out, batch_size=1000)
    return len(out)


def account_level_fees_total(report):
    """Σ amount of rows with no Артикул (advertising, subscriptions, …) — excluded from
    the per-product P&L, shown only as an informational total."""
    return report.accruals.filter(code="").aggregate(s=Sum("amount"))["s"] or Decimal("0")


def account_level_breakdown(report):
    """Account-level (no Артикул) fees split into click-payment advertising vs the rest
    (subscriptions, badges, analytics …). Returns ``(click_total, other_total)`` — both
    signed as in the file. When an ad report is uploaded the click portion is attributed
    per product, so only ``other_total`` stays unattributable."""
    qs = report.accruals.filter(code="")
    click = qs.filter(charge_type=AD_CHARGE_TYPE).aggregate(s=Sum("amount"))["s"] or Decimal("0")
    total = qs.aggregate(s=Sum("amount"))["s"] or Decimal("0")
    return click, total - click


# --- on-screen rows ---------------------------------------------------------

_VAL_KEYS = ("revenue", "commission", "logistics", "acquiring", "promotion", "advertising",
             "other", "ozon_net", "cogs", "profit")


def _margin(profit, revenue):
    if not revenue:
        return Decimal("0")
    return (profit / revenue * 100).quantize(Decimal("0.1"), ROUND_HALF_UP)


def _footnote(report, advertising_total):
    """Amounts shown below the table but kept OUT of the per-product P&L: the account-level
    fees that cannot be tied to a product, and (if an ad report is loaded) the ad spend
    split into attributed-by-SKU vs unmatched. ``advertising_total`` is Σ of the stored
    (negative) advertising, so ``-advertising_total`` is the attributed spend."""
    click, other_acct = account_level_breakdown(report)
    ad_total = report.ad_spend.aggregate(s=Sum("spend"))["s"] or Decimal("0")
    ad_matched = -advertising_total
    ad_unmatched = ad_total - ad_matched
    return {
        "has_ads": report.ad_spend.exists(),
        "ad_total_disp": _money(ad_total),
        "ad_matched_disp": _money(ad_matched),
        "ad_unmatched_disp": _money(ad_unmatched),
        "account_other": other_acct,
        "account_other_disp": _money(other_acct),
        "account_all": click + other_acct,
        "account_all_disp": _money(click + other_acct),
    }


def build_rows(report):
    """Return ``(rows, totals, footnote)`` for the on-screen report (per product, most
    profitable first). ``footnote`` holds amounts excluded from the P&L (see
    :func:`_footnote`)."""
    rows = []
    totals = {k: Decimal("0") for k in _VAL_KEYS}
    totals["units"] = Decimal("0")
    totals["shortfall_qty"] = Decimal("0")
    for p in report.profits.all():  # ordered by -profit (model Meta)
        row = {
            "code": p.code, "product": p.product,
            "units_disp": _qty(p.units), "shortfall_qty": p.shortfall_qty,
            "shortfall_disp": _qty(p.shortfall_qty), "margin": _margin(p.profit, p.revenue),
            "profit_neg": p.profit < 0,
        }
        for k in _VAL_KEYS:
            v = getattr(p, k)
            row[k + "_disp"] = _money(v)
            totals[k] += v
        totals["units"] += p.units
        totals["shortfall_qty"] += p.shortfall_qty
        rows.append(row)

    totals_disp = {k + "_disp": _money(totals[k]) for k in _VAL_KEYS}
    totals_disp["units_disp"] = _qty(totals["units"])
    totals_disp["shortfall_disp"] = _qty(totals["shortfall_qty"])
    totals_disp["shortfall_qty"] = totals["shortfall_qty"]
    totals_disp["margin"] = _margin(totals["profit"], totals["revenue"])
    totals_disp["profit_neg"] = totals["profit"] < 0
    totals_disp["count"] = len(rows)
    return rows, totals_disp, _footnote(report, totals["advertising"])


# --- .xlsx export -----------------------------------------------------------

_HEADER_FILL = PatternFill("solid", fgColor="4472C4")
_TOTAL_FILL = PatternFill("solid", fgColor="D9E1F2")
_NUM_FMT = "#,##0.00;-#,##0.00"
_QTY_FMT = "#,##0.###"
_THIN = Side(style="thin", color="BFBFBF")
_MED = Side(style="medium", color="808080")
_THIN_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_TOTAL_BORDER = Border(left=_THIN, right=_THIN, top=_MED, bottom=_THIN)

# (header, model attr, number-format or "qty"/"pct", width)
_COLUMNS = [
    ("Код", "code", None, 16),
    ("Номенклатура", "product", None, 46),
    ("Кол-во", "units", "qty", 10),
    ("Выручка", "revenue", _NUM_FMT, 15),
    ("Комиссия", "commission", _NUM_FMT, 14),
    ("Логистика", "logistics", _NUM_FMT, 14),
    ("Эквайринг", "acquiring", _NUM_FMT, 13),
    ("Продвижение", "promotion", _NUM_FMT, 14),
    ("Реклама", "advertising", _NUM_FMT, 14),
    ("Прочие", "other", _NUM_FMT, 13),
    ("Итого Ozon", "ozon_net", _NUM_FMT, 15),
    ("Себестоимость", "cogs", _NUM_FMT, 15),
    ("Прибыль", "profit", _NUM_FMT, 15),
    ("Без себест.", "shortfall_qty", "qty", 12),
]


def _header_cell(ws, row, col, value, *, center=False):
    cell = ws.cell(row=row, column=col, value=value)
    cell.font = Font(bold=True, color="FFFFFF")
    cell.fill = _HEADER_FILL
    cell.alignment = Alignment(
        wrap_text=center, vertical="center", horizontal="center" if center else "left",
    )
    cell.border = _THIN_BORDER
    return cell


def build_ozon_xlsx(report):
    """Return the per-product Ozon profit report as formatted .xlsx bytes (one sheet)."""
    from .models import OzonSaleProfit

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Прибыль Ozon"
    ws.sheet_view.showGridLines = False
    ncols = len(_COLUMNS)

    ws.cell(row=1, column=1, value="Прибыль Ozon по товарам").font = Font(bold=True, size=14)
    ws.cell(
        row=2, column=1,
        value=f"период {report.period_from} — {report.period_to}",
    ).font = Font(italic=True, color="666666")
    for i, (title, _attr, fmt, _w) in enumerate(_COLUMNS, start=1):
        _header_cell(ws, 3, i, title, center=(fmt is not None))

    def _write(r, obj, border, fill=None, bold=False):
        for i, (_t, attr, fmt, _w) in enumerate(_COLUMNS, start=1):
            v = getattr(obj, attr, "") if not isinstance(obj, dict) else obj.get(attr, "")
            cell = ws.cell(row=r, column=i, value=(float(v) if fmt else v))
            cell.border = border
            if fill:
                cell.fill = fill
            if bold:
                cell.font = Font(bold=True)
            if fmt and fmt != "qty":
                cell.number_format = fmt
                cell.alignment = Alignment(horizontal="right")
            elif fmt == "qty":
                cell.number_format = _QTY_FMT
                cell.alignment = Alignment(horizontal="right")

    r = 4
    totals = {k: Decimal("0") for k in ("units", "revenue", "commission", "logistics",
              "acquiring", "promotion", "advertising", "other", "ozon_net", "cogs", "profit",
              "shortfall_qty")}
    for p in report.profits.all():
        _write(r, p, _THIN_BORDER)
        for k in totals:
            totals[k] += getattr(p, k)
        r += 1

    total_obj = {"code": "Итого", "product": "", **{k: totals[k] for k in totals}}
    _write(r, total_obj, _TOTAL_BORDER, fill=_TOTAL_FILL, bold=True)

    for i, (_t, _attr, _fmt, width) in enumerate(_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "C4"
    if r > 4:
        ws.auto_filter.ref = f"A3:{get_column_letter(ncols)}{r - 1}"

    stream = BytesIO()
    wb.save(stream)
    return stream.getvalue()
