"""Fetch «Отчёт комиссионера» from 1С (УНФ) into the site DB — the revenue side of
consigned goods.

A commission agent (OZON/WB) reports, per period, what it actually sold to end
customers and at what price. This is the revenue event the profit report uses for
consigned goods: a «Передача на комиссию» hand-off only moves stock (the goods stay
economically ours), so revenue is recognized here, not at the hand-off.

Each document carries ``items`` (sold lines) and may carry ``returns`` (customer
returns, folded in with negative quantity/sum) and ``services`` (the agent's fee —
ignored here; it is an operating expense tracked in the «Денежный поток» report).

The feed is small relative to ``sync_sales`` and reuses ``number`` across documents
(only ``(number, date)`` is unique), so this is always a FULL refresh.
"""
import json
import urllib.error
import urllib.request
from base64 import b64encode
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils.dateparse import parse_date

from reports.models import CommissionReport, CommissionReportLine


def _text(value, limit=None):
    text = "" if value is None else str(value).strip()
    return text[:limit] if limit else text


def _dec(value):
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _lines(rows, sign):
    """Parse a feed line array (``items`` or ``returns``) into line kwargs. ``sign``
    is +1 for sold items, -1 for returns (so a return reverses revenue and quantity)."""
    out = []
    for line in (rows or []):
        if not isinstance(line, dict):
            continue
        out.append({
            "code": _text(line.get("code"), 32),
            "product": _text(line.get("product"), 255),
            "quantity": sign * _dec(line.get("quantity")),
            "line_sum": sign * _dec(line.get("sum")),
        })
    return out


def build_objects(rows):
    """Parse feed rows into ``[(CommissionReport, [line-kwargs, ...]), ...]`` and a skip
    count. Pure (no DB). ``amount`` is the net of item sums minus return sums; the
    ``services`` (agent fee) array is intentionally ignored."""
    pairs = []
    skipped = 0
    for row in rows:
        if not isinstance(row, dict):
            skipped += 1
            continue
        number = _text(row.get("number"), 32)
        date = parse_date(_text(row.get("date")))
        if not number or date is None:
            skipped += 1
            continue
        lines = _lines(row.get("items"), 1) + _lines(row.get("returns"), -1)
        total = sum((l["line_sum"] for l in lines), Decimal("0"))
        document = CommissionReport(
            number=number,
            date=date,
            operation_type=_text(row.get("operationType"), 32),
            counterparty=_text(row.get("counterparty"), 255),
            comment=_text(row.get("comment")),
            organization=_text(row.get("organization"), 128),
            amount=total,
        )
        pairs.append((document, lines))
    return pairs, skipped


class Command(BaseCommand):
    help = "Загрузить отчёты комиссионера из 1С (УНФ) в БД сайта (полностью)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Не писать в БД — только показать, что было бы загружено.")

    def handle(self, *args, **opts):
        cfg = getattr(settings, "COMMISSIONREPORT_1C", {}) or {}
        url = (cfg.get("URL") or "").strip()
        if not url:
            raise CommandError("COMMISSIONREPORT_1C_URL не задан (см. .env).")

        rows = self._fetch(url, cfg)
        if not isinstance(rows, list):
            raise CommandError("Ожидался JSON-массив отчётов комиссионера от 1С.")

        pairs, skipped = build_objects(rows)
        n_lines = sum(len(lines) for _d, lines in pairs)

        if opts["dry_run"]:
            self.stdout.write(self.style.SUCCESS(
                f"Готово (dry-run): разобрано {len(pairs)} отчётов / {n_lines} строк, "
                f"пропущено {skipped}. В БД ничего не записано."
            ))
            return

        with transaction.atomic():
            CommissionReportLine.objects.all().delete()
            deleted = CommissionReport.objects.all().delete()[0]
            CommissionReport.objects.bulk_create([d for d, _l in pairs], batch_size=500)
            lines = [
                CommissionReportLine(document=document, **kw)
                for document, line_kwargs in pairs
                for kw in line_kwargs
            ]
            CommissionReportLine.objects.bulk_create(lines, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f"Готово: удалено {deleted} старых, загружено {len(pairs)} отчётов / "
            f"{len(lines)} строк, пропущено {skipped}."
        ))

    def _fetch(self, url, cfg):
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        user = (cfg.get("USER") or "").strip()
        if user:
            token = b64encode(f"{user}:{cfg.get('PASSWORD') or ''}".encode("utf-8")).decode("ascii")
            req.add_header("Authorization", "Basic " + token)
        timeout = int(cfg.get("TIMEOUT") or 180)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise CommandError(f"1С вернула ошибку HTTP {exc.code}: {exc.reason}")
        except urllib.error.URLError as exc:
            raise CommandError(f"Не удалось подключиться к 1С ({url}): {exc.reason}")
        except Exception as exc:  # noqa: BLE001
            raise CommandError(f"Ошибка запроса к 1С: {exc}")
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise CommandError(f"Некорректный JSON из 1С: {exc}")
