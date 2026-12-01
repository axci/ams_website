"""Fetch warehouse movements from 1С (УНФ) into the site DB.

The feed carries two ``operationType``s: «Перемещение» (goods moved between
warehouses — inventory-neutral) and «Списание на расходы» (a write-off to
expenses, whose cost the profit report computes from the product's landed cost
by ``code``). Items have only code/product/quantity (no value in the feed).

Like the other 1С mirrors this runs office-side and writes over the tunnel;
config in ``settings.TRANSFER_1C``. The feed returns the full set and reuses
``number`` across documents (only ``(number, date)`` is unique), so the sync does
a full refresh (delete + bulk_create).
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

from reports.models import Transfer, TransferLine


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
    """Parse feed rows into ``[(Transfer, [line-kwargs, ...]), ...]`` and a skip
    count. Pure (no DB)."""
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
        document = Transfer(
            operation_type=_text(row.get("operationType"), 64),
            number=number,
            date=date,
            comment=_text(row.get("comment")),
            organization=_text(row.get("organization"), 128),
            warehouse_from=_text(row.get("warehouseFrom"), 128),
            warehouse_to=_text(row.get("warehouseTo"), 128),
        )
        lines = []
        for line in (row.get("items") or []):
            if not isinstance(line, dict):
                continue
            lines.append({
                "code": _text(line.get("code"), 32),
                "product": _text(line.get("product"), 255),
                "quantity": _dec(line.get("quantity")),
            })
        pairs.append((document, lines))
    return pairs, skipped


class Command(BaseCommand):
    help = "Загрузить перемещения и списание на расходы из 1С (УНФ) в БД сайта."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Не писать в БД — только показать, что было бы загружено.",
        )

    def handle(self, *args, **opts):
        cfg = getattr(settings, "TRANSFER_1C", {}) or {}
        url = (cfg.get("URL") or "").strip()
        if not url:
            raise CommandError("TRANSFER_1C_URL не задан (см. .env).")

        rows = self._fetch(url, cfg)
        if not isinstance(rows, list):
            raise CommandError("Ожидался JSON-массив перемещений от 1С.")

        pairs, skipped = build_objects(rows)
        n_lines = sum(len(lines) for _d, lines in pairs)
        moves = sum(1 for d, _l in pairs if d.operation_type == Transfer.TRANSFER)
        writeoffs = sum(1 for d, _l in pairs if d.operation_type == Transfer.WRITEOFF)

        if opts["dry_run"]:
            self.stdout.write(self.style.SUCCESS(
                f"Готово (dry-run): перемещений {moves} / списаний на расходы {writeoffs} "
                f"(всего {len(pairs)} док. / {n_lines} строк), пропущено {skipped}. "
                f"В БД ничего не записано."
            ))
            return

        with transaction.atomic():
            TransferLine.objects.all().delete()
            Transfer.objects.all().delete()
            Transfer.objects.bulk_create([d for d, _l in pairs], batch_size=500)
            lines = [
                TransferLine(document=document, **kw)
                for document, line_kwargs in pairs
                for kw in line_kwargs
            ]
            TransferLine.objects.bulk_create(lines, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f"Готово: перемещений {moves} / списаний на расходы {writeoffs} "
            f"(всего {len(pairs)} док. / {len(lines)} строк), пропущено {skipped} "
            f"(таблица обновлена)."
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
