"""Fetch sales from 1С (УНФ) into the site DB — the revenue side of the profit
report.

This feed is large (~196k documents / ~700k lines, ~227 MB in full), and the
endpoint accepts ``?from=&to=`` (inclusive). So, unlike the other mirrors, the
sync can refresh just a date window:

* ``sync_sales``                 — FULL refresh (downloads everything; initial load / rebuild).
* ``sync_sales --days 60``       — refresh the last 60 days (routine; what the cron uses).
* ``sync_sales --from X --to Y`` — refresh an explicit [X, Y] date window.

A windowed run deletes only the sales whose ``date`` falls in the window and
reloads that window, leaving the rest untouched (sales don't change date). The
feed reuses ``number`` across documents (only ``(number, date)`` is unique), so
within its scope the sync always fully replaces rather than upserting.
"""
import json
import urllib.error
import urllib.request
from base64 import b64encode
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date

from reports.models import Sale, SaleLine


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


def build_objects(rows):
    """Parse feed rows into ``[(Sale, [line-kwargs, ...]), ...]`` and a skip count.
    Pure (no DB). ``amount`` is the sum of the line sums (document revenue)."""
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
        lines = []
        total = Decimal("0")
        for line in (row.get("items") or []):
            if not isinstance(line, dict):
                continue
            line_sum = _dec(line.get("sum"))
            total += line_sum
            lines.append({
                "code": _text(line.get("code"), 32),
                "product": _text(line.get("product"), 255),
                "warehouse": _text(line.get("warehouse"), 128),
                "quantity": _dec(line.get("quantity")),
                "line_sum": line_sum,
            })
        document = Sale(
            number=number,
            date=date,
            operation_type=_text(row.get("operationType"), 32),
            price_type=_text(row.get("priceType"), 64),
            counterparty=_text(row.get("counterparty"), 255),
            consignee=_text(row.get("consignee"), 255),
            comment=_text(row.get("comment")),
            organization=_text(row.get("organization"), 128),
            warehouse=_text(row.get("warehouse"), 128),
            amount=total,
        )
        pairs.append((document, lines))
    return pairs, skipped


class Command(BaseCommand):
    help = "Загрузить продажи из 1С (УНФ) в БД сайта (полностью или за период)."

    def add_arguments(self, parser):
        parser.add_argument("--from", dest="date_from", help="Начало периода, YYYY-MM-DD.")
        parser.add_argument("--to", dest="date_to", help="Конец периода (включительно), YYYY-MM-DD.")
        parser.add_argument("--days", type=int, help="Период: последние N дней (по сегодня).")
        parser.add_argument("--dry-run", action="store_true",
                            help="Не писать в БД — только показать, что было бы загружено.")

    def handle(self, *args, **opts):
        cfg = getattr(settings, "SALES_1C", {}) or {}
        url = (cfg.get("URL") or "").strip()
        if not url:
            raise CommandError("SALES_1C_URL не задан (см. .env).")

        date_from, date_to = self._window(opts)
        params = []
        if date_from:
            params.append(f"from={date_from.isoformat()}")
        if date_to:
            params.append(f"to={date_to.isoformat()}")
        feed_url = url + ("?" + "&".join(params) if params else "")
        windowed = bool(params)

        rows = self._fetch(feed_url, cfg)
        if not isinstance(rows, list):
            raise CommandError("Ожидался JSON-массив продаж от 1С.")

        pairs, skipped = build_objects(rows)
        n_lines = sum(len(lines) for _d, lines in pairs)
        scope = (f"период {date_from or '…'}..{date_to or '…'}" if windowed else "полностью")

        if opts["dry_run"]:
            self.stdout.write(self.style.SUCCESS(
                f"Готово (dry-run, {scope}): разобрано {len(pairs)} продаж / {n_lines} строк, "
                f"пропущено {skipped}. В БД ничего не записано."
            ))
            return

        with transaction.atomic():
            sales_qs = Sale.objects.all()
            if date_from:
                sales_qs = sales_qs.filter(date__gte=date_from)
            if date_to:
                sales_qs = sales_qs.filter(date__lte=date_to)
            # Delete lines first (avoids the cascade collector loading everything),
            # then the sales in scope.
            SaleLine.objects.filter(document__in=sales_qs).delete()
            deleted = sales_qs.delete()[0]
            Sale.objects.bulk_create([d for d, _l in pairs], batch_size=500)
            lines = [
                SaleLine(document=document, **kw)
                for document, line_kwargs in pairs
                for kw in line_kwargs
            ]
            SaleLine.objects.bulk_create(lines, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f"Готово ({scope}): удалено {deleted} старых, загружено {len(pairs)} продаж / "
            f"{len(lines)} строк, пропущено {skipped}."
        ))

    def _window(self, opts):
        """Resolve the date window from args. Explicit --from/--to win over --days;
        none given → full refresh (None, None)."""
        date_from = parse_date(opts["date_from"]) if opts.get("date_from") else None
        date_to = parse_date(opts["date_to"]) if opts.get("date_to") else None
        if opts.get("date_from") and date_from is None:
            raise CommandError("Некорректная дата в --from (нужен YYYY-MM-DD).")
        if opts.get("date_to") and date_to is None:
            raise CommandError("Некорректная дата в --to (нужен YYYY-MM-DD).")
        if date_from is None and date_to is None and opts.get("days"):
            days = opts["days"]
            if days <= 0:
                raise CommandError("--days должно быть положительным.")
            today = timezone.localdate()
            date_from, date_to = today - timedelta(days=days), today
        return date_from, date_to

    def _fetch(self, url, cfg):
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        user = (cfg.get("USER") or "").strip()
        if user:
            token = b64encode(f"{user}:{cfg.get('PASSWORD') or ''}".encode("utf-8")).decode("ascii")
            req.add_header("Authorization", "Basic " + token)
        timeout = int(cfg.get("TIMEOUT") or 600)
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
