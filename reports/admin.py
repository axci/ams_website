import re

from django import forms
from django.contrib import admin, messages
from django.db.models import Count, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from .cashflow_report import (
    build_cashflow_documents_xlsx,
    build_cashflow_odds_xlsx,
    build_rows,
)
from .profit_report import (
    GROUP_BY,
    GROUP_BY_ORDER,
    build_profit_rows,
    build_profit_xlsx,
    filter_options,
    normalize_group_by,
    summary_years,
)
from .profit_report import parse_date as parse_report_date
from .product_ledger import build_product_ledger_xlsx, resolve_codes
from .inventory_report import build_inventory_rows, build_inventory_xlsx
from .inventory_report import filter_options as inventory_filter_options
from .inventory_report import summary_years as inventory_summary_years
from .addexpense_cogs_report import build_rows as build_addexpense_cogs_rows
from .addexpense_cogs_report import build_xlsx as build_addexpense_cogs_xlsx
from .addexpense_cogs_report import summary_years as addexpense_cogs_years
from .ozon_report import (
    build_ozon_xlsx,
    compute_report as compute_ozon_report,
    parse_bundle_workbook,
    parse_ozon_ad_workbook,
    parse_ozon_workbook,
    store_ad_spend,
    store_bundles,
    store_report as store_ozon_report,
)
from .ozon_report import build_rows as build_ozon_rows
from .models import (
    AddExpense,
    AddExpenseLine,
    AvgProfitEntry,
    AvgProfitProductYear,
    CashflowArticleMapping,
    CashflowDocument,
    CommissionReport,
    CommissionReportLine,
    ExtraCostInCogs,
    InventoryMovement,
    Kitting,
    KittingLine,
    OpeningBalance,
    OpeningBalanceLine,
    OzonAccrual,
    OzonAdSpend,
    OzonBundle,
    OzonReport,
    OzonSaleProfit,
    ProfitEntry,
    Receipt,
    ReceiptCorrection,
    ReceiptCorrectionLine,
    ReceiptLine,
    Sale,
    SaleLine,
    SalesCorrection,
    SalesCorrectionLine,
    StockAdjustment,
    StockAdjustmentLine,
    Transfer,
    TransferLine,
)

# «Поступление» — money in; everything else counts as money out.
INCOME_PREFIX = "Поступ"

