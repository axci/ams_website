from django.db import models

from .cashflow_report import REPORT_LINES


class CashflowDocument(models.Model):
    """A cash-flow document pulled from 1С (УНФ) by the ``sync_cashflow`` command.

    1С lives on the office LAN and is unreachable from the VPS, so the office-side
    sync populates these rows (writing to the site DB, like the ERP sync) and the
    admin report reads them. The feed returns the full set each time and **reuses
    ``number`` across years/journals** (so it is not unique and there is no stable
    id), so the sync fully replaces the table rather than upserting by key.
    """

    number = models.CharField("номер", max_length=64, db_index=True)
    date = models.DateField("дата", db_index=True)
    amount = models.DecimalField("сумма", max_digits=15, decimal_places=2, default=0)
    direction = models.CharField(
        "движение", max_length=32, blank=True, default="", db_index=True,
        help_text="«Поступление» или «Расход» (как в 1С).",
    )
    source = models.CharField(
        "источник", max_length=32, blank=True, default="",
        help_text="«Касса» или «Счет».",
    )
    doc_type = models.CharField("вид документа", max_length=128, blank=True, default="")
    operation_type = models.CharField(
        "вид операции", max_length=128, blank=True, default="",
        help_text="«Вид операции» из 1С (напр. «Перевод на другой счет организации»).",
    )
    organization = models.CharField("организация", max_length=255, blank=True, default="")
    counterparty = models.CharField("контрагент", max_length=255, blank=True, default="")
    article = models.CharField("статья", max_length=255, blank=True, default="", db_index=True)
    comment = models.TextField("комментарий", blank=True, default="")
    purpose = models.TextField("назначение", blank=True, default="")
    # Manual field — NOT from 1С. The sync preserves it across the full refresh
    # (re-applied by the natural key number+doc_type+date+amount), so edits here
    # survive, unlike the 1С-sourced fields which are overwritten each sync.
    note = models.TextField(
        "заметка", blank=True, default="",
        help_text="Ваша заметка к документу. Если заметка заполнена, документ "
        "НЕ изменяется при синхронизации с 1С — строка сохраняется целиком "
        "(иначе поля из 1С перезаписываются при каждой синхронизации).",
    )
    # Set automatically for documents added by hand in the admin (not from 1С).
    # The sync deletes and recreates only the 1С rows (manual=False), so these
    # hand-entered documents survive the full refresh.
    manual = models.BooleanField(
        "добавлено вручную", default=False, editable=False,
        help_text="Документ добавлен вручную в админке (не из 1С) и не "
        "удаляется при синхронизации.",
    )
    synced_at = models.DateTimeField("обновлено синхронизацией", auto_now=True)

    class Meta:
        verbose_name = "движение денежных средств"
        verbose_name_plural = "Денежный поток (отчёт)"
        ordering = ["-date", "-number"]
        indexes = [models.Index(fields=["direction", "date"])]

    def __str__(self):
        return f"{self.number} от {self.date}: {self.amount}"

    @property
    def is_income(self):
        """True for «Поступление» (money in); everything else is treated as out."""
        return self.direction.strip().lower().startswith("поступ")


class CashflowArticleMapping(models.Model):
    """Admin-editable override: map a 1С «Статья» to a line of the ОДДС, or
    exclude it. Built-in defaults live in ``cashflow_report.ARTICLE_TO_LINE``;
    rows here override them, and articles missing from both are flagged after a
    report is built."""

    article = models.CharField(
        "статья (из 1С)", max_length=255, unique=True,
        help_text="Название статьи ДДС, как в 1С (регистр не важен).",
    )
    report_line = models.CharField(
        "строка отчёта", max_length=255, blank=True, default="",
        choices=[(line, line) for line in REPORT_LINES],
        help_text="Куда отнести статью в отчёте ОДДС.",
    )
    exclude = models.BooleanField(
        "исключить из отчёта", default=False,
        help_text="Не учитывать статью (например, перемещения между своими кассами/счетами).",
    )

    class Meta:
        verbose_name = "сопоставление статьи ДДС"
        verbose_name_plural = "Денежный поток: сопоставление статей"
        ordering = ["article"]

    def __str__(self):
        target = "(исключить)" if self.exclude else (self.report_line or "—")
        return f"{self.article} → {target}"


class Receipt(models.Model):
    """A goods receipt pulled from 1С (УНФ) by the ``sync_receipts`` command — the
    cost side of the profit report (what we paid suppliers, plus freight/landed
    costs). Mirrors the [[cashflow-report]] data flow: the office-side sync fetches
    the full feed and replaces the table; the lines hang off :class:`ReceiptLine`.

    ``operationType`` is one of «Поступление от поставщика» (a purchase), «Возврат
    от комиссионера» or «Возврат от покупателя» (goods coming back) — all kept.
    ``(number, date)`` is unique in the feed but not enforced here (the sync does a
    full refresh and must tolerate any future duplicate without aborting).
    """

    number = models.CharField("номер", max_length=32, db_index=True)
    date = models.DateField("дата", db_index=True)
    organization = models.CharField("организация", max_length=128, blank=True, default="")
    counterparty = models.CharField("контрагент", max_length=255, blank=True, default="")
    operation_type = models.CharField(
        "вид операции", max_length=64, blank=True, default="", db_index=True,
        help_text="«Поступление от поставщика», «Возврат от комиссионера» или "
        "«Возврат от покупателя».",
    )
    warehouse = models.CharField("склад", max_length=128, blank=True, default="")
    amount = models.DecimalField("сумма документа", max_digits=15, decimal_places=2, default=0)
    synced_at = models.DateTimeField("обновлено синхронизацией", auto_now=True)

    class Meta:
        verbose_name = "поступление товаров"
        verbose_name_plural = "Поступления товаров (закупки/возвраты)"
        ordering = ["-date", "-number"]
        indexes = [models.Index(fields=["operation_type", "date"])]

    def __str__(self):
        return f"{self.number} от {self.date}: {self.amount}"


class ReceiptLine(models.Model):
    """One line of a :class:`Receipt`: a stock item (``is_expense=False``) or an
    additional-cost line (``is_expense=True``, e.g. «Транспортные услуги» freight).
    Both arrive from 1С with the same shape (product/quantity/price/sum); ``sum`` is
    stored as-is because ~4% of feed lines have ``sum != quantity*price``."""

    receipt = models.ForeignKey(
        Receipt, on_delete=models.CASCADE, related_name="lines", verbose_name="поступление",
    )
    is_expense = models.BooleanField(
        "доп. расход", default=False,
        help_text="Строка дополнительных расходов (напр. доставка), а не товар.",
    )
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С — ключ сопоставления товара между "
        "поступлениями и доп. расходами (для расчёта себестоимости).",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)
    price = models.DecimalField("цена", max_digits=15, decimal_places=2, default=0)
    line_sum = models.DecimalField("сумма", max_digits=15, decimal_places=2, default=0)

    class Meta:
        verbose_name = "строка поступления"
        verbose_name_plural = "строки поступления"
        ordering = ["id"]

    def __str__(self):
        kind = "расход" if self.is_expense else "товар"
        return f"{self.product} ({kind}): {self.quantity} × {self.price} = {self.line_sum}"


class AddExpense(models.Model):
    """A «Дополнительные расходы» document from 1С (УНФ), loaded by the
    ``sync_addexpenses`` command — extra costs (e.g. «Транспортные услуги»
    freight) booked against earlier goods receipts and distributed over their
    goods. Part of true COGS alongside :class:`Receipt`.

    Two line kinds hang off :class:`AddExpenseLine` (via ``is_expense``): the
    **cost** lines (``expenses`` in the feed — what ``amount`` totals) and the
    **goods** lines (``items`` — the receipt goods the cost is spread over, each
    naming its receipt in ``receipt_doc``). ``(number, date)`` is unique in the
    feed but ``number`` alone is not, so — like [[Receipt]] / cashflow — the sync
    does a full refresh and no unique constraint is enforced.
    """

    number = models.CharField("номер", max_length=32, db_index=True)
    date = models.DateField("дата", db_index=True)
    organization = models.CharField("организация", max_length=128, blank=True, default="")
    counterparty = models.CharField("контрагент", max_length=255, blank=True, default="")
    amount = models.DecimalField(
        "сумма расходов", max_digits=15, decimal_places=2, default=0,
        help_text="Итог дополнительных расходов документа (= сумма строк-расходов).",
    )
    synced_at = models.DateTimeField("обновлено синхронизацией", auto_now=True)

    class Meta:
        verbose_name = "дополнительные расходы"
        verbose_name_plural = "Доп. расходы (на поступления)"
        ordering = ["-date", "-number"]
        indexes = [models.Index(fields=["date"])]

    def __str__(self):
        return f"{self.number} от {self.date}: {self.amount}"


