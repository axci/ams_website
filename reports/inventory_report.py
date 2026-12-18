"""Inventory movement report — «Оприходование», «Списание» and «Списание на расходы»
aggregated from :class:`reports.models.InventoryMovement`.

``InventoryMovement`` is the materialized output of the FIFO engine (``compute_cogs``):
postings are valued by the 1С feed, write-offs at their FIFO landed cost. This module
rolls those rows up **by product (code)** for the admin report's on-screen summary, and
also builds the .xlsx export (a summary sheet plus a per-document drill-down sheet),
optionally narrowed by date range / year / organization / warehouse / product. The shape
mirrors the [[profit-report]] (``build_*_rows`` + ``build_*_xlsx``) and reuses its
money/quantity/date helpers.
"""
from decimal import Decimal
from io import BytesIO

import openpyxl
from django.db.models import Count, Max, Q, Sum
from django.db.models.functions import ExtractYear
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .profit_report import _money, _qty, parse_date  # noqa: F401 (parse_date re-exported)

EMPTY_LABEL = "(не указано)"
HTML_ROW_LIMIT = 1000  # on-screen cap; the .xlsx export is never capped

FILTER_FIELDS = ("organization", "warehouse")


def is_prior_year_loss(comment):
    """True when a write-off's document comment marks it as a loss from previous years
    («убытки прошлых лет» and wording variants). Case-insensitive; matches when both
    roots «убыт» and «прошл» are present, so it also catches «убыток прошлого года»,
    «списание убытков прошлых периодов», etc. ``compute_cogs`` evaluates this once per
    write-off and stores the result on ``InventoryMovement.prior_year_loss``."""
    c = (comment or "").casefold()
    return "убыт" in c and "прошл" in c


def _filtered_qs(filters):
    from .models import InventoryMovement

    qs = InventoryMovement.objects.all()
    if filters.get("date_from"):
        qs = qs.filter(date__gte=filters["date_from"])
    if filters.get("date_to"):
        qs = qs.filter(date__lte=filters["date_to"])
    if filters.get("year"):
        qs = qs.filter(date__year=filters["year"])
    for field in FILTER_FIELDS:
        if filters.get(field):
            qs = qs.filter(**{field: filters[field]})
    if filters.get("product"):
        v = filters["product"].strip()
        # Exact номенклатуры code (indexed) or a substring of the product name — the
        # inventory table is small, so the icontains scan is cheap.
        qs = qs.filter(Q(code__iexact=v) | Q(product__icontains=v))
    return qs


def filter_options():
    """Distinct organization / warehouse values for the report's filter dropdowns."""
    from .models import InventoryMovement

    opts = {}
    for field in FILTER_FIELDS:
        opts[field] = sorted(
            v for v in InventoryMovement.objects.values_list(field, flat=True).distinct() if v
        )
    return opts


def summary_years():
    """Distinct years present in the inventory movements, newest first."""
    from .models import InventoryMovement

    return sorted(
        {
            y for y in InventoryMovement.objects.order_by()
            .annotate(_y=ExtractYear("date")).values_list("_y", flat=True).distinct() if y
        },
        reverse=True,
    )


def _blank_row(code):
    return {
        "code": code, "product": "",
        "post_qty": Decimal(0), "post_val": Decimal(0),
        "wos_qty": Decimal(0), "wos_val": Decimal(0),
        "woe_qty": Decimal(0), "woe_val": Decimal(0),
        "ply_qty": Decimal(0), "ply_val": Decimal(0),   # «убытки прошлых лет» (both kinds)
        "shortfall": Decimal(0), "docs": 0,
    }