_MONTHS_RU = ["", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль",
              "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]


def _totals(qs):
    """Поступление / Расход / Сальдо (+ count) for a queryset."""
    income = qs.filter(direction__istartswith=INCOME_PREFIX).aggregate(s=Sum("amount"))["s"] or 0
    outflow = qs.exclude(direction__istartswith=INCOME_PREFIX).aggregate(s=Sum("amount"))["s"] or 0
    return {"income": income, "outflow": outflow, "net": income - outflow, "count": qs.count()}


@admin.register(CashflowDocument)
class CashflowDocumentAdmin(admin.ModelAdmin):
    """1С cash-flow mirror. The changelist is the quick report (date drill-down,
    filters, totals); «Сформировать отчёт» opens the ОДДС. All fields are editable;
    «Заметка» survives a sync, the 1С fields are refreshed from 1С on the next sync."""

    change_list_template = "admin/reports/cashflowdocument/change_list.html"
    date_hierarchy = "date"
    list_display = (
        "date", "number", "direction", "source", "amount",
        "organization", "counterparty", "article", "manual",
    )
    list_filter = ("manual", "direction", "source", "organization", "article", "date")
    search_fields = ("number", "counterparty", "organization", "article",
                     "comment", "purpose", "note")
    ordering = ("-date", "-number")

    def get_readonly_fields(self, request, obj=None):
        # «synced_at» is always auto-managed; «manual» is shown read-only on an
        # existing document (it is set automatically, never edited by hand).
        return ("synced_at", "manual") if obj is not None else ("synced_at",)

    # The sync owns the 1С rows (full refresh). Documents may be added by hand;
    # such rows are flagged manual=True so the sync keeps them, and only those
    # hand-added rows may be deleted here — synced rows stay protected.
    def has_add_permission(self, request):
        return True

    def has_delete_permission(self, request, obj=None):
        return bool(obj is not None and obj.manual)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.manual = True  # mark hand-added docs so the sync won't wipe them
        super().save_model(request, obj, form, change)

    def get_urls(self):
        custom = [
            path(
                "report/",
                self.admin_site.admin_view(self.report_view),
                name="reports_cashflow_report",
            ),
        ]
        return custom + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        try:
            qs = response.context_data["cl"].queryset
        except (AttributeError, KeyError):
            return response  # e.g. a redirect from an invalid filter
        response.context_data["cashflow_totals"] = _totals(qs)
        return response

    def report_view(self, request):
        """ОДДС — cash-flow statement for a chosen Месяц + Год, on-screen or .xlsx."""
        today = timezone.localdate()
        try:
            month = int(request.GET.get("month") or today.month)
            year = int(request.GET.get("year") or today.year)
        except (TypeError, ValueError):
            month, year = today.month, today.year
        month = min(max(month, 1), 12)
        thousands = request.GET.get("units") == "thousands"

        fmt = request.GET.get("format")
        if fmt in ("xlsx", "docs"):
            if fmt == "docs":
                data = build_cashflow_documents_xlsx(month, year)
                fname = f"cashflow_documents_{year}-{month:02d}.xlsx"
            else:
                data = build_cashflow_odds_xlsx(month, year, thousands=thousands)
                fname = f"cashflow_{year}-{month:02d}{'_thousands' if thousands else ''}.xlsx"
            response = HttpResponse(
                data,
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
            response["Content-Disposition"] = f'attachment; filename="{fname}"'
            return response

        context = {
            **self.admin_site.each_context(request),
            "title": "Отчёт о движении денежных средств",
            "opts": self.model._meta,
            "month": month,
            "year": year,
            "thousands": thousands,
            "months": list(enumerate(_MONTHS_RU[1:], start=1)),
            "years": list(range(today.year, today.year - 8, -1)),
        }
        context["rows"], context["diag"] = build_rows(month, year, thousands=thousands)
        return render(request, "admin/reports/cashflowdocument/report.html", context)


@admin.register(CashflowArticleMapping)
class CashflowArticleMappingAdmin(admin.ModelAdmin):
    list_display = ("article", "report_line", "exclude")
    list_editable = ("report_line", "exclude")
    search_fields = ("article", "report_line")
    ordering = ("article",)


class ReceiptLineInline(admin.TabularInline):
    model = ReceiptLine
    extra = 0
    can_delete = False
    fields = ("is_expense", "code", "product", "quantity", "price", "line_sum")
    readonly_fields = fields
    ordering = ("is_expense", "id")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Receipt)
class ReceiptAdmin(admin.ModelAdmin):
    """Goods receipts synced from 1С — the cost side of the profit report.
    Read-only: the `sync_receipts` command owns the rows (full refresh)."""

    date_hierarchy = "date"
    list_display = ("date", "number", "operation_type", "organization",
                    "counterparty", "warehouse", "amount", "lines_count")
    list_filter = ("operation_type", "organization", "warehouse", "date")
    search_fields = ("number", "counterparty", "organization", "warehouse", "lines__code")
    ordering = ("-date", "-number")
    inlines = [ReceiptLineInline]
    readonly_fields = ("number", "date", "operation_type", "organization",
                       "counterparty", "warehouse", "amount", "synced_at")

    def get_queryset(self, request):
        # distinct=True: the lines__code search joins `lines`, which would
        # otherwise multiply this count.
        return super().get_queryset(request).annotate(_lines=Count("lines", distinct=True))

    @admin.display(description="строк", ordering="_lines")
    def lines_count(self, obj):
        return obj._lines

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class AddExpenseLineInline(admin.TabularInline):
    model = AddExpenseLine
    extra = 0
    can_delete = False
    fields = ("is_expense", "receipt_doc", "receipt_number", "receipt_date",
              "code", "product", "quantity", "line_sum")
    readonly_fields = fields
    ordering = ("is_expense", "id")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(AddExpense)
class AddExpenseAdmin(admin.ModelAdmin):
    """«Дополнительные расходы» synced from 1С — freight/landed costs booked
    against receipts (the other cost input of the profit report). Read-only:
    the `sync_addexpenses` command owns the rows (full refresh)."""

    date_hierarchy = "date"
    list_display = ("date", "number", "counterparty", "organization",
                    "amount", "lines_count")
    list_filter = ("organization", "counterparty", "date")
    search_fields = ("number", "counterparty", "organization",
                     "lines__receipt_doc", "lines__receipt_number", "lines__code")
    ordering = ("-date", "-number")
    inlines = [AddExpenseLineInline]
    readonly_fields = ("number", "date", "organization", "counterparty",
                       "amount", "synced_at")

    def get_queryset(self, request):
        # distinct=True: the receipt_doc search joins `lines`, which would
        # otherwise multiply this count.
        return super().get_queryset(request).annotate(_lines=Count("lines", distinct=True))

    @admin.display(description="строк", ordering="_lines")
    def lines_count(self, obj):
        return obj._lines

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class StockAdjustmentLineInline(admin.TabularInline):
    model = StockAdjustmentLine
    extra = 0
    can_delete = False
    fields = ("code", "product", "quantity", "price", "line_sum")
    readonly_fields = fields
    ordering = ("id",)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(StockAdjustment)
class StockAdjustmentAdmin(admin.ModelAdmin):
    """Inventory-count adjustments synced from 1С — «Оприходование» (in) and
    «Списание» (out). Read-only: the `sync_stock` command owns the rows."""

    date_hierarchy = "date"
    list_display = ("date", "number", "direction", "warehouse", "organization",
                    "amount", "lines_count", "short_comment")
    list_filter = ("direction", "warehouse", "organization", "date")
    search_fields = ("number", "comment", "lines__code", "lines__product")
    ordering = ("-date", "-number")
    inlines = [StockAdjustmentLineInline]
    readonly_fields = ("direction", "number", "date", "comment",
                       "organization", "warehouse", "amount", "synced_at")

    def get_queryset(self, request):
        # distinct=True: the lines__code / lines__product search joins `lines`.
        return super().get_queryset(request).annotate(_lines=Count("lines", distinct=True))

    @admin.display(description="строк", ordering="_lines")
    def lines_count(self, obj):
        return obj._lines

    @admin.display(description="комментарий")
    def short_comment(self, obj):
        c = obj.comment or ""
        return (c[:60] + "…") if len(c) > 60 else c

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class TransferLineInline(admin.TabularInline):
    model = TransferLine
    extra = 0
    can_delete = False
    fields = ("code", "product", "quantity")
    readonly_fields = fields
    ordering = ("id",)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Transfer)
class TransferAdmin(admin.ModelAdmin):
    """Warehouse movements synced from 1С — «Перемещение» and «Списание на
    расходы». Read-only: the `sync_transfer` command owns the rows."""

    date_hierarchy = "date"
    list_display = ("date", "number", "operation_type", "warehouse_from",
                    "warehouse_to", "lines_count", "short_comment")
    list_filter = ("operation_type", "warehouse_from", "warehouse_to", "organization", "date")
    search_fields = ("number", "comment", "lines__code", "lines__product")
    ordering = ("-date", "-number")
    inlines = [TransferLineInline]
    readonly_fields = ("operation_type", "number", "date", "comment",
                       "organization", "warehouse_from", "warehouse_to", "synced_at")

    def get_queryset(self, request):
        # distinct=True: the lines__code / lines__product search joins `lines`.
        return super().get_queryset(request).annotate(_lines=Count("lines", distinct=True))

    @admin.display(description="строк", ordering="_lines")
    def lines_count(self, obj):
        return obj._lines

    @admin.display(description="комментарий")
    def short_comment(self, obj):
        c = obj.comment or ""
        return (c[:60] + "…") if len(c) > 60 else c

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class KittingLineInline(admin.TabularInline):
    model = KittingLine
    extra = 0
    can_delete = False
    fields = ("code", "product", "quantity", "warehouse")
    readonly_fields = fields
    ordering = ("id",)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Kitting)