class AddExpenseLine(models.Model):
    """One line of an :class:`AddExpense`. ``is_expense=True`` is a cost line
    (from the feed's ``expenses`` — e.g. «Транспортные услуги»); ``is_expense=False``
    is a goods line (from ``items``) carrying ``receipt_doc`` — the 1С presentation
    of the receipt document the cost attaches to — and ``line_sum`` as the goods'
    value used as the allocation base. The feed has no per-line price here."""

    document = models.ForeignKey(
        AddExpense, on_delete=models.CASCADE, related_name="lines",
        verbose_name="документ доп. расходов",
    )
    is_expense = models.BooleanField(
        "строка расхода", default=False,
        help_text="True — строка самого расхода (напр. доставка); "
        "False — товар поступления, на который расход распределяется.",
    )
    receipt_doc = models.CharField(
        "документ-поступление", max_length=255, blank=True, default="", db_index=True,
        help_text="Представление приходной накладной из 1С, к которой относится "
        "строка (только у товарных строк).",
    )
    # Soft join key to Receipt — parsed from receipt_doc at sync time («5886» →
    # «00НФ-005886», plus the doc's own date). NOT a FK: Receipt and AddExpense
    # full-refresh independently, and some refs are unposted («не проведён») with
    # no Receipt at all. Step ③ matches Receipt on (number, date) via these.
    receipt_number = models.CharField(
        "номер поступления", max_length=32, blank=True, default="",
        help_text="Номер приходной накладной (напр. «00НФ-005886»), восстановленный "
        "из «документ-поступление» для связи с поступлением товаров.",
    )
    receipt_date = models.DateField("дата поступления", null=True, blank=True)
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С — ключ сопоставления товара между "
        "поступлениями и доп. расходами (для расчёта себестоимости).",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)
    line_sum = models.DecimalField("сумма", max_digits=15, decimal_places=2, default=0)

    class Meta:
        verbose_name = "строка доп. расходов"
        verbose_name_plural = "строки доп. расходов"
        ordering = ["id"]
        indexes = [models.Index(fields=["receipt_number", "receipt_date"])]

    def __str__(self):
        kind = "расход" if self.is_expense else "товар"
        return f"{self.product} ({kind}): {self.line_sum}"


class StockAdjustment(models.Model):
    """An inventory-count adjustment from 1С, loaded by ``sync_stock`` — goods
    posted in («Оприходование», ``direction=in``) or written off («Списание»,
    ``direction=out``) as a result of a stock count. Both feeds (stockin /
    stockout) share one shape and land in this one table, split by ``direction``.

    The cost relevance (profit report): surplus postings add inventory at a
    value; write-offs remove it (losses). The feed gives no document total, so
    ``amount`` is the sum of the line sums. For write-offs the feed's price/sum
    are **not** stored (the sync zeroes them) — the cost of written-off goods is
    computed from the product's landed cost by ``code`` in the report — so a
    write-off's ``amount`` is always 0. ``(number, date)`` is unique in a feed
    but ``number`` alone is not, so — like the other 1С mirrors — the sync does a
    full refresh with no unique constraint.
    """

    INFLOW = "in"
    OUTFLOW = "out"
    DIRECTION_CHOICES = [(INFLOW, "Оприходование"), (OUTFLOW, "Списание")]

    direction = models.CharField(
        "вид", max_length=8, choices=DIRECTION_CHOICES, db_index=True,
        help_text="«Оприходование» (приход по инвентаризации) или «Списание».",
    )
    number = models.CharField("номер", max_length=32, db_index=True)
    date = models.DateField("дата", db_index=True)
    comment = models.TextField("комментарий", blank=True, default="")
    organization = models.CharField("организация", max_length=128, blank=True, default="")
    warehouse = models.CharField("склад", max_length=128, blank=True, default="")
    amount = models.DecimalField(
        "сумма", max_digits=15, decimal_places=2, default=0,
        help_text="Сумма строк документа (в фиде нет итога). У списания всегда 0 — "
        "стоимость списания рассчитывается по себестоимости в отчёте.",
    )
    synced_at = models.DateTimeField("обновлено синхронизацией", auto_now=True)

    class Meta:
        verbose_name = "движение по инвентаризации"
        verbose_name_plural = "Оприходование и списание (инвентаризация)"
        ordering = ["-date", "-number"]
        indexes = [models.Index(fields=["direction", "date"])]

    def __str__(self):
        return f"{self.get_direction_display()} {self.number} от {self.date}: {self.amount}"

    @property
    def is_inflow(self):
        return self.direction == self.INFLOW


class StockAdjustmentLine(models.Model):
    """One goods line of a :class:`StockAdjustment` (code/product/quantity/price/
    sum). All lines are goods — these feeds have no expense lines. For write-offs
    (``direction=out``) ``price`` and ``line_sum`` are always 0 (the feed values
    are ignored; the write-off cost is computed from the product's landed cost by
    ``code`` in the report). ``code`` ties the item to [[Receipt]] / [[AddExpense]]
    for that costing."""

    document = models.ForeignKey(
        StockAdjustment, on_delete=models.CASCADE, related_name="lines",
        verbose_name="документ",
    )
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С — ключ сопоставления товара между "
        "поступлениями и доп. расходами (для расчёта себестоимости).",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)
    price = models.DecimalField("цена", max_digits=15, decimal_places=2, default=0)
    line_sum = models.DecimalField("сумма", max_digits=15, decimal_places=2, default=0)

    class Meta:
        verbose_name = "строка инвентаризации"
        verbose_name_plural = "строки инвентаризации"
        ordering = ["id"]

    def __str__(self):
        return f"{self.product}: {self.quantity} × {self.price} = {self.line_sum}"


class Transfer(models.Model):
    """A stock movement from 1С, loaded by ``sync_transfer``. Two ``operationType``s
    share the feed: «Перемещение» (goods moved ``warehouse_from`` → ``warehouse_to``,
    inventory-neutral) and «Списание на расходы» (a write-off to expenses — goods
    leave inventory; ``warehouse_to`` is meaningless there and its cost must be
    computed from the product's landed cost by ``code``, like a stock write-off).

    Items carry only code/product/quantity — the feed has no price/sum, so there
    is no value column; any cost is computed in the report. ``(number, date)`` is
    unique in the feed but ``number`` alone is not, so the sync does a full refresh.
    """

    TRANSFER = "Перемещение"
    WRITEOFF = "Списание на расходы"

    operation_type = models.CharField(
        "вид операции", max_length=64, blank=True, default="", db_index=True,
        help_text="«Перемещение» (между складами) или «Списание на расходы».",
    )
    number = models.CharField("номер", max_length=32, db_index=True)
    date = models.DateField("дата", db_index=True)
    comment = models.TextField("комментарий", blank=True, default="")
    organization = models.CharField("организация", max_length=128, blank=True, default="")
    warehouse_from = models.CharField("склад-отправитель", max_length=128, blank=True, default="")
    warehouse_to = models.CharField(
        "склад-получатель", max_length=128, blank=True, default="",
        help_text="Для «Списание на расходы» не имеет смысла.",
    )
    synced_at = models.DateTimeField("обновлено синхронизацией", auto_now=True)

    class Meta:
        verbose_name = "перемещение / списание на расходы"
        verbose_name_plural = "Перемещения и списание на расходы"
        ordering = ["-date", "-number"]
        indexes = [models.Index(fields=["operation_type", "date"])]

    def __str__(self):
        return f"{self.operation_type} {self.number} от {self.date}"

    @property
    def is_writeoff(self):
        """True for «Списание на расходы» — a write-off whose cost we compute."""
        return self.operation_type == self.WRITEOFF


