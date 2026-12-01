"""Fetch inventory-count adjustments from 1С (УНФ): stockin «Оприходование»
(goods posted in) and stockout «Списание» (goods written off).

Both feeds share one shape and land in a single table (``reports.StockAdjustment``
/ ``StockAdjustmentLine``) split by ``direction``. Like the other 1С mirrors this
runs office-side and writes to the site DB over the tunnel; config in
``settings.STOCKIN_1C`` / ``settings.STOCKOUT_1C`` (URL + optional Basic auth,
reusing ERP_* by default).

Both feeds return the full set each time and reuse ``number`` across documents
(only ``(number, date)`` is unique, no stable id), so the sync does a full
refresh. It fetches BOTH feeds first and only then rewrites the table in one
transaction — if either fetch fails nothing is touched, so the last good data
for both directions survives.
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

from reports.models import StockAdjustment, StockAdjustmentLine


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


def build_objects(rows, direction):
    """Parse feed rows into ``[(StockAdjustment, [line-kwargs, ...]), ...]`` and a
    skip count. Pure (no DB). ``amount`` is the sum of the line sums (the feed has
    no document total).

    For write-offs (``direction == OUTFLOW``) the feed's ``price``/``sum`` are
    intentionally ignored (stored as 0): the cost of written-off goods is computed
    from the product's landed cost (by ``code``) in the report, not taken from the
    feed — so only ``quantity`` and ``code`` matter here. Surplus postings
    (``INFLOW``) keep their feed values.
    """
    is_out = direction == StockAdjustment.OUTFLOW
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
            price = Decimal("0") if is_out else _dec(line.get("price"))
            line_sum = Decimal("0") if is_out else _dec(line.get("sum"))
            total += line_sum
            lines.append({
                "code": _text(line.get("code"), 32),
                "product": _text(line.get("product"), 255),
                "quantity": _dec(line.get("quantity")),
                "price": price,
                "line_sum": line_sum,
            })
        document = StockAdjustment(
            direction=direction,
            number=number,
            date=date,
            comment=_text(row.get("comment")),
            organization=_text(row.get("organization"), 128),
            warehouse=_text(row.get("warehouse"), 128),
            amount=total,
        )
        pairs.append((document, lines))
    return pairs, skipped


class Command(BaseCommand):
    help = "Загрузить оприходование и списание (инвентаризация) из 1С (УНФ) в БД сайта."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Не писать в БД — только показать, что было бы загружено.",
        )

    def handle(self, *args, **opts):
        cfg_in = getattr(settings, "STOCKIN_1C", {}) or {}
        cfg_out = getattr(settings, "STOCKOUT_1C", {}) or {}
        url_in = (cfg_in.get("URL") or "").strip()
        url_out = (cfg_out.get("URL") or "").strip()
        if not url_in or not url_out:
            raise CommandError("STOCKIN_1C_URL и STOCKOUT_1C_URL должны быть заданы (см. .env).")

        # Fetch BOTH before writing — a failure here leaves the table untouched.
        pairs_in, skip_in = build_objects(self._fetch(url_in, cfg_in), StockAdjustment.INFLOW)
        pairs_out, skip_out = build_objects(self._fetch(url_out, cfg_out), StockAdjustment.OUTFLOW)
        pairs = pairs_in + pairs_out
        n_lines = sum(len(lines) for _d, lines in pairs)

        if opts["dry_run"]:
            self.stdout.write(self.style.SUCCESS(
                f"Готово (dry-run): оприходование {len(pairs_in)} док. / списание "
                f"{len(pairs_out)} док., всего {n_lines} строк, пропущено "
                f"{skip_in + skip_out}. В БД ничего не записано."
            ))
            return

        with transaction.atomic():
            StockAdjustmentLine.objects.all().delete()
            StockAdjustment.objects.all().delete()
            StockAdjustment.objects.bulk_create([d for d, _l in pairs], batch_size=500)
            lines = [
                StockAdjustmentLine(document=document, **kw)
                for document, line_kwargs in pairs
                for kw in line_kwargs
            ]
            StockAdjustmentLine.objects.bulk_create(lines, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f"Готово: оприходование {len(pairs_in)} док. / списание {len(pairs_out)} док., "
            f"загружено {len(lines)} строк, пропущено {skip_in + skip_out} (таблица обновлена)."
        ))

    def _fetch(self, url, cfg):
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        user = (cfg.get("USER") or "").strip()
        if user:
            token = b64encode(f"{user}:{cfg.get('PASSWORD') or ''}".encode("utf-8")).decode("ascii")
            req.add_header("Authorization", "Basic " + token)
        timeout = int(cfg.get("TIMEOUT") or 120)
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
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise CommandError(f"Некорректный JSON из 1С: {exc}")
        if not isinstance(data, list):
            raise CommandError(f"Ожидался JSON-массив от 1С ({url}).")
        return data