class KittingAdmin(admin.ModelAdmin):
    """Stock-kitting «Комплектация запасов» synced from 1С — «Сборка» (assembly) and
    «Разборка» (disassembly). Read-only: the `sync_kitting` command owns the rows. The
    kit (result) product is on the document; the inline lists the components."""

    date_hierarchy = "date"
    list_display = ("date", "number", "operation_type", "kit_code", "kit_product",
                    "kit_quantity", "lines_count", "warehouse")
    list_filter = ("operation_type", "warehouse", "organization", "date")
    search_fields = ("number", "kit_code", "kit_product", "comment",
                     "lines__code", "lines__product")
    ordering = ("-date", "-number")
    inlines = [KittingLineInline]
    readonly_fields = ("operation_type", "number", "date", "comment", "organization",
                       "warehouse", "kit_code", "kit_product", "kit_quantity", "synced_at")

    def get_queryset(self, request):
        # distinct=True: the lines__code / lines__product search joins `lines`.
        return super().get_queryset(request).annotate(_lines=Count("lines", distinct=True))

    @admin.display(description="компонентов", ordering="_lines")
    def lines_count(self, obj):
        return obj._lines

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ReceiptCorrectionLineInline(admin.TabularInline):
    model = ReceiptCorrectionLine
    extra = 0
    can_delete = False
    fields = ("is_expense", "code", "product", "warehouse",
              "quantity_before", "quantity", "sum_before", "line_sum")
    readonly_fields = fields
    ordering = ("is_expense", "id")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(ReceiptCorrection)
class ReceiptCorrectionAdmin(admin.ModelAdmin):
    """«Корректировка поступления» synced from 1С. Read-only: the
    `sync_receiptcorr` command owns the rows."""

    date_hierarchy = "date"
    list_display = ("date", "number", "operation_type", "counterparty",
                    "corrected_type", "corrected_number", "amount_delta",
                    "lines_count", "short_comment")
    list_filter = ("corrected_type", "operation_type", "organization", "date")
    search_fields = ("number", "counterparty", "comment", "corrected_doc",
                     "corrected_number", "lines__code", "lines__product")
    ordering = ("-date", "-number")
    inlines = [ReceiptCorrectionLineInline]
    readonly_fields = ("operation_type", "number", "date", "counterparty", "comment",
                       "organization", "warehouse", "corrected_doc", "corrected_type",
                       "corrected_number", "corrected_date", "amount", "amount_delta",
                       "synced_at")

    def get_queryset(self, request):
        # distinct=True: the lines__* search joins `lines`.
        return super().get_queryset(request).annotate(_lines=Count("lines", distinct=True))

    @admin.display(description="строк", ordering="_lines")
    def lines_count(self, obj):
        return obj._lines

    @admin.display(description="комментарий")
    def short_comment(self, obj):
        c = obj.comment or ""
        return (c[:60] + "…") if len(c) > 60 else c

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class SaleLineInline(admin.TabularInline):
    model = SaleLine
    extra = 0
    can_delete = False
    fields = ("code", "product", "warehouse", "quantity", "line_sum")
    readonly_fields = fields
    ordering = ("id",)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Sale)
class SaleAdmin(admin.ModelAdmin):
    """Sales synced from 1С — the revenue side of the profit report. Read-only:
    the `sync_sales` command owns the rows. Large table, so the exact total count
    on the changelist is skipped."""

    date_hierarchy = "date"
    list_display = ("date", "number", "operation_type", "price_type",
                    "counterparty", "amount", "lines_count")
    list_filter = ("operation_type", "price_type", "organization", "warehouse")
    search_fields = ("number", "counterparty", "consignee", "comment",
                     "lines__code", "lines__product")
    ordering = ("-date", "-number")
    inlines = [SaleLineInline]
    readonly_fields = ("number", "date", "operation_type", "price_type", "counterparty",
                       "consignee", "comment", "organization", "warehouse", "amount", "synced_at")
    show_full_result_count = False

    def get_queryset(self, request):
        # distinct=True: the lines__code / lines__product search joins `lines`.
        return super().get_queryset(request).annotate(_lines=Count("lines", distinct=True))

    @admin.display(description="строк", ordering="_lines")
    def lines_count(self, obj):
        return obj._lines

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class SalesCorrectionLineInline(admin.TabularInline):
    model = SalesCorrectionLine
    extra = 0
    can_delete = False
    fields = ("code", "product", "warehouse",
              "quantity_before", "quantity", "sum_before", "line_sum")
    readonly_fields = fields
    ordering = ("id",)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(SalesCorrection)
class SalesCorrectionAdmin(admin.ModelAdmin):
    """«Корректировка реализации» synced from 1С. Read-only: the
    `sync_salescorr` command owns the rows."""

    date_hierarchy = "date"
    list_display = ("date", "number", "operation_type", "counterparty",
                    "corrected_type", "corrected_number", "amount_delta",
                    "lines_count", "short_comment")
    list_filter = ("corrected_type", "operation_type", "organization", "date")
    search_fields = ("number", "counterparty", "comment", "corrected_doc",
                     "corrected_number", "lines__code", "lines__product")
    ordering = ("-date", "-number")
    inlines = [SalesCorrectionLineInline]
    readonly_fields = ("operation_type", "number", "date", "counterparty", "comment",
                       "organization", "warehouse", "corrected_doc", "corrected_type",
                       "corrected_number", "corrected_date", "amount", "amount_delta",
                       "synced_at")

    def get_queryset(self, request):
        # distinct=True: the lines__* search joins `lines`.
        return super().get_queryset(request).annotate(_lines=Count("lines", distinct=True))

    @admin.display(description="строк", ordering="_lines")
    def lines_count(self, obj):
        return obj._lines

    @admin.display(description="комментарий")
    def short_comment(self, obj):
        c = obj.comment or ""
        return (c[:60] + "…") if len(c) > 60 else c

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class CommissionReportLineInline(admin.TabularInline):
    model = CommissionReportLine
    extra = 0
    can_delete = False
    fields = ("code", "product", "quantity", "line_sum")
    readonly_fields = fields
    ordering = ("id",)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(CommissionReport)