class TransferLine(models.Model):
    """One goods line of a :class:`Transfer` (code/product/quantity). No value in
    the feed; ``code`` ties the item to [[Receipt]] / [[AddExpense]] so a
    «Списание на расходы» can be costed in the report."""

    document = models.ForeignKey(
        Transfer, on_delete=models.CASCADE, related_name="lines", verbose_name="документ",
    )
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С — ключ сопоставления товара между "
        "поступлениями и доп. расходами (для расчёта себестоимости).",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)

    class Meta:
        verbose_name = "строка перемещения"
        verbose_name_plural = "строки перемещения"
        ordering = ["id"]

    def __str__(self):
        return f"{self.product}: {self.quantity}"


class ReceiptCorrection(models.Model):
    """A «Корректировка поступления» from 1С (loaded by ``sync_receiptcorr``) —
    adjusts the quantity/value of an earlier document. The corrected document is
    named by a 1С presentation string in ``corrected_doc``; it is parsed into
    ``corrected_type`` + ``corrected_number`` + ``corrected_date``. When
    ``corrected_type`` is «Приходная накладная» it is a goods receipt, joined to
    [[Receipt]] on (corrected_number, corrected_date) for the profit report (other
    corrected types — доп. расходы, or another correction — are stored but are not
    a receipt link).

    Lines (``ReceiptCorrectionLine``) carry both the new and the before-change
    quantity/sum; the correction's effect is the delta (usually a decrease — e.g.
    goods returned as defective). ``amount`` is the new total, ``amount_delta`` the
    net change. Items are split into goods and service lines by ``is_expense``.
    ``(number, date)`` is unique in the feed but ``number`` alone is not → full
    refresh, no unique constraint.
    """

    CORRECTED_RECEIPT = "Приходная накладная"

    operation_type = models.CharField(
        "вид операции", max_length=64, blank=True, default="", db_index=True,
        help_text="Напр. «Корректировка по согласованию сторон».",
    )
    number = models.CharField("номер", max_length=32, db_index=True)
    date = models.DateField("дата", db_index=True)
    counterparty = models.CharField("контрагент", max_length=255, blank=True, default="")
    comment = models.TextField("комментарий", blank=True, default="")
    organization = models.CharField("организация", max_length=128, blank=True, default="")
    warehouse = models.CharField("склад", max_length=128, blank=True, default="")
    corrected_doc = models.CharField(
        "исправляемый документ", max_length=255, blank=True, default="",
        help_text="Представление исправляемого документа из 1С (как в поле correctedDoc).",
    )
    corrected_type = models.CharField(
        "вид исправляемого документа", max_length=128, blank=True, default="", db_index=True,
        help_text="«Приходная накладная», «Дополнительные расходы» или «Корректировка поступления».",
    )
    corrected_number = models.CharField(
        "номер исправляемого документа", max_length=32, blank=True, default="",
        help_text="Номер исправляемого документа (напр. «00НФ-005855»), для связи с поступлением.",
    )
    corrected_date = models.DateField("дата исправляемого документа", null=True, blank=True)
    amount = models.DecimalField(
        "сумма (после)", max_digits=15, decimal_places=2, default=0,
        help_text="Сумма строк после корректировки.",
    )
    amount_delta = models.DecimalField(
        "изменение суммы", max_digits=15, decimal_places=2, default=0,
        help_text="Итоговое изменение суммы (после − до); обычно отрицательное.",
    )
    synced_at = models.DateTimeField("обновлено синхронизацией", auto_now=True)

    class Meta:
        verbose_name = "корректировка поступления"
        verbose_name_plural = "Корректировки поступлений"
        ordering = ["-date", "-number"]
        indexes = [models.Index(fields=["corrected_number", "corrected_date"])]

    def __str__(self):
        return f"{self.number} от {self.date} → {self.corrected_doc}"

    @property
    def corrects_receipt(self):
        """True when the corrected document is a goods receipt (Приходная накладная)."""
        return self.corrected_type == self.CORRECTED_RECEIPT


class ReceiptCorrectionLine(models.Model):
    """One line of a :class:`ReceiptCorrection` — a goods line (``is_expense=False``)
    or a service/expense line (``is_expense=True``). Stores the value both after
    (``quantity``/``line_sum``) and before (``quantity_before``/``sum_before``) the
    correction; ``code`` ties the item to [[Receipt]] / [[AddExpense]] for costing."""

    document = models.ForeignKey(
        ReceiptCorrection, on_delete=models.CASCADE, related_name="lines",
        verbose_name="корректировка",
    )
    is_expense = models.BooleanField(
        "доп. расход", default=False,
        help_text="Строка дополнительных расходов/услуг, а не товар.",
    )
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С — ключ сопоставления товара между "
        "поступлениями и доп. расходами (для расчёта себестоимости).",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    warehouse = models.CharField("склад", max_length=128, blank=True, default="")
    quantity = models.DecimalField("количество (после)", max_digits=15, decimal_places=3, default=0)
    quantity_before = models.DecimalField("количество (до)", max_digits=15, decimal_places=3, default=0)
    line_sum = models.DecimalField("сумма (после)", max_digits=15, decimal_places=2, default=0)
    sum_before = models.DecimalField("сумма (до)", max_digits=15, decimal_places=2, default=0)

    class Meta:
        verbose_name = "строка корректировки"
        verbose_name_plural = "строки корректировки"
        ordering = ["id"]

    @property
    def quantity_delta(self):
        return self.quantity - self.quantity_before

    @property
    def sum_delta(self):
        return self.line_sum - self.sum_before

    def __str__(self):
        return f"{self.product}: {self.quantity_before} → {self.quantity}"


class Sale(models.Model):
    """A sales document from 1С (loaded by ``sync_sales``) — the revenue side of
    the profit report. ``operation_type`` distinguishes a direct sale
    («Продажа покупателю») from a consignment hand-off («Передача на комиссию» —
    goods sent to a commission agent such as OZON, NOT yet final-sale revenue) and
    a commission buyout («Выкуп комиссионером»); WHICH types count as revenue is a
    report decision, so all are stored. Lines carry code/quantity/sum (revenue) by
    warehouse. This is a large feed (~196k docs / ~700k lines), so ``sync_sales``
    can refresh just a date window. ``(number, date)`` is unique but ``number``
    alone is not → full/windowed refresh, no unique constraint.
    """

    SALE = "Продажа покупателю"
    COMMISSION = "Передача на комиссию"
    BUYOUT = "Выкуп комиссионером"

    number = models.CharField("номер", max_length=32, db_index=True)
    date = models.DateField("дата", db_index=True)
    operation_type = models.CharField(
        "вид операции", max_length=32, blank=True, default="", db_index=True,
        help_text="«Продажа покупателю», «Передача на комиссию», «Выкуп комиссионером» и т.п.",
    )
    price_type = models.CharField(
        "тип цены", max_length=64, blank=True, default="", db_index=True,
        help_text="Вид цены из 1С (напр. «крупный ОПТ», «OZON», «Газпром»).",
    )
    counterparty = models.CharField("контрагент", max_length=255, blank=True, default="")
    consignee = models.CharField("грузополучатель", max_length=255, blank=True, default="")
    comment = models.TextField("комментарий", blank=True, default="")
    organization = models.CharField("организация", max_length=128, blank=True, default="")
    warehouse = models.CharField("склад", max_length=128, blank=True, default="")
    amount = models.DecimalField(
        "сумма", max_digits=15, decimal_places=2, default=0,
        help_text="Сумма строк документа (выручка).",
    )
    synced_at = models.DateTimeField("обновлено синхронизацией", auto_now=True)

    class Meta:
        verbose_name = "продажа"
        verbose_name_plural = "Продажи (выручка)"
        ordering = ["-date", "-number"]
        indexes = [
            models.Index(fields=["operation_type", "date"]),
            models.Index(fields=["price_type"]),
        ]

    def __str__(self):
        return f"{self.number} от {self.date}: {self.amount}"

    @property
    def is_sale(self):
        """True for a direct «Продажа покупателю» (the obvious revenue type)."""
        return self.operation_type == self.SALE