def build_inventory_rows(filters, limit=HTML_ROW_LIMIT):
    """Return ``(rows, totals, meta)`` summarizing the movements per product (code).

    Each row carries quantity + value for each of the three movement types — posting
    «Оприходование» (``post_*``), stock write-off «Списание» (``wos_*``) and expense
    write-off «Списание на расходы» (``woe_*``) — plus the uncosted write-off quantity
    (``shortfall``). ``rows`` is capped at ``limit`` (None = no cap), ``totals`` is the
    uncapped grand total, and ``meta`` notes truncation. Rows are ordered by total
    movement value, largest first.
    """
    from .models import InventoryMovement

    qs = _filtered_qs(filters)
    grouped = qs.values("code", "movement_type", "prior_year_loss").annotate(
        qty=Sum("quantity"), val=Sum("value"), short=Sum("shortfall_qty"),
        docs=Count("id"), _product=Max("product"),
    )

    by_code = {}
    for g in grouped:
        code = g["code"] or ""
        row = by_code.get(code) or by_code.setdefault(code, _blank_row(code))
        if g["_product"] and not row["product"]:
            row["product"] = g["_product"]
        qv = g["qty"] or Decimal(0)
        vv = g["val"] or Decimal(0)
        sv = g["short"] or Decimal(0)
        row["docs"] += g["docs"] or 0
        mt = g["movement_type"]
        if mt == InventoryMovement.POSTING:
            row["post_qty"] += qv
            row["post_val"] += vv
        elif g["prior_year_loss"]:
            # A prior-year-loss write-off (either kind) — its own category, kept out of
            # the ordinary «Списание» / «Списание на расходы» figures.
            row["ply_qty"] += qv
            row["ply_val"] += vv
            row["shortfall"] += sv
        elif mt == InventoryMovement.WRITEOFF_STOCK:
            row["wos_qty"] += qv
            row["wos_val"] += vv
            row["shortfall"] += sv
        elif mt == InventoryMovement.WRITEOFF_EXPENSE:
            row["woe_qty"] += qv
            row["woe_val"] += vv
            row["shortfall"] += sv

    rows = []
    for row in by_code.values():
        product = (row["product"] or "").strip()
        if row["code"] and product:
            row["label"] = f"{row['code']} — {product}"
        else:
            row["label"] = row["code"] or product or EMPTY_LABEL
        row["_tot"] = row["post_val"] + row["wos_val"] + row["woe_val"] + row["ply_val"]
        _decorate(row)
        rows.append(row)
    rows.sort(key=lambda r: (-r["_tot"], r["code"]))

    full_count = len(rows)
    shown = rows if limit is None else rows[:limit]

    totals = _blank_row("")
    for row in rows:  # uncapped totals
        for k in ("post_qty", "post_val", "wos_qty", "wos_val", "woe_qty", "woe_val",
                  "ply_qty", "ply_val", "shortfall", "docs"):
            totals[k] += row[k]
    _decorate(totals)

    meta = {
        "group_label": "Товар (код)",
        "full_count": full_count, "shown": len(shown),
        "truncated": limit is not None and full_count > len(shown),
    }
    return shown, totals, meta


def _decorate(row):
    for k in ("post_qty", "wos_qty", "woe_qty", "ply_qty", "shortfall"):
        row[k + "_disp"] = _qty(row[k])
    for k in ("post_val", "wos_val", "woe_val", "ply_val"):
        row[k + "_disp"] = _money(row[k])


# ---- .xlsx export ----------------------------------------------------------

_HEADER_FILL = PatternFill("solid", fgColor="4472C4")
_TOTAL_FILL = PatternFill("solid", fgColor="D9E1F2")
_NUM_FMT = "#,##0.00;-#,##0.00"
_QTY_FMT = "#,##0.###"

# Summary sheet: (header, row-key, number-format, width).
_SUMMARY_COLUMNS = [
    ("Оприходование, кол-во", "post_qty", _QTY_FMT, 18),
    ("Оприходование, сумма", "post_val", _NUM_FMT, 18),
    ("Списание, кол-во", "wos_qty", _QTY_FMT, 16),
    ("Списание, себест.", "wos_val", _NUM_FMT, 16),
    ("Списание на расходы, кол-во", "woe_qty", _QTY_FMT, 22),
    ("Списание на расходы, себест.", "woe_val", _NUM_FMT, 22),
    ("Убытки прошлых лет, кол-во", "ply_qty", _QTY_FMT, 22),
    ("Убытки прошлых лет, себест.", "ply_val", _NUM_FMT, 22),
    ("Без себест., кол-во", "shortfall", _QTY_FMT, 16),
]

# Drill-down sheet: (header, width).
_DOC_COLUMNS = [
    ("Вид движения", 20), ("Номер", 18), ("Дата", 12), ("Код", 16),
    ("Номенклатура", 46), ("Склад", 22), ("Организация", 22),
    ("Количество", 13), ("Сумма / себест.", 16), ("Без себест.", 13),
    ("Убытки прошл. лет", 15), ("Комментарий", 40),
]

_THIN = Side(style="thin", color="BFBFBF")
_MED = Side(style="medium", color="808080")
_THIN_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_TOTAL_BORDER = Border(left=_THIN, right=_THIN, top=_MED, bottom=_THIN)


def _filter_caption(filters):
    bits = []
    if filters.get("year"):
        bits.append(f"год: {filters['year']}")
    if filters.get("date_from") or filters.get("date_to"):
        bits.append(f"период {filters.get('date_from') or '…'} — {filters.get('date_to') or '…'}")
    if filters.get("product"):
        bits.append(f"товар: {filters['product']}")
    for field, name in (("organization", "организация"), ("warehouse", "склад")):
        if filters.get(field):
            bits.append(f"{name}: {filters[field]}")
    return "; ".join(bits) if bits else "все данные"