class CommissionReportAdmin(admin.ModelAdmin):
    """«Отчёт комиссионера» synced from 1С — the agent's actual sales of consigned
    goods, the revenue side of the profit report for commission. Read-only: the
    `sync_commissionreport` command owns the rows."""

    date_hierarchy = "date"
    list_display = ("date", "number", "operation_type", "counterparty",
                    "amount", "lines_count", "short_comment")
    list_filter = ("operation_type", "organization", "date")
    search_fields = ("number", "counterparty", "comment", "lines__code", "lines__product")
    ordering = ("-date", "-number")
    inlines = [CommissionReportLineInline]
    readonly_fields = ("number", "date", "operation_type", "counterparty", "comment",
                       "organization", "amount", "synced_at")

    def get_queryset(self, request):
        # distinct=True: the lines__* search joins `lines`.
        return super().get_queryset(request).annotate(_lines=Count("lines", distinct=True))

    @admin.display(description="строк", ordering="_lines")
    def lines_count(self, obj):
        return obj._lines

    @admin.display(description="комментарий")
    def short_comment(self, obj):
        c = obj.comment or ""
        return (c[:60] + "…") if len(c) > 60 else c

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class OpeningBalanceLineInline(admin.TabularInline):
    model = OpeningBalanceLine
    extra = 0
    can_delete = False
    fields = ("code", "product", "warehouse", "quantity", "line_sum")
    readonly_fields = fields
    ordering = ("id",)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(OpeningBalance)
class OpeningBalanceAdmin(admin.ModelAdmin):
    """Opening balances «Ввод начальных остатков» synced from 1С — the initial
    stock that seeds the FIFO opening lots of the profit report. Read-only: the
    `sync_openingbalance` command owns the rows (full refresh)."""

    date_hierarchy = "date"
    list_display = ("date", "number", "organization", "business_operation",
                    "amount", "lines_count")
    list_filter = ("organization", "date")
    search_fields = ("number", "organization", "lines__code", "lines__product")
    ordering = ("-date", "-number")
    inlines = [OpeningBalanceLineInline]
    readonly_fields = ("number", "date", "business_operation", "organization",
                       "amount", "synced_at")

    def get_queryset(self, request):
        # distinct=True: the lines__code / lines__product search joins `lines`.
        return super().get_queryset(request).annotate(_lines=Count("lines", distinct=True))

    @admin.display(description="строк", ordering="_lines")
    def lines_count(self, obj):
        return obj._lines

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


def _profit_totals(qs):
    """Выручка / Себестоимость / Прибыль (+ строки, shortfall) for a queryset."""
    agg = qs.aggregate(
        revenue=Sum("revenue"), cogs=Sum("cogs"), profit=Sum("profit"),
        shortfall=Sum("shortfall_qty"),
    )
    return {
        "revenue": agg["revenue"] or 0,
        "cogs": agg["cogs"] or 0,
        "profit": agg["profit"] or 0,
        "shortfall": agg["shortfall"] or 0,
        "count": qs.count(),
    }