class SaleLine(models.Model):
    """One line of a :class:`Sale`: code/product/quantity/sum (revenue) at a
    warehouse. ``code`` ties the item to the cost side ([[Receipt]] etc.) so the
    profit report can match revenue to COGS per product."""

    document = models.ForeignKey(
        Sale, on_delete=models.CASCADE, related_name="lines", verbose_name="продажа",
    )
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С — ключ сопоставления товара с себестоимостью.",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    warehouse = models.CharField("склад", max_length=128, blank=True, default="")
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)
    line_sum = models.DecimalField("сумма", max_digits=15, decimal_places=2, default=0)

    class Meta:
        verbose_name = "строка продажи"
        verbose_name_plural = "строки продажи"
        ordering = ["id"]

    def __str__(self):
        return f"{self.product}: {self.quantity} = {self.line_sum}"


class SalesCorrection(models.Model):
    """A «Корректировка реализации» from 1С (loaded by ``sync_salescorr``) — adjusts
    the quantity/value of an earlier sale. The corrected document is named by a 1С
    presentation string in ``corrected_doc``; it is parsed into ``corrected_type`` +
    ``corrected_number`` + ``corrected_date``. When ``corrected_type`` is «Расходная
    накладная» (the УНФ sales document) it is joined to [[Sale]] on
    (corrected_number, corrected_date) — the «00НФ-…» series, reconstructed with the
    shared [[receipt_ref]] parser, exactly as receipts are. A few corrections instead
    correct a prior «Корректировка реализации»; those are stored but are not a sale link.

    Lines (``SalesCorrectionLine``) carry both the new and the before-change
    quantity/sum; the correction's effect is the delta (usually a decrease — e.g. a
    customer return or a repricing). ``amount`` is the new total, ``amount_delta`` the
    net change. Unlike a receipt correction the feed has goods lines only (no service
    lines). ``(number, date)`` is unique in the feed but ``number`` alone is not → full
    refresh, no unique constraint. Mirrors [[ReceiptCorrection]] on the revenue side.
    """

    CORRECTED_SALE = "Расходная накладная"

    operation_type = models.CharField(
        "вид операции", max_length=64, blank=True, default="", db_index=True,
        help_text="Напр. «Корректировка по согласованию сторон» или «Исправление в первичных документах».",
    )
    number = models.CharField("номер", max_length=32, db_index=True)
    date = models.DateField("дата", db_index=True)
    counterparty = models.CharField("контрагент", max_length=255, blank=True, default="")
    comment = models.TextField("комментарий", blank=True, default="")
    organization = models.CharField("организация", max_length=128, blank=True, default="")
    warehouse = models.CharField("склад", max_length=128, blank=True, default="")
    corrected_doc = models.CharField(
        "исправляемый документ", max_length=255, blank=True, default="",
        help_text="Представление исправляемого документа из 1С (как в поле correctedDoc).",
    )
    corrected_type = models.CharField(
        "вид исправляемого документа", max_length=128, blank=True, default="", db_index=True,
        help_text="«Расходная накладная» (реализация) или «Корректировка реализации».",
    )
    corrected_number = models.CharField(
        "номер исправляемого документа", max_length=32, blank=True, default="",
        help_text="Номер исправляемого документа (напр. «00НФ-109054»), для связи с реализацией.",
    )
    corrected_date = models.DateField("дата исправляемого документа", null=True, blank=True)
    amount = models.DecimalField(
        "сумма (после)", max_digits=15, decimal_places=2, default=0,
        help_text="Сумма строк после корректировки.",
    )
    amount_delta = models.DecimalField(
        "изменение суммы", max_digits=15, decimal_places=2, default=0,
        help_text="Итоговое изменение суммы (после − до); обычно отрицательное.",
    )
    synced_at = models.DateTimeField("обновлено синхронизацией", auto_now=True)

    class Meta:
        verbose_name = "корректировка реализации"
        verbose_name_plural = "Корректировки реализации"
        ordering = ["-date", "-number"]
        indexes = [models.Index(fields=["corrected_number", "corrected_date"])]

    def __str__(self):
        return f"{self.number} от {self.date} → {self.corrected_doc}"

    @property
    def corrects_sale(self):
        """True when the corrected document is a sale («Расходная накладная»)."""
        return self.corrected_type == self.CORRECTED_SALE


class SalesCorrectionLine(models.Model):
    """One goods line of a :class:`SalesCorrection`. Stores the value both after
    (``quantity``/``line_sum``) and before (``quantity_before``/``sum_before``) the
    correction; ``code`` ties the item to [[Sale]] (and the cost side) by product."""

    document = models.ForeignKey(
        SalesCorrection, on_delete=models.CASCADE, related_name="lines",
        verbose_name="корректировка",
    )
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С — ключ сопоставления товара.",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    warehouse = models.CharField("склад", max_length=128, blank=True, default="")
    quantity = models.DecimalField("количество (после)", max_digits=15, decimal_places=3, default=0)
    quantity_before = models.DecimalField("количество (до)", max_digits=15, decimal_places=3, default=0)
    line_sum = models.DecimalField("сумма (после)", max_digits=15, decimal_places=2, default=0)
    sum_before = models.DecimalField("сумма (до)", max_digits=15, decimal_places=2, default=0)

    class Meta:
        verbose_name = "строка корректировки реализации"
        verbose_name_plural = "строки корректировки реализации"
        ordering = ["id"]

    @property
    def quantity_delta(self):
        return self.quantity - self.quantity_before

    @property
    def sum_delta(self):
        return self.line_sum - self.sum_before

    def __str__(self):
        return f"{self.product}: {self.quantity_before} → {self.quantity}"


class CommissionReport(models.Model):
    """«Отчёт комиссионера» from 1С (loaded by ``sync_commissionreport``) — the
    commission agent's (OZON/WB) report of what it actually sold to end customers,
    at the real sale price. This is the revenue event for consigned goods: a
    «Передача на комиссию» hand-off is only a stock move (goods stay economically
    ours), so the profit report recognizes the sale here, not at the hand-off.
    ``items`` are the sold lines; a report may also carry ``returns`` (customer
    returns, folded in as negative quantity by ``sync_commissionreport``). Like
    [[Sale]], ``(number, date)`` is unique but ``number`` alone is not → full
    refresh, no unique constraint. See [[profit-report]]."""

    SALE_RETURN = "Продажа и возврат"

    number = models.CharField("номер", max_length=32, db_index=True)
    date = models.DateField("дата", db_index=True)
    operation_type = models.CharField(
        "вид операции", max_length=32, blank=True, default="", db_index=True,
        help_text="Напр. «Продажа и возврат».",
    )
    counterparty = models.CharField("контрагент (комиссионер)", max_length=255, blank=True, default="")
    comment = models.TextField("комментарий", blank=True, default="")
    organization = models.CharField("организация", max_length=128, blank=True, default="")
    amount = models.DecimalField(
        "сумма", max_digits=15, decimal_places=2, default=0,
        help_text="Сумма строк документа (выручка нетто после возвратов).",
    )
    synced_at = models.DateTimeField("обновлено синхронизацией", auto_now=True)

    class Meta:
        verbose_name = "отчёт комиссионера"
        verbose_name_plural = "Отчёты комиссионера (выручка)"
        ordering = ["-date", "-number"]
        indexes = [
            models.Index(fields=["operation_type", "date"]),
        ]

    def __str__(self):
        return f"{self.number} от {self.date}: {self.amount}"


class CommissionReportLine(models.Model):
    """One goods line of a :class:`CommissionReport`: code/product/quantity/sum
    (revenue) as sold by the agent. A customer return folded in from the report's
    ``returns`` carries a negative ``quantity``/``line_sum``. ``code`` ties the item
    to the cost side so the profit report matches the agent's revenue to FIFO COGS."""

    document = models.ForeignKey(
        CommissionReport, on_delete=models.CASCADE, related_name="lines",
        verbose_name="отчёт комиссионера",
    )
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С — ключ сопоставления товара с себестоимостью.",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)
    line_sum = models.DecimalField("сумма", max_digits=15, decimal_places=2, default=0)

    class Meta:
        verbose_name = "строка отчёта комиссионера"
        verbose_name_plural = "строки отчёта комиссионера"
        ordering = ["id"]

    def __str__(self):
        return f"{self.product}: {self.quantity} = {self.line_sum}"


