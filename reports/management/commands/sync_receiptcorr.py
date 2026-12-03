"""Fetch «Корректировка поступления» documents from 1С (УНФ) into the site DB.

A receipt correction adjusts the quantity/value of an earlier document (its
presentation string is in ``correctedDoc``). Most lines are unchanged; the
correction's effect is the delta between the new and before-change values.
Like the other 1С mirrors this runs office-side; config in
``settings.RECEIPTCORR_1C``.

``correctedDoc`` is parsed (shared ``receipt_ref.parse_doc_ref``) into the
corrected document's type / number («00НФ-…») / date, so a correction of a
«Приходная накладная» can be joined to the goods receipt in the report. Each
line is a goods line (``items``) or a service line (``expenses``), split by
``is_expense``. The feed reuses ``number`` across documents (only ``(number,
date)`` unique) so the sync does a full refresh.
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

from reports.models import ReceiptCorrection, ReceiptCorrectionLine
from reports.receipt_ref import parse_doc_ref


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
    """Parse feed rows into ``[(ReceiptCorrection, [line-kwargs, ...]), ...]`` and a
    skip count. Pure (no DB). ``amount`` is the summed new line value, ``amount_delta``
    the summed change (after − before)."""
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
        corrected_doc = _text(row.get("correctedDoc"), 255)
        corrected_type, corrected_number, corrected_date = parse_doc_ref(corrected_doc)
        lines = []
        amount = Decimal("0")
        amount_delta = Decimal("0")
        # items = goods, expenses = services/additional costs — same before/after shape.
        for is_expense, key in ((False, "items"), (True, "expenses")):
            for line in (row.get(key) or []):
                if not isinstance(line, dict):
                    continue
                line_sum = _dec(line.get("sum"))
                sum_before = _dec(line.get("sumBeforeChange"))
                amount += line_sum
                amount_delta += line_sum - sum_before
                lines.append({
                    "is_expense": is_expense,
                    "code": _text(line.get("code"), 32),
                    "product": _text(line.get("product"), 255),
                    "warehouse": _text(line.get("warehouse"), 128),
                    "quantity": _dec(line.get("quantity")),
                    "quantity_before": _dec(line.get("quantityBeforeChange")),
                    "line_sum": line_sum,
                    "sum_before": sum_before,
                })
        document = ReceiptCorrection(
            operation_type=_text(row.get("operationType"), 64),
            number=number,
            date=date,
            counterparty=_text(row.get("counterparty"), 255),
            comment=_text(row.get("comment")),
            organization=_text(row.get("organization"), 128),
            warehouse=_text(row.get("warehouse"), 128),
            corrected_doc=corrected_doc,
            corrected_type=_text(corrected_type, 128),
            corrected_number=corrected_number,
            corrected_date=corrected_date,
            amount=amount,
            amount_delta=amount_delta,
        )
        pairs.append((document, lines))
    return pairs, skipped


class Command(BaseCommand):
    help = "Загрузить корректировки поступлений из 1С (УНФ) в БД сайта."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Не писать в БД — только показать, что было бы загружено.",
        )

    def handle(self, *args, **opts):
        cfg = getattr(settings, "RECEIPTCORR_1C", {}) or {}
        url = (cfg.get("URL") or "").strip()
        if not url:
            raise CommandError("RECEIPTCORR_1C_URL не задан (см. .env).")

        rows = self._fetch(url, cfg)
        if not isinstance(rows, list):
            raise CommandError("Ожидался JSON-массив корректировок от 1С.")

        pairs, skipped = build_objects(rows)
        n_lines = sum(len(lines) for _d, lines in pairs)
        linked = sum(1 for d, _l in pairs if d.corrects_receipt)

        if opts["dry_run"]:
            self.stdout.write(self.style.SUCCESS(
                f"Готово (dry-run): разобрано {len(pairs)} корректировок / {n_lines} строк "
                f"(из них связаны с приходной накладной: {linked}), пропущено {skipped}. "
                f"В БД ничего не записано."
            ))
            return

        with transaction.atomic():
            ReceiptCorrectionLine.objects.all().delete()
            ReceiptCorrection.objects.all().delete()
            ReceiptCorrection.objects.bulk_create([d for d, _l in pairs], batch_size=500)
            lines = [
                ReceiptCorrectionLine(document=document, **kw)
                for document, line_kwargs in pairs
                for kw in line_kwargs
            ]
            ReceiptCorrectionLine.objects.bulk_create(lines, batch_size=1000)
        self.stdout.write(self.style.SUCCESS(
            f"Готово: загружено {len(pairs)} корректировок / {len(lines)} строк "
            f"(связаны с приходной накладной: {linked}), пропущено {skipped} (таблица обновлена)."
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
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise CommandError(f"Некорректный JSON из 1С: {exc}")