@admin.register(ProfitEntry)
class ProfitEntryAdmin(admin.ModelAdmin):
    """Materialized FIFO profit report (one costed sale line per row), rebuilt by
    the `compute_cogs` command. Read-only — nothing here is hand-editable. The
    changelist is the quick report: filter / drill down by date, product, customer,
    organization or warehouse and read the Выручка / Себестоимость / Прибыль totals
    at the top. Rows with «без себест.» > 0 lack FIFO cost for part of the line
    (stock predating the opening balance), so their profit is overstated until the
    initial-stock feed is loaded.
    """

    change_list_template = "admin/reports/profitentry/change_list.html"
    date_hierarchy = "sale_date"
    list_display = ("sale_date", "sale_number", "code", "product", "counterparty",
                    "organization", "warehouse", "quantity", "revenue", "cogs",
                    "profit", "shortfall_qty")
    list_filter = ("organization", "warehouse", "price_type", "sale_date")
    search_fields = ("sale_number", "code", "product", "counterparty")
    ordering = ("-sale_date", "sale_number")
    readonly_fields = ("sale_number", "sale_date", "code", "product", "counterparty",
                       "organization", "warehouse", "price_type", "quantity", "revenue",
                       "cogs", "costed_qty", "shortfall_qty", "profit", "computed_at")
    show_full_result_count = False

    def get_urls(self):
        custom = [
            path(
                "report/",
                self.admin_site.admin_view(self.report_view),
                name="reports_profit_report",
            ),
        ]
        return custom + super().get_urls()

    def report_view(self, request):
        """Grouped profit report (revenue / COGS / profit), on-screen or .xlsx.
        Group by product·code / customer / month / organization / warehouse, with
        optional date-range / organization / warehouse / price-type / product
        filters. ``?format=product_xlsx&code=…`` instead streams the detailed
        cost-audit workbook for one product (all its documents, FIFO breakdown)."""
        xlsx_ct = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        # Per-product cost-audit download — one product, every document behind its COGS.
        if request.GET.get("format") == "product_xlsx":
            code = (request.GET.get("code") or "").strip()
            if not code:
                return redirect("admin:reports_profit_report")
            data = build_product_ledger_xlsx(code)
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", code).strip("_") or "product"
            response = HttpResponse(data, content_type=xlsx_ct)
            response["Content-Disposition"] = f'attachment; filename="cost_{safe}.xlsx"'
            return response

        group_by = normalize_group_by(request.GET.get("group_by") or "code")
        product = (request.GET.get("product") or "").strip()
        all_products = bool(request.GET.get("all_products"))
        year_raw = (request.GET.get("year") or "").strip()
        filters = {
            "date_from": parse_report_date(request.GET.get("date_from")),
            "date_to": parse_report_date(request.GET.get("date_to")),
            "year": int(year_raw) if year_raw.isdigit() else "",
            "organization": (request.GET.get("organization") or "").strip(),
            "warehouse": (request.GET.get("warehouse") or "").strip(),
            "price_type": (request.GET.get("price_type") or "").strip(),
            "product": product,
        }

        # The grouped report runs once the user gives any criterion: a product (fast —
        # indexed code), the by-year view (served from the pre-aggregated summary), «по
        # всем товарам», or any narrowing filter — a period / organization / warehouse /
        # price type (a date range is bounded by the indexed sale_date, and is never
        # heavier than the «по всем товарам» scan it already allows). Only a completely
        # empty form shows just the form + a hint, so the bare page no longer runs the
        # whole-table aggregation that used to make the admin hang.
        has_filter = any((
            filters["date_from"], filters["date_to"], filters["year"],
            filters["organization"], filters["warehouse"], filters["price_type"],
        ))
        should_run = bool(product) or all_products or group_by == "year" or has_filter

        if request.GET.get("format") == "xlsx":
            if not should_run:
                return redirect("admin:reports_profit_report")
            data = build_profit_xlsx(group_by, filters)
            parts = [group_by]
            if product:
                parts.append("product")
            if filters["date_from"]:
                parts.append(f"from-{filters['date_from']}")
            if filters["date_to"]:
                parts.append(f"to-{filters['date_to']}")
            fname = "profit_" + "_".join(parts) + ".xlsx"
            response = HttpResponse(data, content_type=xlsx_ct)
            response["Content-Disposition"] = f'attachment; filename="{fname}"'
            return response

        rows, totals, meta, detail_codes = [], None, None, []
        if should_run:
            rows, totals, meta = build_profit_rows(group_by, filters)
            # When a product is specified, offer the detailed cost-audit download; a
            # name may resolve to several codes (shown so the user can pick one).
            detail_codes = resolve_codes(product) if product else []

        context = {
            **self.admin_site.each_context(request),
            "title": "Отчёт прибыли (FIFO)",
            "opts": self.model._meta,
            "ran": should_run,
            "all_products": all_products,
            "group_by": group_by,
            "group_by_options": [(key, GROUP_BY[key]["label"]) for key in GROUP_BY_ORDER],
            "filter_options": filter_options(),
            "years": summary_years(),
            "filters": {
                "date_from": request.GET.get("date_from") or "",
                "date_to": request.GET.get("date_to") or "",
                "year": filters["year"],
                "organization": filters["organization"],
                "warehouse": filters["warehouse"],
                "price_type": filters["price_type"],
                "product": product,
            },
            "detail_codes": detail_codes,
            "detail_single": detail_codes[0][0] if len(detail_codes) == 1 else "",
            "rows": rows,
            "totals": totals,
            "meta": meta,
        }
        return render(request, "admin/reports/profitentry/report.html", context)

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        try:
            qs = response.context_data["cl"].queryset
        except (AttributeError, KeyError):
            return response  # e.g. a redirect from an invalid filter
        response.context_data["profit_totals"] = _profit_totals(qs)
        return response

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AvgProfitEntry)
class AvgProfitEntryAdmin(admin.ModelAdmin):
    """Materialized **average-cost** profit report (one costed sale line per row), rebuilt
    by the `compute_avg_cogs` command. Identical to the FIFO report (:class:`ProfitEntry`)
    but ``cogs`` is the moving (perpetual) weighted-average cost of the sold units. Same
    grouped report view and filters; no per-product cost-audit (that is FIFO-specific).
    Read-only.
    """

    change_list_template = "admin/reports/avgprofitentry/change_list.html"
    date_hierarchy = "sale_date"
    list_display = ("sale_date", "sale_number", "code", "product", "counterparty",
                    "organization", "warehouse", "quantity", "revenue", "cogs",
                    "profit", "shortfall_qty")
    list_filter = ("organization", "warehouse", "price_type", "sale_date")
    search_fields = ("sale_number", "code", "product", "counterparty")
    ordering = ("-sale_date", "sale_number")
    readonly_fields = ("sale_number", "sale_date", "code", "product", "counterparty",
                       "organization", "warehouse", "price_type", "quantity", "revenue",
                       "cogs", "costed_qty", "shortfall_qty", "profit", "computed_at")
    show_full_result_count = False

    TITLE = "Отчёт прибыли (средняя себестоимость)"

    def get_urls(self):
        custom = [
            path(
                "report/",
                self.admin_site.admin_view(self.report_view),
                name="reports_avgprofit_report",
            ),
        ]
        return custom + super().get_urls()

    def report_view(self, request):
        """Grouped average-cost profit report (revenue / COGS / profit), on-screen or
        .xlsx. Same grouping and filters as the FIFO report, reading the average-cost
        models."""
        xlsx_ct = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        group_by = normalize_group_by(request.GET.get("group_by") or "code")
        product = (request.GET.get("product") or "").strip()
        all_products = bool(request.GET.get("all_products"))
        year_raw = (request.GET.get("year") or "").strip()
        filters = {
            "date_from": parse_report_date(request.GET.get("date_from")),
            "date_to": parse_report_date(request.GET.get("date_to")),
            "year": int(year_raw) if year_raw.isdigit() else "",
            "organization": (request.GET.get("organization") or "").strip(),
            "warehouse": (request.GET.get("warehouse") or "").strip(),
            "price_type": (request.GET.get("price_type") or "").strip(),
            "product": product,
        }
        has_filter = any((
            filters["date_from"], filters["date_to"], filters["year"],
            filters["organization"], filters["warehouse"], filters["price_type"],
        ))
        should_run = bool(product) or all_products or group_by == "year" or has_filter

        if request.GET.get("format") == "xlsx":
            if not should_run:
                return redirect("admin:reports_avgprofit_report")
            data = build_profit_xlsx(
                group_by, filters, entry_model=AvgProfitEntry,
                summary_model=AvgProfitProductYear, title=self.TITLE,
            )
            parts = [group_by]
            if product:
                parts.append("product")
            if filters["date_from"]:
                parts.append(f"from-{filters['date_from']}")
            if filters["date_to"]:
                parts.append(f"to-{filters['date_to']}")
            fname = "profit_avg_" + "_".join(parts) + ".xlsx"
            response = HttpResponse(data, content_type=xlsx_ct)
            response["Content-Disposition"] = f'attachment; filename="{fname}"'
            return response

        rows, totals, meta = [], None, None
        if should_run:
            rows, totals, meta = build_profit_rows(
                group_by, filters, entry_model=AvgProfitEntry,
                summary_model=AvgProfitProductYear,
            )

        context = {
            **self.admin_site.each_context(request),
            "title": self.TITLE,
            "opts": self.model._meta,
            "ran": should_run,
            "all_products": all_products,
            "group_by": group_by,
            "group_by_options": [(key, GROUP_BY[key]["label"]) for key in GROUP_BY_ORDER],
            "filter_options": filter_options(AvgProfitEntry),
            "years": summary_years(AvgProfitProductYear),
            "filters": {
                "date_from": request.GET.get("date_from") or "",
                "date_to": request.GET.get("date_to") or "",
                "year": filters["year"],
                "organization": filters["organization"],
                "warehouse": filters["warehouse"],
                "price_type": filters["price_type"],
                "product": product,
            },
            "rows": rows,
            "totals": totals,
            "meta": meta,
        }
        return render(request, "admin/reports/avgprofitentry/report.html", context)

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        try:
            qs = response.context_data["cl"].queryset
        except (AttributeError, KeyError):
            return response
        response.context_data["profit_totals"] = _profit_totals(qs)
        return response

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