class OpeningBalance(models.Model):
    """«Ввод начальных остатков» from 1С (loaded by ``sync_openingbalance``) — the
    initial product stock at the data start. Dated 2024-10-31 (the day before the
    receipts/sales history begins), it seeds the **opening FIFO lots** of the profit
    report so early sales are costed from real opening stock instead of being flagged
    as shortfall. One document per organization; the stock lives on the lines.

    Each :class:`OpeningBalanceLine` carries a quantity and its total value (``line_sum``)
    by ``code`` and warehouse — there is no unit price, so a lot's unit cost is
    ``line_sum / quantity`` (as with receipts). ``(number, date)`` is unique but
    ``number`` alone is not → full refresh, no unique constraint.
    """

    number = models.CharField("номер", max_length=32, db_index=True)
    date = models.DateField("дата", db_index=True)
    business_operation = models.CharField(
        "хозяйственная операция", max_length=128, blank=True, default="",
        help_text="«Ввод начальных остатков».",
    )
    organization = models.CharField("организация", max_length=128, blank=True, default="")
    amount = models.DecimalField(
        "сумма (стоимость остатков)", max_digits=18, decimal_places=2, default=0,
        help_text="Итоговая стоимость начальных остатков документа (= сумма строк).",
    )
    synced_at = models.DateTimeField("обновлено синхронизацией", auto_now=True)

    class Meta:
        verbose_name = "ввод начальных остатков"
        verbose_name_plural = "Начальные остатки (ввод)"
        ordering = ["-date", "-number"]
        indexes = [models.Index(fields=["date"])]

    def __str__(self):
        return f"{self.number} от {self.date}: {self.amount}"


class OpeningBalanceLine(models.Model):
    """One line of an :class:`OpeningBalance`: opening stock of a product by
    warehouse — ``quantity`` at a total value ``line_sum`` (unit cost =
    ``line_sum / quantity``). ``code`` ties the item to the cost/revenue feeds so it
    becomes the earliest FIFO lot for that product."""

    document = models.ForeignKey(
        OpeningBalance, on_delete=models.CASCADE, related_name="lines",
        verbose_name="документ",
    )
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С — ключ сопоставления товара с себестоимостью.",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    warehouse = models.CharField("склад", max_length=128, blank=True, default="")
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)
    line_sum = models.DecimalField(
        "сумма (стоимость)", max_digits=18, decimal_places=2, default=0,
        help_text="Стоимость остатка (итого по строке); себестоимость единицы = сумма / количество.",
    )

    class Meta:
        verbose_name = "строка начальных остатков"
        verbose_name_plural = "строки начальных остатков"
        ordering = ["id"]

    def __str__(self):
        return f"{self.product}: {self.quantity} = {self.line_sum}"


class Kitting(models.Model):
    """A stock-kitting document «Комплектация запасов» from 1С (``sync_kitting``).
    Two ``operationType``s share the feed: «Сборка» (assembly — the ``items``
    components are consumed to build ``kit_quantity`` of the result product
    ``kit_code``/``kit_product``) and «Разборка» (disassembly — the result product
    is consumed and the ``items`` come back). The document level holds the KIT
    (result) product; ``items`` (:class:`KittingLine`) are the components.

    The feed carries only code/product/quantity (no price/sum, like transfers), so
    the assembled kit's cost = the FIFO cost of the consumed components, computed in
    the report (and the reverse for a disassembly). This matters for correct COGS:
    kits are sold but never purchased (built here), and the components must leave
    stock when consumed. ``(number, date)`` is unique in the feed but ``number``
    alone is not, so the sync does a full refresh.
    """

    ASSEMBLY = "Сборка"
    DISASSEMBLY = "Разборка"

    operation_type = models.CharField(
        "вид операции", max_length=64, blank=True, default="", db_index=True,
        help_text="«Сборка» (комплектация) или «Разборка» (разкомплектация).",
    )
    number = models.CharField("номер", max_length=32, db_index=True)
    date = models.DateField("дата", db_index=True)
    comment = models.TextField("комментарий", blank=True, default="")
    organization = models.CharField("организация", max_length=128, blank=True, default="")
    warehouse = models.CharField("склад", max_length=128, blank=True, default="")
    kit_code = models.CharField(
        "код комплекта", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры собираемого/разбираемого комплекта (результат).",
    )
    kit_product = models.CharField("комплект (номенклатура)", max_length=255, blank=True, default="")
    kit_quantity = models.DecimalField("количество комплекта", max_digits=15, decimal_places=3, default=0)
    synced_at = models.DateTimeField("обновлено синхронизацией", auto_now=True)

    class Meta:
        verbose_name = "комплектация запасов"
        verbose_name_plural = "Комплектация запасов"
        ordering = ["-date", "-number"]
        indexes = [
            models.Index(fields=["operation_type", "date"]),
            models.Index(fields=["kit_code", "date"]),
        ]

    def __str__(self):
        return f"{self.operation_type} {self.number} от {self.date}"

    @property
    def is_assembly(self):
        """True for «Сборка» — components consumed, kit produced (reverse for «Разборка»)."""
        return self.operation_type == self.ASSEMBLY


class KittingLine(models.Model):
    """One component line of a :class:`Kitting` document (code/product/quantity +
    warehouse). No value in the feed; ``code`` ties the component to its FIFO lots
    so an assembly can be costed from its components (and a disassembly valued back)."""

    document = models.ForeignKey(
        Kitting, on_delete=models.CASCADE, related_name="lines", verbose_name="документ",
    )
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры компонента.",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    warehouse = models.CharField("склад", max_length=128, blank=True, default="")
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)

    class Meta:
        verbose_name = "строка комплектации"
        verbose_name_plural = "строки комплектации"
        ordering = ["id"]

    def __str__(self):
        return f"{self.product}: {self.quantity}"


class KittingLotCost(models.Model):
    """A FIFO lot produced by a kitting document with the cost the ``compute_cogs``
    replay assigned it — the assembled kit for «Сборка», each returned component for
    «Разборка». Materialized on every ``compute_cogs`` run (full refresh) so the
    per-product cost-audit can replay a single ``code`` using these lots, without
    re-running the whole kitting chain (a kit's cost depends on its components). One
    row per produced ``code`` per document; the consumption side is read straight
    from [[Kitting]] / its lines."""

    code = models.CharField("код (результат)", max_length=32, db_index=True)
    number = models.CharField("номер документа", max_length=32, blank=True, default="")
    date = models.DateField("дата", db_index=True)
    is_assembly = models.BooleanField("сборка", default=True)
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)
    cost = models.DecimalField("себестоимость", max_digits=18, decimal_places=2, default=0)
    computed_at = models.DateTimeField("рассчитано")

    class Meta:
        verbose_name = "себестоимость комплектации"
        verbose_name_plural = "Себестоимость комплектации"
        ordering = ["date", "number", "code"]
        indexes = [models.Index(fields=["code", "date"])]

    def __str__(self):
        return f"{self.code}: {self.quantity} = {self.cost} ({self.number})"


