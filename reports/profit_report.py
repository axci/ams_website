"""Profit report — revenue / COGS / profit aggregated from :class:`reports.models.ProfitEntry`.

``ProfitEntry`` is the per-sale-line result of the FIFO engine (``compute_cogs``).
This module rolls it up by one chosen dimension — product (code), customer, month,
organization or warehouse — optionally narrowed by date range / organization /
warehouse / price type, for the admin report view and its .xlsx export. The shape
mirrors the [[cashflow-report]] ОДДС (``build_rows`` + ``build_*_xlsx``).
"""
import datetime
import time
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO

import openpyxl
from django.db.models import Count, Max, Sum
from django.db.models.functions import ExtractYear, TruncMonth
from django.utils import timezone
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

_MONTHS_RU = ["", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль",
              "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]

CENTS = Decimal("0.01")
EMPTY_LABEL = "(не указано)"

# On-screen row cap (the .xlsx export is never capped). Grouping by product can
# produce thousands of rows; totals always reflect the full, uncapped data.
HTML_ROW_LIMIT = 1000

# group_by key -> {label, field}. "month"/"year" are special (TruncMonth /
# ExtractYear of sale_date); "code" also pulls a representative product name.
GROUP_BY = {
    "code": {"label": "Товар (код)", "field": "code"},
    "year": {"label": "Год", "field": "year"},
    "counterparty": {"label": "Покупатель", "field": "counterparty"},
    "month": {"label": "Месяц", "field": "sale_date"},
    "organization": {"label": "Организация", "field": "organization"},
    "warehouse": {"label": "Склад", "field": "warehouse"},
}
GROUP_BY_ORDER = ["code", "year", "counterparty", "month", "organization", "warehouse"]

FILTER_FIELDS = ("organization", "warehouse", "price_type")


def normalize_group_by(value):
    return value if value in GROUP_BY else "code"


# The report filters by product a lot (one product at a time) and needs the same
# dropdown values on every render. Both would otherwise scan the whole ProfitEntry
# table each request, which is what made the admin hang. We cache the small,
# rarely-changing lookups (distinct products / dropdown values) per process for a
# few minutes; the table is only rebuilt by compute_cogs (off-hours), so briefly
# stale options are harmless. Caches are keyed by model class so the FIFO and
# average-cost reports (same code, different models) don't share each other's entries.
_CACHE_TTL = 300  # seconds
_index_cache = {}    # summary_model -> {"ts", "codes", "pairs"}
_options_cache = {}  # entry_model -> {"ts", "data"}
_years_cache = {}    # summary_model -> {"ts", "data"}


def _default_models():
    """The FIFO report's (entry, summary) models — the defaults when a caller passes none."""
    from .models import ProfitEntry, ProfitProductYear
    return ProfitEntry, ProfitProductYear


def _product_index(summary_model=None):
    """``(codes_set, [(code, product), …])`` — distinct sold products, cached. Backed
    by the small summary model (a few thousand rows), so resolving a product-name search
    to codes never scans the whole per-sale-line table."""
    if summary_model is None:
        summary_model = _default_models()[1]
    now = time.time()
    c = _index_cache.get(summary_model)
    if c and c["pairs"] is not None and (now - c["ts"]) < _CACHE_TTL:
        return c["codes"], c["pairs"]
    seen, pairs = set(), []
    # .order_by(...) before .distinct() so the Meta ordering columns aren't folded
    # into the SELECT DISTINCT (which would defeat the de-duplication).
    for code, product in (
        summary_model.objects.order_by("code", "product")
        .values_list("code", "product").distinct()
    ):
        if code and code not in seen:
            seen.add(code)
            pairs.append((code, product))
    _index_cache[summary_model] = {"ts": now, "codes": seen, "pairs": pairs}
    return seen, pairs


def summary_years(summary_model=None):
    """Distinct years in the profit summary, newest first (cached). Powers the
    report's «Год» dropdown."""
    if summary_model is None:
        summary_model = _default_models()[1]
    now = time.time()
    c = _years_cache.get(summary_model)
    if c and c["data"] is not None and (now - c["ts"]) < _CACHE_TTL:
        return c["data"]
    # .order_by() clears the Meta ordering so its columns aren't folded into the
    # DISTINCT (which would duplicate years on sqlite and error on Postgres).
    years = sorted(
        {y for y in summary_model.objects.order_by().values_list("year", flat=True).distinct() if y},
        reverse=True,
    )
    _years_cache[summary_model] = {"ts": now, "data": years}
    return years


def resolve_product_codes(value, summary_model=None):
    """Codes for a product filter value: an exact номенклатуры ``code`` (indexed
    lookup on the summary, no scan) or, failing that, every code whose product name
    contains the text (from the cached product index)."""
    if summary_model is None:
        summary_model = _default_models()[1]
    value = (value or "").strip()
    if not value:
        return []
    if summary_model.objects.filter(code=value).exists():  # indexed — fast
        return [value]
    _codes, pairs = _product_index(summary_model)
    needle = value.casefold()
    found, seen = [], set()
    for code, product in pairs:
        if product and needle in product.casefold() and code not in seen:
            seen.add(code)
            found.append(code)
    return found


def _filtered_qs(filters, entry_model=None, summary_model=None):
    if entry_model is None:
        entry_model = _default_models()[0]
    qs = entry_model.objects.all()
    if filters.get("date_from"):
        qs = qs.filter(sale_date__gte=filters["date_from"])
    if filters.get("date_to"):
        qs = qs.filter(sale_date__lte=filters["date_to"])
    if filters.get("year"):
        qs = qs.filter(sale_date__year=filters["year"])
    if filters.get("product"):
        # One product: resolve to code(s) and filter on the indexed `code` column
        # (code__in=[] → an empty report, not the whole table).
        qs = qs.filter(code__in=resolve_product_codes(filters["product"], summary_model))
    for field in FILTER_FIELDS:
        if filters.get(field):
            qs = qs.filter(**{field: filters[field]})
    return qs


def filter_options(entry_model=None, force=False):
    """Distinct values for the report's filter dropdowns (organization / warehouse
    / price type). Cached per process for a few minutes (each is a table scan)."""
    if entry_model is None:
        entry_model = _default_models()[0]
    now = time.time()
    c = _options_cache.get(entry_model)
    if not force and c and c["data"] is not None and (now - c["ts"]) < _CACHE_TTL:
        return c["data"]
    opts = {}
    for field in FILTER_FIELDS:
        opts[field] = sorted(
            v for v in entry_model.objects.values_list(field, flat=True).distinct() if v
        )
    _options_cache[entry_model] = {"ts": now, "data": opts}
    return opts


def _money(v):
    v = (v or Decimal(0)).quantize(CENTS, ROUND_HALF_UP)
    s = f"{v:,.2f}".replace(",", " ")
    return "0.00" if s == "-0.00" else s


def _qty(v):
    v = v or Decimal(0)
    return f"{v:,.3f}".replace(",", " ").rstrip("0").rstrip(".")


def _pct(ratio):
    return "" if ratio is None else f"{ratio * 100:.1f}%"


def _margin(profit, revenue):
    return (profit / revenue) if revenue else None


def summarize_entries_by_code_year(entries, computed_at, model=None):
    """Roll up per-sale-line profit rows into per-(code, year) summary rows (unsaved).
    ``compute_cogs`` / ``compute_avg_cogs`` call this to build the summary in the same pass
    that rebuilds the per-line table, so the two always agree. ``model`` is the summary
    model to instantiate (defaults to the FIFO :class:`ProfitProductYear`)."""
    if model is None:
        model = _default_models()[1]

    acc = {}
    for e in entries:
        k = (e.code, e.sale_date.year)
        a = acc.get(k)
        if a is None:
            a = acc[k] = {
                "product": "", "revenue": Decimal(0), "cogs": Decimal(0),
                "profit": Decimal(0), "quantity": Decimal(0),
                "shortfall_qty": Decimal(0), "lines": 0,
            }
        if e.product and not a["product"]:
            a["product"] = e.product
        a["revenue"] += e.revenue
        a["cogs"] += e.cogs
        a["profit"] += e.profit
        a["quantity"] += e.quantity
        a["shortfall_qty"] += e.shortfall_qty
        a["lines"] += 1
    return [
        model(code=code, year=year, computed_at=computed_at, **vals)
        for (code, year), vals in acc.items()
    ]


def _summary_eligible(group_by, filters):
    """True when the pre-aggregated summary (:class:`ProfitProductYear`) can serve the
    request: a by-code or by-year rollup with no filter finer than a whole year."""
    return (
        group_by in ("code", "year")
        and not filters.get("date_from")
        and not filters.get("date_to")
        and not filters.get("organization")
        and not filters.get("warehouse")
        and not filters.get("price_type")
    )


def _summary_rows(group_by, filters, limit, summary_model=None):
    """``(rows, totals, meta)`` from the per-(code, year) summary model — the fast path
    for the «по товарам» and «по годам» views (a scan of a few thousand rows)."""
    if summary_model is None:
        summary_model = _default_models()[1]

    qs = summary_model.objects.all()
    if filters.get("year"):
        qs = qs.filter(year=filters["year"])
    if filters.get("product"):
        qs = qs.filter(code__in=resolve_product_codes(filters["product"], summary_model))

    key, order = ("year", ["-year"]) if group_by == "year" else ("code", ["-revenue"])
    ann = {
        "revenue": Sum("revenue"), "cogs": Sum("cogs"), "profit": Sum("profit"),
        "quantity": Sum("quantity"), "shortfall": Sum("shortfall_qty"),
        "lines": Sum("lines"),
    }
    if group_by == "code":
        ann["_product"] = Max("product")
    grouped = qs.values(key).annotate(**ann).order_by(*order)

    full_count = grouped.count()
    if limit is not None:
        grouped = grouped[:limit]

    rows = []
    for r in grouped:
        revenue = r["revenue"] or Decimal(0)
        cogs = r["cogs"] or Decimal(0)
        profit = r["profit"] or Decimal(0)
        margin = _margin(profit, revenue)
        rows.append({
            "label": _row_label(group_by, r[key], r),
            "code": (r[key] or "") if group_by == "code" else "",
            "revenue": revenue, "cogs": cogs, "profit": profit,
            "quantity": r["quantity"] or Decimal(0),
            "shortfall": r["shortfall"] or Decimal(0),
            "margin": margin, "lines": r["lines"] or 0,
            "revenue_disp": _money(revenue), "cogs_disp": _money(cogs),
            "profit_disp": _money(profit), "quantity_disp": _qty(r["quantity"] or Decimal(0)),
            "shortfall_disp": _qty(r["shortfall"] or Decimal(0)), "margin_disp": _pct(margin),
        })

    agg = qs.aggregate(
        revenue=Sum("revenue"), cogs=Sum("cogs"), profit=Sum("profit"),
        quantity=Sum("quantity"), shortfall=Sum("shortfall_qty"), lines=Sum("lines"),
    )
    t_rev = agg["revenue"] or Decimal(0)
    t_cogs = agg["cogs"] or Decimal(0)
    t_profit = agg["profit"] or Decimal(0)
    t_qty = agg["quantity"] or Decimal(0)
    t_short = agg["shortfall"] or Decimal(0)
    t_margin = _margin(t_profit, t_rev)
    totals = {
        "revenue": t_rev, "cogs": t_cogs, "profit": t_profit, "quantity": t_qty,
        "shortfall": t_short, "margin": t_margin, "lines": agg["lines"] or 0,
        "revenue_disp": _money(t_rev), "cogs_disp": _money(t_cogs),
        "profit_disp": _money(t_profit), "quantity_disp": _qty(t_qty),
        "shortfall_disp": _qty(t_short), "margin_disp": _pct(t_margin),
    }
    meta = {
        "group_by": group_by, "group_label": GROUP_BY[group_by]["label"],
        "full_count": full_count, "shown": len(rows),
        "truncated": limit is not None and full_count > len(rows),
    }
    return rows, totals, meta


def build_profit_rows(group_by, filters, limit=HTML_ROW_LIMIT, entry_model=None, summary_model=None):
    """Return ``(rows, totals, meta)`` for the chosen grouping.

    ``rows`` is a list of dicts (label + raw Decimals + display strings), capped at
    ``limit`` (None = no cap). ``totals`` is the uncapped grand total. ``meta`` notes
    whether the display was truncated and the full group count. By-code / by-year
    rollups with no sub-year filter are served from the fast summary model; everything
    else reads the per-sale-line model. ``entry_model`` / ``summary_model`` default to the
    FIFO report's (:class:`ProfitEntry` / :class:`ProfitProductYear`); the average-cost
    report passes its own.
    """
    group_by = normalize_group_by(group_by)
    if _summary_eligible(group_by, filters):
        return _summary_rows(group_by, filters, limit, summary_model)

    conf = GROUP_BY[group_by]
    qs = _filtered_qs(filters, entry_model, summary_model)

    if group_by == "month":
        grouped = qs.annotate(_g=TruncMonth("sale_date")).values("_g")
        key = "_g"
        order = ["_g"]
    elif group_by == "year":
        grouped = qs.annotate(_g=ExtractYear("sale_date")).values("_g")
        key = "_g"
        order = ["_g"]
    else:
        grouped = qs.values(conf["field"])
        key = conf["field"]
        order = ["-revenue"]

    ann = {
        "revenue": Sum("revenue"), "cogs": Sum("cogs"), "profit": Sum("profit"),
        "quantity": Sum("quantity"), "shortfall": Sum("shortfall_qty"),
        "lines": Count("id"),
    }
    if group_by == "code":
        ann["_product"] = Max("product")
    grouped = grouped.annotate(**ann).order_by(*order)

    full_count = grouped.count()
    if limit is not None:
        grouped = grouped[:limit]

    rows = []
    for r in grouped:
        revenue = r["revenue"] or Decimal(0)
        cogs = r["cogs"] or Decimal(0)
        profit = r["profit"] or Decimal(0)
        margin = _margin(profit, revenue)
        rows.append({
            "label": _row_label(group_by, r[key], r),
            "code": (r[key] or "") if group_by == "code" else "",
            "revenue": revenue, "cogs": cogs, "profit": profit,
            "quantity": r["quantity"] or Decimal(0),
            "shortfall": r["shortfall"] or Decimal(0),
            "margin": margin, "lines": r["lines"],
            "revenue_disp": _money(revenue), "cogs_disp": _money(cogs),
            "profit_disp": _money(profit), "quantity_disp": _qty(r["quantity"] or Decimal(0)),
            "shortfall_disp": _qty(r["shortfall"] or Decimal(0)), "margin_disp": _pct(margin),
        })

    agg = qs.aggregate(
        revenue=Sum("revenue"), cogs=Sum("cogs"), profit=Sum("profit"),
        quantity=Sum("quantity"), shortfall=Sum("shortfall_qty"),
    )
    t_rev = agg["revenue"] or Decimal(0)
    t_cogs = agg["cogs"] or Decimal(0)
    t_profit = agg["profit"] or Decimal(0)
    t_qty = agg["quantity"] or Decimal(0)
    t_short = agg["shortfall"] or Decimal(0)
    t_margin = _margin(t_profit, t_rev)
    totals = {
        "revenue": t_rev, "cogs": t_cogs, "profit": t_profit, "quantity": t_qty,
        "shortfall": t_short, "margin": t_margin, "lines": qs.count(),
        "revenue_disp": _money(t_rev), "cogs_disp": _money(t_cogs),
        "profit_disp": _money(t_profit), "quantity_disp": _qty(t_qty),
        "shortfall_disp": _qty(t_short), "margin_disp": _pct(t_margin),
    }
    meta = {
        "group_by": group_by, "group_label": conf["label"],
        "full_count": full_count, "shown": len(rows),
        "truncated": limit is not None and full_count > len(rows),
    }
    return rows, totals, meta


def _row_label(group_by, value, row):
    if group_by == "month":
        if not value:
            return EMPTY_LABEL
        return f"{_MONTHS_RU[value.month]} {value.year}"
    if group_by == "year":
        return str(value) if value else EMPTY_LABEL
    if group_by == "code":
        code = value or ""
        product = (row.get("_product") or "").strip()
        if code and product:
            return f"{code} — {product}"
        return code or product or EMPTY_LABEL
    return (value or "").strip() or EMPTY_LABEL


# ---- .xlsx export ----------------------------------------------------------

_HEADER_FILL = PatternFill("solid", fgColor="4472C4")
_TOTAL_FILL = PatternFill("solid", fgColor="D9E1F2")
_NUM_FMT = "#,##0.00;-#,##0.00"
_QTY_FMT = "#,##0.###"
_PCT_FMT = "0.0%;-0.0%"

# (header, row-key, number-format or None, width)
_COLUMNS = [
    ("Выручка", "revenue", _NUM_FMT, 16),
    ("Себестоимость", "cogs", _NUM_FMT, 16),
    ("Прибыль", "profit", _NUM_FMT, 16),
    ("Рентабельность", "margin", _PCT_FMT, 14),
    ("Количество", "quantity", _QTY_FMT, 13),
    ("Без себест., кол-во", "shortfall", _QTY_FMT, 16),
    ("Строк", "lines", "#,##0", 8),
]


def build_profit_xlsx(group_by, filters, entry_model=None, summary_model=None,
                      title="Отчёт прибыли (FIFO)"):
    """Return the profit report (all rows, uncapped) for the chosen grouping as
    formatted .xlsx bytes. ``title`` is the sheet's heading (the average-cost report
    passes its own); ``entry_model`` / ``summary_model`` default to the FIFO models."""
    group_by = normalize_group_by(group_by)
    rows, totals, meta = build_profit_rows(
        group_by, filters, limit=None, entry_model=entry_model, summary_model=summary_model,
    )

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "profit"
    ws.sheet_view.showGridLines = False

    thin = Side(style="thin", color="BFBFBF")
    med = Side(style="medium", color="808080")
    thin_border = Border(left=thin, right=thin, top=thin, bottom=thin)
    total_border = Border(left=thin, right=thin, top=med, bottom=thin)
    ncols = 1 + len(_COLUMNS)

    # Title + the active filters.
    ws.cell(row=1, column=1, value=f"{title} — по: {meta['group_label']}").font = Font(bold=True, size=14)
    bits = []
    if filters.get("year"):
        bits.append(f"год: {filters['year']}")
    if filters.get("date_from") or filters.get("date_to"):
        bits.append(f"период {filters.get('date_from') or '…'} — {filters.get('date_to') or '…'}")
    if filters.get("product"):
        bits.append(f"товар: {filters['product']}")
    for field, name in (("organization", "организация"), ("warehouse", "склад"), ("price_type", "тип цены")):
        if filters.get(field):
            bits.append(f"{name}: {filters[field]}")
    ws.cell(row=2, column=1, value="; ".join(bits) if bits else "все данные").font = Font(italic=True, color="666666")

    # Header (row 3).
    head = ws.cell(row=3, column=1, value=meta["group_label"])
    head.font = Font(bold=True, color="FFFFFF")
    head.fill = _HEADER_FILL
    head.alignment = Alignment(vertical="center")
    head.border = thin_border
    for i, (title, _key, _fmt, _w) in enumerate(_COLUMNS, start=2):
        cell = ws.cell(row=3, column=i, value=title)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")
        cell.border = thin_border
    ws.row_dimensions[3].height = 28

    r = 4
    for row in rows:
        lbl = ws.cell(row=r, column=1, value=row["label"])
        lbl.border = thin_border
        lbl.alignment = Alignment(vertical="center")
        for i, (_title, key, fmt, _w) in enumerate(_COLUMNS, start=2):
            cell = ws.cell(row=r, column=i)
            cell.border = thin_border
            cell.alignment = Alignment(horizontal="right", vertical="center")
            v = row[key]
            if key == "margin":
                cell.value = float(v) if v is not None else None
            elif key == "lines":
                cell.value = v
            else:
                cell.value = float(v)
            if fmt:
                cell.number_format = fmt
        r += 1

    # «Итого» row.
    tl = ws.cell(row=r, column=1, value="Итого")
    tl.font = Font(bold=True)
    tl.fill = _TOTAL_FILL
    tl.border = total_border
    for i, (_title, key, fmt, _w) in enumerate(_COLUMNS, start=2):
        cell = ws.cell(row=r, column=i)
        cell.border = total_border
        cell.fill = _TOTAL_FILL
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal="right", vertical="center")
        v = totals[key]
        if key == "margin":
            cell.value = float(v) if v is not None else None
        elif key == "lines":
            cell.value = v
        else:
            cell.value = float(v)
        if fmt:
            cell.number_format = fmt

    # Column widths: the group column is wide (product names), the rest fixed.
    ws.column_dimensions["A"].width = 56 if group_by == "code" else 30
    for i, (_title, _key, _fmt, width) in enumerate(_COLUMNS, start=2):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "B4"
    if r > 4:
        ws.auto_filter.ref = f"A3:{get_column_letter(ncols)}{r - 1}"

    stream = BytesIO()
    wb.save(stream)
    return stream.getvalue()


def parse_date(value):
    """Lenient YYYY-MM-DD parse for the report's date inputs (None on empty/bad)."""
    if not value:
        return None
    try:
        return datetime.date.fromisoformat(value.strip())
    except (ValueError, AttributeError):
        return None