def _inventory_totals(qs):
    """Оприходование / списания / убытки прошлых лет totals (qty + value). Prior-year
    losses are pulled out of the ordinary write-off figures (across both kinds)."""
    def _agg(sub):
        a = sub.aggregate(qty=Sum("quantity"), val=Sum("value"))
        return a["qty"] or 0, a["val"] or 0
    pq, pv = _agg(qs.filter(movement_type=InventoryMovement.POSTING))
    sq, sv = _agg(qs.filter(movement_type=InventoryMovement.WRITEOFF_STOCK, prior_year_loss=False))
    eq, ev = _agg(qs.filter(movement_type=InventoryMovement.WRITEOFF_EXPENSE, prior_year_loss=False))
    lq, lv = _agg(qs.filter(prior_year_loss=True))
    return {
        "count": qs.count(),
        "post_qty": pq, "post_val": pv,
        "wos_qty": sq, "wos_val": sv,
        "woe_qty": eq, "woe_val": ev,
        "ply_qty": lq, "ply_val": lv,
        "shortfall": qs.aggregate(s=Sum("shortfall_qty"))["s"] or 0,
    }


@admin.register(InventoryMovement)
class InventoryMovementAdmin(admin.ModelAdmin):
    """Materialized inventory movement report (one costed movement per row), rebuilt
    by the `compute_cogs` command alongside the profit report. Read-only. Covers
    «Оприходование» (valued by the 1С feed) and the write-offs «Списание» / «Списание
    на расходы» (valued at FIFO cost). The changelist is the quick drill-down; «Сформировать
    отчёт» opens the per-product summary with an Excel export (summary + per-document).
    Rows with «без себест.» > 0 are write-offs that ran out of FIFO lots (stock predating
    the opening balance)."""

    change_list_template = "admin/reports/inventorymovement/change_list.html"
    date_hierarchy = "date"
    list_display = ("date", "movement_type", "prior_year_loss", "number", "code", "product",
                    "warehouse", "organization", "quantity", "value", "shortfall_qty")
    list_filter = ("movement_type", "prior_year_loss", "organization", "warehouse", "date")
    search_fields = ("number", "code", "product", "comment")
    ordering = ("-date", "number")
    readonly_fields = ("movement_type", "number", "date", "code", "product", "warehouse",
                       "organization", "quantity", "value", "shortfall_qty", "comment",
                       "prior_year_loss", "computed_at")
    show_full_result_count = False

    def get_urls(self):
        custom = [
            path(
                "report/",
                self.admin_site.admin_view(self.report_view),
                name="reports_inventory_report",
            ),
        ]
        return custom + super().get_urls()

    def report_view(self, request):
        """Inventory movement report per product (code), on-screen or .xlsx. Optional
        date-range / year / organization / warehouse / product filters; the .xlsx adds a
        per-document drill-down sheet."""
        xlsx_ct = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        product = (request.GET.get("product") or "").strip()
        all_products = bool(request.GET.get("all_products"))
        year_raw = (request.GET.get("year") or "").strip()
        filters = {
            "date_from": parse_report_date(request.GET.get("date_from")),
            "date_to": parse_report_date(request.GET.get("date_to")),
            "year": int(year_raw) if year_raw.isdigit() else "",
            "organization": (request.GET.get("organization") or "").strip(),
            "warehouse": (request.GET.get("warehouse") or "").strip(),
            "product": product,
        }
        # Run once the user gives any criterion (a product, year, period, organization,
        # warehouse) or asks for all products; a bare page shows only the form.
        has_filter = any((
            filters["date_from"], filters["date_to"], filters["year"],
            filters["organization"], filters["warehouse"], product,
        ))
        should_run = all_products or has_filter

        if request.GET.get("format") == "xlsx":
            if not should_run:
                return redirect("admin:reports_inventory_report")
            data = build_inventory_xlsx(filters)
            parts = []
            if product:
                parts.append("product")
            if filters["date_from"]:
                parts.append(f"from-{filters['date_from']}")
            if filters["date_to"]:
                parts.append(f"to-{filters['date_to']}")
            fname = "inventory_" + ("_".join(parts) or "all") + ".xlsx"
            response = HttpResponse(data, content_type=xlsx_ct)
            response["Content-Disposition"] = f'attachment; filename="{fname}"'
            return response

        rows, totals, meta = [], None, None
        if should_run:
            rows, totals, meta = build_inventory_rows(filters)

        context = {
            **self.admin_site.each_context(request),
            "title": "Отчёт по движению запасов (FIFO)",
            "opts": self.model._meta,
            "ran": should_run,
            "all_products": all_products,
            "filter_options": inventory_filter_options(),
            "years": inventory_summary_years(),
            "filters": {
                "date_from": request.GET.get("date_from") or "",
                "date_to": request.GET.get("date_to") or "",
                "year": filters["year"],
                "organization": filters["organization"],
                "warehouse": filters["warehouse"],
                "product": product,
            },
            "rows": rows,
            "totals": totals,
            "meta": meta,
        }
        return render(request, "admin/reports/inventorymovement/report.html", context)

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        try:
            qs = response.context_data["cl"].queryset
        except (AttributeError, KeyError):
            return response  # e.g. a redirect from an invalid filter
        response.context_data["inventory_totals"] = _inventory_totals(qs)
        return response

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