class ProfitEntry(models.Model):
    """One costed sale line — the materialized profit report, produced by the
    ``compute_cogs`` command (the FIFO engine in :mod:`reports.costing`).

    Denormalized on purpose (no FK): every dimension the report groups by — product
    (``code``/``product``), customer (``counterparty``), month (from ``sale_date``),
    organization, warehouse — lives on the row, so the admin report and the xlsx
    export are a single fast ``GROUP BY`` with no joins. The whole table is rebuilt
    on each ``compute_cogs`` run (delete-all + bulk_create), like the 1С mirrors
    full-refresh.

    Scope / caveats:

    * Revenue sales are direct «Продажа покупателю» AND consignment hand-offs «Передача
      на комиссию» (OZON/WB), the latter booked at the transfer/retail sum when goods
      ship to the agent (gross of the marketplace commission, so revenue/margin on those
      rows is the intended retail, not the finally-realized, amount; price_type «OZON»
      isolates them). «Выкуп комиссионером» is excluded (would double-count). Commission
      returns «Возврат от комиссионера» re-enter stock at average landed cost.
    * ``cogs`` is the FIFO landed cost of ``costed_qty`` only. When ``shortfall_qty``
      > 0 the product ran out of FIFO lots (stock received before the opening-balance
      start), so ``cogs`` is understated and ``profit`` overstated for those units —
      this goes to zero once the initial-stock feed is loaded.
    """

    sale_number = models.CharField("номер продажи", max_length=32, db_index=True)
    sale_date = models.DateField("дата продажи", db_index=True)
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С.",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    counterparty = models.CharField(
        "контрагент (покупатель)", max_length=255, blank=True, default="", db_index=True,
    )
    organization = models.CharField(
        "организация", max_length=128, blank=True, default="", db_index=True,
    )
    warehouse = models.CharField(
        "склад", max_length=128, blank=True, default="", db_index=True,
    )
    price_type = models.CharField("тип цены", max_length=64, blank=True, default="")
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)
    revenue = models.DecimalField(
        "выручка", max_digits=15, decimal_places=2, default=0,
        help_text="Сумма строки продажи (из 1С).",
    )
    cogs = models.DecimalField(
        "себестоимость (FIFO)", max_digits=15, decimal_places=2, default=0,
        help_text="Себестоимость проданного по FIFO (с учётом доставки и корректировок). "
        "Относится только к «списанному» количеству (costed_qty).",
    )
    costed_qty = models.DecimalField(
        "количество с себестоимостью", max_digits=15, decimal_places=3, default=0,
        help_text="Количество, для которого нашлась партия (FIFO).",
    )
    shortfall_qty = models.DecimalField(
        "количество без себестоимости", max_digits=15, decimal_places=3, default=0,
        help_text="Количество без партии FIFO (товар поступил до начального остатка). "
        "Пока > 0 — себестоимость и прибыль по этим единицам занижены/завышены.",
    )
    profit = models.DecimalField(
        "прибыль", max_digits=15, decimal_places=2, default=0,
        help_text="Выручка − себестоимость (FIFO). Завышена на строках с shortfall_qty > 0.",
    )
    computed_at = models.DateTimeField("рассчитано", db_index=True)

    class Meta:
        verbose_name = "строка прибыли"
        verbose_name_plural = "Прибыль (отчёт, FIFO)"
        ordering = ["-sale_date", "sale_number", "id"]
        indexes = [
            models.Index(fields=["sale_date", "code"]),
            models.Index(fields=["counterparty", "sale_date"]),
            models.Index(fields=["organization", "sale_date"]),
            models.Index(fields=["warehouse", "sale_date"]),
        ]


class ProfitProductYear(models.Model):
    """Pre-aggregated profit per product per year — the fast source for the profit
    report's product search and its all-products / by-year overview.

    Built by ``compute_cogs`` in the same run that rebuilds :class:`ProfitEntry` (an
    in-memory rollup of those rows), delete-all + bulk_create. One row per (``code``,
    ``year``), so it is tiny next to the per-sale-line ``ProfitEntry``: the product
    name→code lookup and the «по товарам» / «по годам» views scan a few thousand rows
    instead of the whole sales table. Finer views — by month, customer, organization
    or warehouse, or a day-level date range — still read ``ProfitEntry``.
    """

    code = models.CharField("код номенклатуры", max_length=32, db_index=True)
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    year = models.PositiveIntegerField("год", db_index=True)
    quantity = models.DecimalField("количество", max_digits=18, decimal_places=3, default=0)
    revenue = models.DecimalField("выручка", max_digits=18, decimal_places=2, default=0)
    cogs = models.DecimalField("себестоимость (FIFO)", max_digits=18, decimal_places=2, default=0)
    shortfall_qty = models.DecimalField(
        "количество без себестоимости", max_digits=18, decimal_places=3, default=0,
    )
    profit = models.DecimalField("прибыль", max_digits=18, decimal_places=2, default=0)
    lines = models.PositiveIntegerField("строк продаж", default=0)
    computed_at = models.DateTimeField("рассчитано", db_index=True)

    class Meta:
        verbose_name = "прибыль по товару за год"
        verbose_name_plural = "Прибыль по товарам за год"
        ordering = ["-year", "-revenue"]
        constraints = [
            models.UniqueConstraint(fields=["code", "year"], name="uniq_profit_code_year"),
        ]

    def __str__(self):
        return f"{self.code} {self.year}: {self.revenue} − {self.cogs} = {self.profit}"


class AvgProfitEntry(models.Model):
    """One costed sale line of the **average-cost** profit report, produced by the
    ``compute_avg_cogs`` command (the moving weighted-average engine
    :func:`reports.costing.run_average`). Identical in shape to :class:`ProfitEntry` — same
    denormalized dimensions, same full-refresh rebuild — but ``cogs`` is the moving
    (perpetual) weighted-average cost of the sold units rather than FIFO. The two reports
    share the movement assembly (:mod:`reports.cogs_assembly`) and the rendering
    (:mod:`reports.profit_report`), so they differ only by the costing rule. See
    [[profit-report]]."""

    sale_number = models.CharField("номер продажи", max_length=32, db_index=True)
    sale_date = models.DateField("дата продажи", db_index=True)
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С.",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    counterparty = models.CharField(
        "контрагент (покупатель)", max_length=255, blank=True, default="", db_index=True,
    )
    organization = models.CharField(
        "организация", max_length=128, blank=True, default="", db_index=True,
    )
    warehouse = models.CharField(
        "склад", max_length=128, blank=True, default="", db_index=True,
    )
    price_type = models.CharField("тип цены", max_length=64, blank=True, default="")
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)
    revenue = models.DecimalField(
        "выручка", max_digits=15, decimal_places=2, default=0,
        help_text="Сумма строки продажи (из 1С).",
    )
    cogs = models.DecimalField(
        "себестоимость (средняя)", max_digits=15, decimal_places=2, default=0,
        help_text="Себестоимость проданного по средней скользящей (с учётом доставки и "
        "корректировок). Относится только к «списанному» количеству (costed_qty).",
    )
    costed_qty = models.DecimalField(
        "количество с себестоимостью", max_digits=15, decimal_places=3, default=0,
        help_text="Количество, для которого на складе был остаток.",
    )
    shortfall_qty = models.DecimalField(
        "количество без себестоимости", max_digits=15, decimal_places=3, default=0,
        help_text="Количество без складского остатка (товар поступил до начального остатка). "
        "Пока > 0 — себестоимость и прибыль по этим единицам занижены/завышены.",
    )
    profit = models.DecimalField(
        "прибыль", max_digits=15, decimal_places=2, default=0,
        help_text="Выручка − себестоимость (средняя). Завышена на строках с shortfall_qty > 0.",
    )
    computed_at = models.DateTimeField("рассчитано", db_index=True)

    class Meta:
        verbose_name = "строка прибыли (средняя)"
        verbose_name_plural = "Прибыль (отчёт, средняя себестоимость)"
        ordering = ["-sale_date", "sale_number", "id"]
        indexes = [
            models.Index(fields=["sale_date", "code"]),
            models.Index(fields=["counterparty", "sale_date"]),
            models.Index(fields=["organization", "sale_date"]),
            models.Index(fields=["warehouse", "sale_date"]),
        ]


