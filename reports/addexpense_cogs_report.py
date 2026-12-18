"""Monthly «Дополнительные расходы» in COGS report.

Reads the materialized :class:`reports.models.ExtraCostInCogs` (one row per calendar
month, produced by ``compute_cogs``) and rolls it up for the admin report's on-screen
table and .xlsx export: for each month, the add-on cost (receipt expense lines +
«Дополнительные расходы» documents) embedded in that month's cost of goods sold, the
whole COGS, and the add-on share. Optionally narrowed by year / date range.

This is a standalone report — it reads its own table and does not touch the profit or
inventory reports. Money formatting and date parsing are reused from the
[[profit-report]] module.
"""
from decimal import Decimal
from io import BytesIO

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .profit_report import _money, parse_date  # noqa: F401 (shared helpers)

MONTHS_RU = [
    "", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
]


def _ym(year, month):
    """A single sortable/comparable integer for a (year, month)."""
    return year * 12 + (month - 1)


def _filtered_rows(filters):
    """Return the ExtraCostInCogs rows matching the filters as a list of model
    instances. The table is tiny (one row per month), so the date-range filter is
    applied in Python — no ORM month arithmetic needed."""
    from .models import ExtraCostInCogs

    qs = ExtraCostInCogs.objects.all()
    if filters.get("year"):
        qs = qs.filter(year=filters["year"])
    rows = list(qs)

    df, dt = filters.get("date_from"), filters.get("date_to")
    if df:
        lo = _ym(df.year, df.month)
        rows = [r for r in rows if _ym(r.year, r.month) >= lo]
    if dt:
        hi = _ym(dt.year, dt.month)
        rows = [r for r in rows if _ym(r.year, r.month) <= hi]
    return rows


def summary_years():
    """Distinct years present in the report, newest first."""
    from .models import ExtraCostInCogs

    return sorted(
        {y for y in ExtraCostInCogs.objects.values_list("year", flat=True).distinct()},
        reverse=True,
    )


def _share(extra, cogs):
    if not cogs:
        return Decimal("0")
    return (extra / cogs * 100).quantize(Decimal("0.1"))


def build_rows(filters):
    """Return ``(rows, totals)`` — one row per month (newest first) with the add-on cost
    in COGS, the whole COGS and the add-on share (%). ``totals`` is the grand total."""
    rows = []
    tot_extra = Decimal("0")
    tot_cogs = Decimal("0")
    for r in _filtered_rows(filters):
        extra = r.extra_cogs or Decimal("0")
        cogs = r.cogs or Decimal("0")
        tot_extra += extra
        tot_cogs += cogs
        rows.append({
            "year": r.year, "month": r.month,
            "month_name": MONTHS_RU[r.month] if 1 <= r.month <= 12 else str(r.month),
            "extra_cogs": extra, "cogs": cogs, "share": _share(extra, cogs),
            "extra_cogs_disp": _money(extra), "cogs_disp": _money(cogs),
        })
    rows.sort(key=lambda row: (-row["year"], -row["month"]))

    totals = {
        "extra_cogs": tot_extra, "cogs": tot_cogs, "share": _share(tot_extra, tot_cogs),
        "extra_cogs_disp": _money(tot_extra), "cogs_disp": _money(tot_cogs),
        "months": len(rows),
    }
    return rows, totals


# ---- .xlsx export ----------------------------------------------------------

_HEADER_FILL = PatternFill("solid", fgColor="4472C4")
_TOTAL_FILL = PatternFill("solid", fgColor="D9E1F2")
_NUM_FMT = "#,##0.00;-#,##0.00"
_THIN = Side(style="thin", color="BFBFBF")
_MED = Side(style="medium", color="808080")
_THIN_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_TOTAL_BORDER = Border(left=_THIN, right=_THIN, top=_MED, bottom=_THIN)

# (header, row-key, width); value columns formatted as money, "Доля, %" as its own.
_COLUMNS = [
    ("Год", "year", 10),
    ("Месяц", "month_name", 16),
    ("Доп. расходы в себест.", "extra_cogs", 24),
    ("Себестоимость продаж", "cogs", 24),
    ("Доля, %", "share", 12),
]


def _filter_caption(filters):
    bits = []
    if filters.get("year"):
        bits.append(f"год: {filters['year']}")
    if filters.get("date_from") or filters.get("date_to"):
        bits.append(f"период {filters.get('date_from') or '…'} — {filters.get('date_to') or '…'}")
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


def build_xlsx(filters):
    """Return the monthly add-on-in-COGS report as formatted .xlsx bytes (one sheet)."""
    rows, totals = build_rows(filters)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "По месяцам"
    ws.sheet_view.showGridLines = False
    ncols = len(_COLUMNS)

    ws.cell(row=1, column=1, value="Доп. расходы в себестоимости продаж — по месяцам").font = Font(bold=True, size=14)
    ws.cell(row=2, column=1, value=_filter_caption(filters)).font = Font(italic=True, color="666666")

    for i, (title, _key, _w) in enumerate(_COLUMNS, start=1):
        _header_cell(ws, 3, i, title, center=(i > 2))

    r = 4
    for row in rows:
        for i, (_title, key, _w) in enumerate(_COLUMNS, start=1):
            cell = ws.cell(row=r, column=i, value=_cell_value(row, key))
            cell.border = _THIN_BORDER
            if key in ("extra_cogs", "cogs"):
                cell.alignment = Alignment(horizontal="right")
                cell.number_format = _NUM_FMT
            elif key == "share":
                cell.alignment = Alignment(horizontal="right")
        r += 1

    tl = ws.cell(row=r, column=1, value="Итого")
    tl.font = Font(bold=True)
    tl.fill = _TOTAL_FILL
    tl.border = _TOTAL_BORDER
    blank = ws.cell(row=r, column=2, value="")
    blank.fill = _TOTAL_FILL
    blank.border = _TOTAL_BORDER
    for i, (_title, key, _w) in enumerate(_COLUMNS, start=1):
        if key in ("year", "month_name"):
            continue
        cell = ws.cell(row=r, column=i, value=_cell_value(totals, key))
        cell.border = _TOTAL_BORDER
        cell.fill = _TOTAL_FILL
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal="right")
        if key in ("extra_cogs", "cogs"):
            cell.number_format = _NUM_FMT

    for i, (_title, _key, width) in enumerate(_COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A4"
    if r > 4:
        ws.auto_filter.ref = f"A3:{get_column_letter(ncols)}{r - 1}"

    stream = BytesIO()
    wb.save(stream)
    return stream.getvalue()


def _cell_value(row, key):
    v = row.get(key)
    if key in ("extra_cogs", "cogs", "share"):
        return float(v or 0)
    return v