def _extracost_totals(qs):
    """Grand total of the add-on cost in COGS and the whole COGS over the changelist
    queryset, with the add-on share (%)."""
    a = qs.aggregate(extra=Sum("extra_cogs"), cogs=Sum("cogs"))
    extra = a["extra"] or 0
    cogs = a["cogs"] or 0
    share = round(float(extra) / float(cogs) * 100, 1) if cogs else 0
    return {"months": qs.count(), "extra_cogs": extra, "cogs": cogs, "share": share}


@admin.register(ExtraCostInCogs)
class ExtraCostInCogsAdmin(admin.ModelAdmin):
    """«Дополнительные расходы» embedded in the cost of goods sold, per month —
    a standalone materialized report rebuilt by `compute_cogs` alongside the profit
    report (it does not change any other report). Read-only. The changelist lists the
    months; «Сформировать отчёт» opens the report with a year/period filter and an
    Excel export. ``extra_cogs`` combines the receipts' own expense lines and
    «Дополнительные расходы» documents, recognized in the month each item is sold."""

    change_list_template = "admin/reports/extracostincogs/change_list.html"
    list_display = ("year", "month", "extra_cogs", "cogs", "computed_at")
    list_filter = ("year",)
    ordering = ("-year", "-month")
    readonly_fields = ("year", "month", "extra_cogs", "cogs", "computed_at")
    show_full_result_count = False

    def get_urls(self):
        custom = [
            path(
                "report/",
                self.admin_site.admin_view(self.report_view),
                name="reports_addexpense_cogs_report",
            ),
        ]
        return custom + super().get_urls()

    def report_view(self, request):
        """Monthly add-on-in-COGS report, on-screen or .xlsx. Optional year / date-range
        filter; with none it shows every month."""
        xlsx_ct = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        year_raw = (request.GET.get("year") or "").strip()
        filters = {
            "date_from": parse_report_date(request.GET.get("date_from")),
            "date_to": parse_report_date(request.GET.get("date_to")),
            "year": int(year_raw) if year_raw.isdigit() else "",
        }

        if request.GET.get("format") == "xlsx":
            data = build_addexpense_cogs_xlsx(filters)
            parts = []
            if filters["year"]:
                parts.append(f"{filters['year']}")
            if filters["date_from"]:
                parts.append(f"from-{filters['date_from']}")
            if filters["date_to"]:
                parts.append(f"to-{filters['date_to']}")
            fname = "add_expenses_in_cogs_" + ("_".join(parts) or "all") + ".xlsx"
            response = HttpResponse(data, content_type=xlsx_ct)
            response["Content-Disposition"] = f'attachment; filename="{fname}"'
            return response

        rows, totals = build_addexpense_cogs_rows(filters)
        context = {
            **self.admin_site.each_context(request),
            "title": "Доп. расходы в себестоимости продаж (по месяцам)",
            "opts": self.model._meta,
            "years": addexpense_cogs_years(),
            "filters": {
                "date_from": request.GET.get("date_from") or "",
                "date_to": request.GET.get("date_to") or "",
                "year": filters["year"],
            },
            "rows": rows,
            "totals": totals,
        }
        return render(request, "admin/reports/extracostincogs/report.html", context)

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        try:
            qs = response.context_data["cl"].queryset
        except (AttributeError, KeyError):
            return response  # e.g. a redirect from an invalid filter
        response.context_data["extracost_totals"] = _extracost_totals(qs)
        return response

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# --- Ozon sales profit report ------------------------------------------------

class OzonUploadForm(forms.Form):
    accruals_file = forms.FileField(
        label="Отчёт по начислениям (.xlsx)",
        required=False,
        help_text="«Отчёт по начислениям» Ozon. Обязателен для нового периода; повторная "
                  "загрузка заменяет период (рекламу за этот период нужно загрузить снова).",
    )
    ad_file = forms.FileField(
        label="Аналитика продвижения (.xlsx)",
        required=False,
        help_text="Необязательно. Распределяет рекламу («Оплата за клик») по товарам по SKU; "
                  "сопоставляется с отчётом по начислениям за тот же период.",
    )
    bundle_file = forms.FileField(
        label="Состав наборов (.xlsx)",
        required=False,
        help_text="Необязательно. Из каких товаров состоят наборы — чтобы считать "
                  "себестоимость набора по компонентам. Общие данные (не привязаны к периоду); "
                  "загрузка заменяет весь список и пересчитывает все отчёты Ozon.",
    )

    def clean(self):
        cleaned = super().clean()
        if not any(cleaned.get(k) for k in ("accruals_file", "ad_file", "bundle_file")):
            raise forms.ValidationError("Загрузите хотя бы один файл.")
        return cleaned