class AvgProfitProductYear(models.Model):
    """Pre-aggregated average-cost profit per product per year — the fast source for the
    average-cost report's product search and all-products / by-year overview. Built by
    ``compute_avg_cogs`` in the same run that rebuilds :class:`AvgProfitEntry` (an in-memory
    rollup), delete-all + bulk_create. The average-cost twin of :class:`ProfitProductYear`."""

    code = models.CharField("код номенклатуры", max_length=32, db_index=True)
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    year = models.PositiveIntegerField("год", db_index=True)
    quantity = models.DecimalField("количество", max_digits=18, decimal_places=3, default=0)
    revenue = models.DecimalField("выручка", max_digits=18, decimal_places=2, default=0)
    cogs = models.DecimalField("себестоимость (средняя)", max_digits=18, decimal_places=2, default=0)
    shortfall_qty = models.DecimalField(
        "количество без себестоимости", max_digits=18, decimal_places=3, default=0,
    )
    profit = models.DecimalField("прибыль", max_digits=18, decimal_places=2, default=0)
    lines = models.PositiveIntegerField("строк продаж", default=0)
    computed_at = models.DateTimeField("рассчитано", db_index=True)

    class Meta:
        verbose_name = "прибыль по товару за год (средняя)"
        verbose_name_plural = "Прибыль по товарам за год (средняя)"
        ordering = ["-year", "-revenue"]
        constraints = [
            models.UniqueConstraint(fields=["code", "year"], name="uniq_avgprofit_code_year"),
        ]

    def __str__(self):
        return f"{self.code} {self.year}: {self.revenue} − {self.cogs} = {self.profit}"


class InventoryMovement(models.Model):
    """One costed inventory movement — the materialized inventory movement report,
    produced by ``compute_cogs`` in the same FIFO replay that rebuilds
    :class:`ProfitEntry`. Covers the three 1С documents that change on-hand stock
    outside purchases and sales:

    * ``POSTING`` — «Оприходование» (inventory-count surplus, ``StockAdjustment``
      ``direction=in``). Valued directly by the 1С feed (``value`` = Σ line sums).
    * ``WRITEOFF_STOCK`` — «Списание» (inventory-count write-off, ``StockAdjustment``
      ``direction=out``). ``value`` is the FIFO landed cost the replay drew.
    * ``WRITEOFF_EXPENSE`` — «Списание на расходы» (``Transfer`` of that operation
      type). ``value`` is the FIFO landed cost the replay drew.

    Plain «Перемещение» (warehouse→warehouse) is cost-neutral and NOT recorded here.
    One row per (``movement_type``, ``number``, ``date``, ``code``); denormalized (no
    FK) so the report is a single fast ``GROUP BY``. The whole table is rebuilt on each
    ``compute_cogs`` run (delete-all + bulk_create), like :class:`ProfitEntry`.

    ``shortfall_qty`` (write-offs only) is the quantity that had no FIFO lot — its
    cost is missing from ``value`` (goods written off before the opening-balance
    start), surfaced the same way the profit report surfaces «продажи без
    себестоимости»; it goes to zero once initial stock is loaded.

    ``prior_year_loss`` flags a write-off whose document ``comment`` marks it as a
    loss from previous years («убытки прошлых лет» — matched by
    :func:`reports.inventory_report.is_prior_year_loss`). The report pulls these into
    a separate «Убытки прошлых лет» category (across both write-off kinds), out of the
    ordinary «Списание» / «Списание на расходы» figures, so current-period losses stay
    clean. Always ``False`` for postings.
    """

    POSTING = "posting"
    WRITEOFF_STOCK = "writeoff_stock"
    WRITEOFF_EXPENSE = "writeoff_expense"
    TYPE_CHOICES = [
        (POSTING, "Оприходование"),
        (WRITEOFF_STOCK, "Списание"),
        (WRITEOFF_EXPENSE, "Списание на расходы"),
    ]

    movement_type = models.CharField(
        "вид движения", max_length=20, choices=TYPE_CHOICES, db_index=True,
    )
    number = models.CharField("номер", max_length=32, blank=True, default="", db_index=True)
    date = models.DateField("дата", db_index=True)
    code = models.CharField(
        "код номенклатуры", max_length=32, blank=True, default="", db_index=True,
        help_text="Код номенклатуры из 1С.",
    )
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    warehouse = models.CharField(
        "склад", max_length=128, blank=True, default="", db_index=True,
    )
    organization = models.CharField(
        "организация", max_length=128, blank=True, default="", db_index=True,
    )
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)
    value = models.DecimalField(
        "сумма (руб.)", max_digits=15, decimal_places=2, default=0,
        help_text="Для оприходования — сумма из 1С; для списаний — себестоимость по FIFO.",
    )
    shortfall_qty = models.DecimalField(
        "количество без себестоимости", max_digits=15, decimal_places=3, default=0,
        help_text="Только для списаний: количество без партии FIFO (себестоимость не учтена).",
    )
    comment = models.TextField(
        "комментарий", blank=True, default="",
        help_text="Комментарий документа 1С (по нему определяются «убытки прошлых лет»).",
    )
    prior_year_loss = models.BooleanField(
        "убытки прошлых лет", default=False, db_index=True,
        help_text="Списание, в комментарии которого указаны «убытки прошлых лет» "
        "(вынесено в отдельную категорию отчёта, вне обычных списаний).",
    )
    computed_at = models.DateTimeField("рассчитано", db_index=True)

    class Meta:
        verbose_name = "движение запасов"
        verbose_name_plural = "Движение запасов (отчёт, FIFO)"
        ordering = ["-date", "movement_type", "number", "id"]
        indexes = [
            models.Index(fields=["movement_type", "date"]),
            models.Index(fields=["date", "code"]),
            models.Index(fields=["organization", "date"]),
            models.Index(fields=["warehouse", "date"]),
            models.Index(fields=["prior_year_loss", "date"]),
        ]

    def __str__(self):
        return f"{self.get_movement_type_display()} {self.number} {self.code}: {self.quantity} / {self.value}"


class ExtraCostInCogs(models.Model):
    """«Дополнительные расходы» embedded in the cost of goods sold, per calendar month —
    a standalone materialized report produced by ``compute_cogs`` in the same FIFO
    replay that rebuilds :class:`ProfitEntry` (it does not alter any other report).

    ``extra_cogs`` is the add-on portion of that month's COGS: a receipt lot's landed
    cost beyond the base goods value — the receipt's own expense lines
    (``ReceiptLine.is_expense``) **plus** «Дополнительные расходы» documents
    (:class:`AddExpense`), both already isolated per lot in
    :mod:`reports.cogs_assembly`. The FIFO engine carries that component through every
    draw (and through kitting), so a sale recognizes its add-on cost in the **month of
    sale**. ``cogs`` is the whole FIFO COGS for the month, kept so the report can show
    the add-on share.

    One row per (``year``, ``month``); the table is rebuilt on each ``compute_cogs``
    run (delete-all + bulk_create), like the other materialized reports.
    """

    year = models.PositiveIntegerField("год", db_index=True)
    month = models.PositiveSmallIntegerField("месяц")
    extra_cogs = models.DecimalField(
        "доп. расходы в себестоимости", max_digits=18, decimal_places=2, default=0,
        help_text="Доп. расходы (доп. расходы по поступлениям + строки расходов в "
        "приходных накладных) в себестоимости проданного за месяц.",
    )
    cogs = models.DecimalField(
        "себестоимость продаж (FIFO)", max_digits=18, decimal_places=2, default=0,
        help_text="Вся себестоимость проданного за месяц (для доли доп. расходов).",
    )
    computed_at = models.DateTimeField("рассчитано", db_index=True)

    class Meta:
        verbose_name = "доп. расходы в себестоимости за месяц"
        verbose_name_plural = "Доп. расходы в себестоимости (по месяцам)"
        ordering = ["-year", "-month"]
        constraints = [
            models.UniqueConstraint(fields=["year", "month"], name="uniq_extracost_year_month"),
        ]

    def __str__(self):
        return f"{self.year}-{self.month:02d}: {self.extra_cogs} из {self.cogs}"


class OzonReport(models.Model):
    """One uploaded Ozon «Отчёт по начислениям» (accruals ledger) file, covering a
    period. The raw rows hang off :class:`OzonAccrual`; the per-product profit is
    materialized into :class:`OzonSaleProfit`. Re-uploading the same period replaces
    it (``unique_together`` + delete-and-recreate), so there is one report per period.
    This is a standalone marketplace-economics report — it does not feed or change the
    1С-based reports; it only reuses the FIFO engine read-only to value COGS."""

    period_from = models.DateField("период с")
    period_to = models.DateField("период по")
    filename = models.CharField("файл", max_length=255, blank=True, default="")
    row_count = models.PositiveIntegerField("строк в файле", default=0)
    uploaded_at = models.DateTimeField("загружено", auto_now_add=True)

    class Meta:
        verbose_name = "отчёт Ozon (начисления)"
        verbose_name_plural = "Отчёты Ozon (начисления)"
        ordering = ["-period_to", "-period_from"]
        constraints = [
            models.UniqueConstraint(fields=["period_from", "period_to"], name="uniq_ozon_period"),
        ]

    def __str__(self):
        return f"Ozon {self.period_from}–{self.period_to}"


