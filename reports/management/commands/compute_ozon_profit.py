"""Recompute the materialized Ozon profit (``reports.OzonSaleProfit``) for one or all
uploaded Ozon reports, from the already-stored raw accruals and the current FIFO cost
data. DB-only (reads no file) — run it after a 1С cost sync to refresh COGS without
re-uploading, mirroring how ``compute_cogs`` is re-runnable.

COGS is taken from the profit report's own costing (``reports.ProfitEntry``), so run
``compute_cogs`` FIRST — this command reads the cost it produced. Until then a product's
COGS falls back / shows as «без себестоимости».

    manage.py compute_ozon_profit            # all reports
    manage.py compute_ozon_profit 3          # report id 3
"""
from django.core.management.base import BaseCommand, CommandError

from reports.models import OzonReport
from reports.ozon_report import compute_report


class Command(BaseCommand):
    help = "Пересчитать прибыль Ozon (reports.OzonSaleProfit) из загруженных начислений."

    def add_arguments(self, parser):
        parser.add_argument(
            "report_id", nargs="?", type=int, default=None,
            help="ID отчёта Ozon (по умолчанию — все загруженные отчёты).",
        )

    def handle(self, *args, **opts):
        qs = OzonReport.objects.all()
        if opts["report_id"] is not None:
            qs = qs.filter(pk=opts["report_id"])
            if not qs.exists():
                raise CommandError(f"Отчёт Ozon id={opts['report_id']} не найден.")
        reports = list(qs.order_by("period_from"))
        if not reports:
            self.stdout.write("Нет загруженных отчётов Ozon.")
            return
        for report in reports:
            n = compute_report(report)
            self.stdout.write(self.style.SUCCESS(
                f"Отчёт Ozon {report.period_from}–{report.period_to}: "
                f"рассчитано {n} строк прибыли по товарам."
            ))
