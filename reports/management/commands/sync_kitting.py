"""Fetch stock-kitting documents «Комплектация запасов» from 1С (УНФ) into the site DB.

Each document assembles («Сборка») or disassembles («Разборка») a *kit* product (the
document-level code/product/quantity) from/into its *components* (``items``). The feed
carries only code/product/quantity — no price/sum — so the cost of an assembled kit is
the FIFO cost of the consumed components (computed by ``compute_cogs``), and vice-versa
for a disassembly. This matters for correct COGS: kit products are sold but never
purchased (they are built here), and the components must leave stock when consumed.

Small feed; a plain FULL refresh (delete all + bulk_create) like the other cost-side
mirrors. ``(number, date)`` is unique in the feed but ``number`` alone is not, so no
unique constraint is enforced.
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

from reports.models import Kitting, KittingLine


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
    """Parse feed rows into ``[(Kitting, [line-kwargs, ...]), ...]`` and a skip count.
    Pure (no DB). The kit (result) product is the document-level code/product/quantity;
    ``items`` are the components."""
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
        for line in (row.get("items") or []):
            if not isinstance(line, dict):
                continue
            lines.append({
                "code": _text(line.get("code"), 32),
                "product": _text(line.get("product"), 255),
                "warehouse": _text(line.get("warehouse"), 128),
                "quantity": _dec(line.get("quantity")),
            })
        document = Kitting(
            operation_type=_text(row.get("operationType"), 64),
            number=number,
            date=date,
            comment=_text(row.get("comment")),
            organization=_text(row.get("organization"), 128),
            warehouse=_text(row.get("warehouse"), 128),
            kit_code=_text(row.get("code"), 32),
            kit_product=_text(row.get("product"), 255),
            kit_quantity=_dec(row.get("quantity")),
        )
        pairs.append((document, lines))
    return pairs, skipped


class Command(BaseCommand):
    help = "Загрузить «Комплектация запасов» (сборка/разборка) из 1С (УНФ) в БД сайта."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Не писать в БД — только показать, что было бы загружено.")

    def handle(self, *args, **opts):
        cfg = getattr(settings, "KITTING_1C", {}) or {}
        url = (cfg.get("URL") or "").strip()
        if not url:
            raise CommandError("KITTING_1C_URL не задан (см. .env).")

        rows = self._fetch(url, cfg)
        if not isinstance(rows, list):
            raise CommandError("Ожидался JSON-массив документов комплектации от 1С.")

        pairs, skipped = build_objects(rows)
        n_lines = sum(len(lines) for _d, lines in pairs)
        n_assembly = sum(1 for d, _l in pairs if d.is_assembly)
        n_disassembly = len(pairs) - n_assembly

        if opts["dry_run"]:
            self.stdout.write(self.style.SUCCESS(
                f"Готово (dry-run): разобрано {len(pairs)} документов "
                f"(сборка {n_assembly} / разборка {n_disassembly}) / {n_lines} строк-компонентов, "
                f"пропущено {skipped}. В БД ничего не записано."
            ))
            return

        with transaction.atomic():
            KittingLine.objects.all().delete()
            Kitting.objects.all().delete()
            Kitting.objects.bulk_create([d for d, _l in pairs], batch_size=500)
            lines = [
                KittingLine(document=document, **kw)
                for document, line_kwargs in pairs
                for kw in line_kwargs
            ]
            KittingLine.objects.bulk_create(lines, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f"Готово: загружено {len(pairs)} документов "
            f"(сборка {n_assembly} / разборка {n_disassembly}) / {len(lines)} строк-компонентов, "
            f"пропущено {skipped}."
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
