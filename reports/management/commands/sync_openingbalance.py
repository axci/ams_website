"""Fetch opening balances «Ввод начальных остатков» from 1С (УНФ) into the site DB.

This is the initial product stock (quantity + total value) at the data start — it
seeds the FIFO **opening lots** of the profit report so sales of pre-history stock
are costed instead of flagged as shortfall. Small feed; a plain FULL refresh (delete
all + bulk_create) like the other cost-side mirrors. ``(number, date)`` is unique in
the feed but ``number`` alone is not, so no unique constraint is enforced.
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

from reports.models import OpeningBalance, OpeningBalanceLine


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
    """Parse feed rows into ``[(OpeningBalance, [line-kwargs, ...]), ...]`` and a
    skip count. Pure (no DB). ``amount`` is the sum of the line values."""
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
        document = OpeningBalance(
            number=number,
            date=date,
            business_operation=_text(row.get("businessOperation"), 128),
            organization=_text(row.get("organization"), 128),
            amount=total,
        )
        pairs.append((document, lines))
    return pairs, skipped


class Command(BaseCommand):
    help = "Загрузить начальные остатки «Ввод начальных остатков» из 1С (УНФ) в БД сайта."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Не писать в БД — только показать, что было бы загружено.")

    def handle(self, *args, **opts):
        cfg = getattr(settings, "OPENINGBALANCE_1C", {}) or {}
        url = (cfg.get("URL") or "").strip()
        if not url:
            raise CommandError("OPENINGBALANCE_1C_URL не задан (см. .env).")

        rows = self._fetch(url, cfg)
        if not isinstance(rows, list):
            raise CommandError("Ожидался JSON-массив начальных остатков от 1С.")

        pairs, skipped = build_objects(rows)
        n_lines = sum(len(lines) for _d, lines in pairs)
        total_value = sum((d.amount for d, _l in pairs), Decimal("0"))

        if opts["dry_run"]:
            self.stdout.write(self.style.SUCCESS(
                f"Готово (dry-run): разобрано {len(pairs)} документов / {n_lines} строк "
                f"на сумму {total_value}, пропущено {skipped}. В БД ничего не записано."
            ))
            return

        with transaction.atomic():
            OpeningBalanceLine.objects.all().delete()
            OpeningBalance.objects.all().delete()
            OpeningBalance.objects.bulk_create([d for d, _l in pairs], batch_size=500)
            lines = [
                OpeningBalanceLine(document=document, **kw)
                for document, line_kwargs in pairs
                for kw in line_kwargs
            ]
            OpeningBalanceLine.objects.bulk_create(lines, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f"Готово: загружено {len(pairs)} документов / {len(lines)} строк "
            f"на сумму {total_value}, пропущено {skipped}."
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