@admin.register(OzonReport)
class OzonReportAdmin(admin.ModelAdmin):
    """Detailed Ozon-sales profit, from the uploaded Ozon «Отчёт по начислениям» (plus an
    optional «Аналитика продвижения» for per-SKU advertising). A standalone marketplace
    report that does not change the 1С-based reports; it reuses the FIFO engine read-only
    to value COGS. «Загрузить отчёт Ozon» parses and stores a period's files and computes
    the per-product profit; «Отчёт о прибыли» shows it (revenue − Ozon fees − реклама −
    FIFO себестоимость) with an Excel export. Re-uploading a period replaces it.
    Account-level charges (без артикула) are excluded from the P&L; advertising is
    attributed to products by SKU, and unmatched advertising / other account fees are
    shown separately."""

    change_list_template = "admin/reports/ozonreport/change_list.html"
    list_display = ("period_from", "period_to", "row_count", "uploaded_at", "profit_link")
    ordering = ("-period_to", "-period_from")
    readonly_fields = ("period_from", "period_to", "filename", "row_count", "uploaded_at")
    show_full_result_count = False

    def profit_link(self, obj):
        url = reverse("admin:reports_ozon_report", args=[obj.pk])
        return format_html('<a href="{}">Отчёт о прибыли</a>', url)

    profit_link.short_description = "Отчёт"

    def has_add_permission(self, request):
        return False  # added via the upload view, not the standard add form

    def get_urls(self):
        custom = [
            path(
                "upload/",
                self.admin_site.admin_view(self.upload_view),
                name="reports_ozon_upload",
            ),
            path(
                "<int:report_id>/report/",
                self.admin_site.admin_view(self.report_view),
                name="reports_ozon_report",
            ),
        ]
        return custom + super().get_urls()

    def upload_view(self, request):
        """Upload the Ozon accruals and/or advertising .xlsx: parse → store → compute."""
        if request.method == "POST":
            form = OzonUploadForm(request.POST, request.FILES)
            if form.is_valid():
                try:
                    report, msg = self._handle_upload(form.cleaned_data)
                except Exception as exc:  # user-facing parse/compute failure
                    self.message_user(
                        request, f"Не удалось обработать файл: {exc}", level=messages.ERROR,
                    )
                else:
                    self.message_user(request, msg, level=messages.SUCCESS)
                    if report is not None:
                        return redirect("admin:reports_ozon_report", report_id=report.pk)
                    return redirect("admin:reports_ozonreport_changelist")
        else:
            form = OzonUploadForm()
        context = {
            **self.admin_site.each_context(request),
            "title": "Загрузить отчёт Ozon",
            "opts": self.model._meta,
            "form": form,
        }
        return render(request, "admin/reports/ozonreport/upload.html", context)

    def _handle_upload(self, cleaned):
        """Store whichever files were given (accruals creates/replaces the period;
        advertising attaches to the period's report, matched by period; bundle composition
        is global master data), then recompute. A bundle upload changes COGS for every
        report, so all reports are recomputed; otherwise only the affected one. Returns
        ``(report_or_None, success_message)`` — ``report`` is ``None`` for a bundle-only
        upload (nothing period-specific to open)."""
        accruals = cleaned.get("accruals_file")
        ad = cleaned.get("ad_file")
        bundles = cleaned.get("bundle_file")
        report = None
        parts = []
        if accruals:
            period, rows = parse_ozon_workbook(accruals)
            report = store_ozon_report(period, accruals.name, rows)
            parts.append(
                f"начисления — {report.row_count} строк за "
                f"{report.period_from}–{report.period_to}"
            )
        if ad:
            ad_period, spend_by_sku, product_by_sku = parse_ozon_ad_workbook(ad)
            if report is None:
                report = OzonReport.objects.filter(
                    period_from=ad_period[0], period_to=ad_period[1],
                ).first()
                if report is None:
                    raise ValueError(
                        f"Нет отчёта по начислениям за период {ad_period[0]}–{ad_period[1]}. "
                        "Сначала загрузите «Отчёт по начислениям» за этот период."
                    )
            elif (report.period_from, report.period_to) != ad_period:
                raise ValueError(
                    "Период «Аналитики продвижения» не совпадает с периодом отчёта "
                    "по начислениям."
                )
            n_ad = store_ad_spend(report, spend_by_sku, product_by_sku)
            parts.append(f"реклама — {n_ad} SKU")
        if bundles:
            brows = parse_bundle_workbook(bundles)
            n_items = store_bundles(brows)
            n_bundles = len({r["bundle_code"] for r in brows})
            parts.append(f"состав наборов — {n_bundles} наборов ({n_items} позиций)")

        # A bundle upload affects every report's COGS → recompute all; otherwise just the
        # report the accruals/advertising belongs to.
        if bundles:
            reports = list(OzonReport.objects.all())
            for rep in reports:
                compute_ozon_report(rep)
            return report, (
                f"Загружено ({'; '.join(parts)}); пересчитано отчётов: {len(reports)}."
            )
        n = compute_ozon_report(report)
        return report, f"Загружено ({'; '.join(parts)}); рассчитано {n} товаров."

    def report_view(self, request, report_id):
        """Per-product Ozon profit for one uploaded report, on-screen or .xlsx."""
        report = get_object_or_404(OzonReport, pk=report_id)
        if request.GET.get("format") == "xlsx":
            data = build_ozon_xlsx(report)
            fname = f"ozon_profit_{report.period_from}_{report.period_to}.xlsx"
            response = HttpResponse(
                data,
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
            response["Content-Disposition"] = f'attachment; filename="{fname}"'
            return response

        rows, totals, footnote = build_ozon_rows(report)
        context = {
            **self.admin_site.each_context(request),
            "title": f"Прибыль Ozon: {report.period_from} — {report.period_to}",
            "opts": self.model._meta,
            "report": report,
            "rows": rows,
            "totals": totals,
            "footnote": footnote,
        }
        return render(request, "admin/reports/ozonreport/report.html", context)


@admin.register(OzonSaleProfit)
class OzonSaleProfitAdmin(admin.ModelAdmin):
    """Read-only drill-down into the materialized per-product Ozon profit."""

    list_display = (
        "report", "code", "product", "units", "revenue", "ozon_net", "cogs",
        "shortfall_qty", "profit",
    )
    list_filter = ("report",)
    search_fields = ("code", "product")
    ordering = ("-profit",)
    show_full_result_count = False

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(OzonAccrual)
class OzonAccrualAdmin(admin.ModelAdmin):
    """Read-only drill-down into the raw uploaded Ozon accrual rows."""

    list_display = (
        "report", "date", "service_group", "charge_type", "code", "product",
        "quantity", "amount",
    )
    list_filter = ("report", "service_group")
    search_fields = ("code", "product", "charge_type", "accrual_id")
    ordering = ("-id",)
    show_full_result_count = False

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(OzonAdSpend)
class OzonAdSpendAdmin(admin.ModelAdmin):
    """Read-only drill-down into the per-SKU advertising spend from «Аналитика продвижения»."""

    list_display = ("report", "sku", "product", "spend")
    list_filter = ("report",)
    search_fields = ("sku", "product")
    ordering = ("-spend",)
    show_full_result_count = False

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(OzonBundle)
class OzonBundleAdmin(admin.ModelAdmin):
    """Read-only drill-down into the stored bundle compositions («состав наборов»), uploaded
    via «Загрузить отчёт Ozon». One row per (набор, компонент)."""

    list_display = ("bundle_code", "bundle_product", "code", "product", "quantity", "uploaded_at")
    search_fields = ("bundle_code", "bundle_product", "code", "product")
    ordering = ("bundle_code", "code")
    show_full_result_count = False

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