def _header_cell(ws, row, col, value, *, center=False):
    cell = ws.cell(row=row, column=col, value=value)
    cell.font = Font(bold=True, color="FFFFFF")
    cell.fill = _HEADER_FILL
    cell.alignment = Alignment(
        wrap_text=center, vertical="center",
        horizontal="center" if center else "left",
    )
    cell.border = _THIN_BORDER
    return cell


# Код and Номенклатура are separate columns so the code can be sorted / filtered /
# VLOOKUP-ed on its own; the movement columns follow.
_LABEL_COLS = 2


def _write_summary_sheet(ws, rows, totals, filters):
    ws.sheet_view.showGridLines = False
    ncols = _LABEL_COLS + len(_SUMMARY_COLUMNS)
    first_num = _LABEL_COLS + 1
    ws.cell(row=1, column=1, value="Движение запасов (FIFO) — по товарам").font = Font(bold=True, size=14)
    ws.cell(row=2, column=1, value=_filter_caption(filters)).font = Font(italic=True, color="666666")

    _header_cell(ws, 3, 1, "Код")
    _header_cell(ws, 3, 2, "Номенклатура")
    for i, (title, _key, _fmt, _w) in enumerate(_SUMMARY_COLUMNS, start=first_num):
        _header_cell(ws, 3, i, title, center=True)
    ws.row_dimensions[3].height = 28

    r = 4
    for row in rows:
        code_cell = ws.cell(row=r, column=1, value=row["code"])
        code_cell.border = _THIN_BORDER
        name_cell = ws.cell(row=r, column=2, value=row["product"])
        name_cell.border = _THIN_BORDER
        for i, (_title, key, fmt, _w) in enumerate(_SUMMARY_COLUMNS, start=first_num):
            cell = ws.cell(row=r, column=i, value=float(row[key]))
            cell.border = _THIN_BORDER
            cell.alignment = Alignment(horizontal="right")
            cell.number_format = fmt
        r += 1

    tl = ws.cell(row=r, column=1, value="Итого")
    tl.font = Font(bold=True)
    tl.fill = _TOTAL_FILL
    tl.border = _TOTAL_BORDER
    blank = ws.cell(row=r, column=2, value="")  # keep the total row styled across both labels
    blank.fill = _TOTAL_FILL
    blank.border = _TOTAL_BORDER
    for i, (_title, key, fmt, _w) in enumerate(_SUMMARY_COLUMNS, start=first_num):
        cell = ws.cell(row=r, column=i, value=float(totals[key]))
        cell.border = _TOTAL_BORDER
        cell.fill = _TOTAL_FILL
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal="right")
        cell.number_format = fmt

    ws.column_dimensions["A"].width = 16
    ws.column_dimensions["B"].width = 46
    for i, (_title, _key, _fmt, width) in enumerate(_SUMMARY_COLUMNS, start=first_num):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = f"{get_column_letter(first_num)}4"
    if r > 4:
        ws.auto_filter.ref = f"A3:{get_column_letter(ncols)}{r - 1}"


def _write_documents_sheet(ws, qs):
    from .models import InventoryMovement

    ws.sheet_view.showGridLines = False
    type_label = dict(InventoryMovement.TYPE_CHOICES)
    for i, (title, _w) in enumerate(_DOC_COLUMNS, start=1):
        _header_cell(ws, 1, i, title, center=True)
    ws.row_dimensions[1].height = 24

    r = 2
    for m in qs.order_by("date", "movement_type", "number", "code").iterator(chunk_size=2000):
        values = [
            type_label.get(m.movement_type, m.movement_type), m.number, m.date.isoformat(),
            m.code, m.product, m.warehouse, m.organization,
            float(m.quantity), float(m.value), float(m.shortfall_qty),
            "Да" if m.prior_year_loss else "", m.comment,
        ]
        for i, (val, (_title, _w)) in enumerate(zip(values, _DOC_COLUMNS), start=1):
            cell = ws.cell(row=r, column=i, value=val)
            cell.border = _THIN_BORDER
            if i in (8, 9, 10):  # numeric columns
                cell.alignment = Alignment(horizontal="right")
                cell.number_format = _QTY_FMT if i in (8, 10) else _NUM_FMT
        r += 1

    for i, (_title, width) in enumerate(_DOC_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"
    if r > 2:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(_DOC_COLUMNS))}{r - 1}"


def build_inventory_xlsx(filters):
    """Return the inventory movement report as formatted .xlsx bytes: sheet 1 is the
    per-product summary (uncapped), sheet 2 the per-document drill-down."""
    rows, totals, _meta = build_inventory_rows(filters, limit=None)

    wb = openpyxl.Workbook()
    summary = wb.active
    summary.title = "Сводка"
    _write_summary_sheet(summary, rows, totals, filters)

    docs = wb.create_sheet("Документы")
    _write_documents_sheet(docs, _filtered_qs(filters))

    stream = BytesIO()
    wb.save(stream)
    return stream.getvalue()