class OzonAccrual(models.Model):
    """One row of an Ozon accruals file: a signed ``amount`` («Сумма итого, руб.») of a
    ``charge_type`` («Тип начисления»), usually tied to a product by ``code``
    («Артикул» = наш код номенклатуры). Rows with no ``code`` are account-level charges
    (advertising, subscriptions, badges) that cannot be attributed to a product."""

    report = models.ForeignKey(
        OzonReport, on_delete=models.CASCADE, related_name="accruals", verbose_name="отчёт",
    )
    accrual_id = models.CharField("id начисления", max_length=64, blank=True, default="")
    date = models.DateField("дата начисления", null=True, blank=True)
    service_group = models.CharField("группа услуг", max_length=128, blank=True, default="")
    charge_type = models.CharField(
        "тип начисления", max_length=255, blank=True, default="", db_index=True,
    )
    code = models.CharField(
        "код номенклатуры (артикул)", max_length=64, blank=True, default="", db_index=True,
    )
    sku = models.CharField("sku", max_length=64, blank=True, default="")
    product = models.CharField("название товара", max_length=255, blank=True, default="")
    quantity = models.DecimalField("количество", max_digits=15, decimal_places=3, default=0)
    amount = models.DecimalField("сумма итого, руб.", max_digits=15, decimal_places=2, default=0)
    scheme = models.CharField("схема работы", max_length=16, blank=True, default="")

    class Meta:
        verbose_name = "начисление Ozon"
        verbose_name_plural = "Начисления Ozon (строки)"
        indexes = [models.Index(fields=["report", "code"])]

    def __str__(self):
        return f"{self.charge_type} {self.code}: {self.amount}"


class OzonSaleProfit(models.Model):
    """Materialized detailed Ozon profit per product for one :class:`OzonReport`:
    ``ozon_net`` (revenue minus every Ozon fee) minus our FIFO ``cogs`` = ``profit``.
    ``revenue`` and the fee buckets (``commission`` / ``logistics`` / ``acquiring`` /
    ``promotion`` / ``advertising`` / ``other``) break ``ozon_net`` down for display and
    always sum back to it. All but ``advertising`` come from the accruals file (``other``
    is the residual of those); ``advertising`` is the per-SKU «Оплата за клик» spend from
    the separately-uploaded «Аналитика продвижения» (:class:`OzonAdSpend`), attributed to
    this product by SKU (0 until that file is uploaded). ``cogs`` values ``units`` at the
    profit report's own FIFO unit cost for the period (so this report reconciles with
    «Отчёт прибыли (FIFO)»); a bundle («набор», :class:`OzonBundle`) that has no cost of its
    own is costed from its components. ``shortfall_qty`` is the quantity with no cost basis
    in the books (surfaced, not invented). Rebuilt whenever the report is (re)computed."""

    report = models.ForeignKey(
        OzonReport, on_delete=models.CASCADE, related_name="profits", verbose_name="отчёт",
    )
    code = models.CharField("код номенклатуры", max_length=64, db_index=True)
    product = models.CharField("номенклатура", max_length=255, blank=True, default="")
    units = models.DecimalField("продано, ед.", max_digits=15, decimal_places=3, default=0)
    revenue = models.DecimalField("выручка (реализация)", max_digits=15, decimal_places=2, default=0)
    commission = models.DecimalField("комиссия", max_digits=15, decimal_places=2, default=0)
    logistics = models.DecimalField("логистика", max_digits=15, decimal_places=2, default=0)
    acquiring = models.DecimalField("эквайринг", max_digits=15, decimal_places=2, default=0)
    promotion = models.DecimalField("продвижение", max_digits=15, decimal_places=2, default=0)
    advertising = models.DecimalField(
        "реклама (Оплата за клик)", max_digits=15, decimal_places=2, default=0,
    )
    other = models.DecimalField("прочие начисления", max_digits=15, decimal_places=2, default=0)
    ozon_net = models.DecimalField("итого начислено Ozon", max_digits=15, decimal_places=2, default=0)
    cogs = models.DecimalField("себестоимость (FIFO)", max_digits=15, decimal_places=2, default=0)
    shortfall_qty = models.DecimalField(
        "без себестоимости, ед.", max_digits=15, decimal_places=3, default=0,
    )
    profit = models.DecimalField("прибыль", max_digits=15, decimal_places=2, default=0)
    computed_at = models.DateTimeField("рассчитано")

    class Meta:
        verbose_name = "прибыль Ozon по товару"
        verbose_name_plural = "Прибыль Ozon по товарам"
        ordering = ["-profit"]
        constraints = [
            models.UniqueConstraint(fields=["report", "code"], name="uniq_ozon_profit_report_code"),
        ]

    def __str__(self):
        return f"{self.code}: {self.profit}"


class OzonAdSpend(models.Model):
    """Per-SKU advertising spend («Оплата за клик», column «Расход, ₽») from an Ozon
    «Аналитика продвижения» file, uploaded for the same period as an :class:`OzonReport`
    and matched to it by period. ``spend`` is stored positive; it is attributed to a
    product (and applied as a negative cost) during ``compute_report`` by joining ``sku``
    to the accruals' SKU→code map. SKUs with no match in the accruals file stay
    unattributed and are reported as a footnote, not in any product's profit."""

    report = models.ForeignKey(
        OzonReport, on_delete=models.CASCADE, related_name="ad_spend", verbose_name="отчёт",
    )
    sku = models.CharField("sku", max_length=64, db_index=True)
    product = models.CharField("название товара", max_length=255, blank=True, default="")
    spend = models.DecimalField("расход на рекламу, ₽", max_digits=15, decimal_places=2, default=0)

    class Meta:
        verbose_name = "расход на рекламу Ozon (по SKU)"
        verbose_name_plural = "Реклама Ozon (расход по SKU)"
        ordering = ["-spend"]
        constraints = [
            models.UniqueConstraint(fields=["report", "sku"], name="uniq_ozon_adspend_report_sku"),
        ]

    def __str__(self):
        return f"{self.sku}: {self.spend}"


class OzonBundle(models.Model):
    """Composition of an Ozon set/bundle («набор») — one row per component. A bundle code
    (``bundle_code``, the «Набор.Код» of the «состав наборов» export, e.g. НФ-00000628) is a
    1С nomenclature item that is never stocked in its own right: only its components carry
    FIFO lots, so the bundle has no profit-report cost and otherwise shows «без
    себестоимости» in the Ozon report. This table lets ``compute_report`` cost such a bundle
    as Σ ``quantity`` × the component's own period unit cost.

    Standing master data, NOT tied to an :class:`OzonReport` (composition is period-
    independent and survives re-uploading an accruals period); replaced wholesale on upload.
    Deprecated sets («Это набор» = «Нет», often named «НЕ ИСПОЛЬЗОВАТЬ…») are dropped at parse
    time, so only active sets are stored."""

    bundle_code = models.CharField("код набора", max_length=64, db_index=True)
    bundle_product = models.CharField("набор", max_length=255, blank=True, default="")
    code = models.CharField("код компонента", max_length=64, db_index=True)
    product = models.CharField("компонент", max_length=255, blank=True, default="")
    quantity = models.DecimalField("количество в наборе", max_digits=15, decimal_places=3, default=0)
    uploaded_at = models.DateTimeField("загружено", auto_now_add=True)

    class Meta:
        verbose_name = "состав набора Ozon"
        verbose_name_plural = "Составы наборов Ozon"
        ordering = ["bundle_code", "code"]
        constraints = [
            models.UniqueConstraint(
                fields=["bundle_code", "code"], name="uniq_ozon_bundle_component",
            ),
        ]

    def __str__(self):
        return f"{self.bundle_code} ⊃ {self.code} ×{self.quantity}"
