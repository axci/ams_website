"""Turn client order spreadsheets (received by email) into site Orders.

Different clients send different layouts, so the importer is driven by a list of
*source profiles* (``settings.EMAIL_ORDER_IMPORT["SOURCES"]``). Each profile names
an IMAP folder, a file format, how the sender maps to a site account, and which
product field to match on. Two formats are supported today:

``nkoil_sections``
    An .xlsx where each «Точка продаж: …» row starts a section (one Order each);
    item lines carry the client's own code (matched to ``Product.nkoil_code``)
    and a «К заказу» quantity. Columns are located by their header labels, since
    the client ships 4- and 9-column variants.

``price_list``
    A filled catalog price list (.xls or .xlsx): the whole file is one order, and
    every row with a positive «Заказ» becomes a line whose «Код» is our
    ``Product.sku``.

``supplier_barcodes``
    A 1С «Заказ поставщику (штрих-коды)» report (heavily merged cells): the whole
    file is one order, and every row carrying a «Штрих-код» becomes a line matched
    to ``Product.gtin``, with the «Количество» column as the quantity. The header
    fields «Склад» and «Адрес доставки» are copied into the order comment.

Parsing is pure and unit-testable; :func:`create_orders_for_email` does the DB
work. IMAP fetching lives in the ``import_email_orders`` management command.
"""

import io
import re
from dataclasses import dataclass, field
from decimal import Decimal

import openpyxl
from django.conf import settings
from django.db import transaction

# ---- nkoil_sections format -------------------------------------------------- #
POINT_PREFIX = "Точка продаж:"
# Columns are located by these header labels, because the client's layout varies
# — one file is 4 columns with «К заказу» in column D, another 9 columns with a
# «Цена (закупка)» column that pushes «К заказу» to column E.
CODE_HEADER = "Код товара"
NAME_HEADER = "Наименование товара"
QTY_HEADER = "К заказу"
DEFAULT_COLS = {"code": 0, "name": 1, "qty": 3}
# A trailing position count the client appends to a point-of-sale name, e.g.
# "АЗС №25 … (10)" — the "(10)" is the number of lines, not part of the name.
_TRAILING_COUNT = re.compile(r"\s*\(\d+\)\s*$")

# ---- price_list format ------------------------------------------------------ #
PL_CODE_HEADER = "Код"      # our Product.sku
PL_QTY_HEADER = "Заказ"     # ordered quantity
PL_NAME_HEADER = "Наименование"

# ---- supplier_barcodes format ----------------------------------------------- #
# A 1С «Заказ поставщику (штрих-коды)» report. Its cells are heavily merged, so
# each logical column's value sits in the one (top-left) cell located by its
# header label; the whole file is one order, matched on the barcode → Product.gtin.
SB_CODE_HEADER = "Штрих-код"               # our Product.gtin
SB_QTY_HEADER = "Количество"               # ordered quantity
SB_NAME_HEADER = "Товары (работы, услуги)"  # product name (optional)
# Document-level header fields (above the table) copied into the order comment.
SB_COMMENT_LABELS = ("Склад", "Адрес доставки")
# The «Склад» value's first token (e.g. «АЗС42408») is the Грузополучатель code —
# stored on the order and resolved to a 1С GUID when the order is exported.
SB_CONSIGNEE_LABEL = "Склад"


# --------------------------------------------------------------------------- #
# Parsing (pure — no database, no IMAP)
# --------------------------------------------------------------------------- #
@dataclass
class ParsedLine:
    code: str
    name: str
    quantity: int
    row: int  # 1-based source row, for error messages


@dataclass
class ParsedOrder:
    point_of_sale: str
    items: list = field(default_factory=list)
    # Extra lines to append to the order comment, e.g. document-level
    # «Склад» / «Адрес доставки» taken from a supplier_barcodes header.
    comment_lines: list = field(default_factory=list)
    # Грузополучатель code (the «Склад» АЗС code), resolved to a GUID on export.
    consignee_code: str = ""


def _clean(value):
    """Normalise a cell to a trimmed string (numbers lose a trailing .0)."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _parse_qty(value):
    """Parse a quantity cell to a positive int, or None if not usable."""
    text = _clean(value).replace(",", ".")
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    rounded = int(round(number))
    return rounded if rounded > 0 else None


def _is_total_row(name):
    """True for a table's «Итого»/«Всего» total or summary line (not a product),
    so such a row is never mistaken for an item with a missing barcode."""
    low = _clean(name).lower().lstrip()
    return low.startswith("итого") or low.startswith("всего")


def _header_columns(cells):
    """Map code/name/qty to 0-based indices from an nkoil_sections header row,
    falling back to the default layout for any label that isn't found."""
    labels = {i: _clean(c).lower() for i, c in enumerate(cells)}
    cols = dict(DEFAULT_COLS)
    for key, header in (("code", CODE_HEADER), ("name", NAME_HEADER), ("qty", QTY_HEADER)):
        for i, text in labels.items():
            if text == header.lower():
                cols[key] = i
                break
    return cols


def parse_sections(rows):
    """nkoil_sections: «Точка продаж» sections → one :class:`ParsedOrder` each.

    Columns are located from the header row; the code column (col A) anchors
    section markers and subtotal rows. Sections with no item lines are dropped.
    """
    orders = []
    current = None
    cols = dict(DEFAULT_COLS)

    def at(cells, key):
        i = cols[key]
        return cells[i] if 0 <= i < len(cells) else None

    for idx, row in enumerate(rows, start=1):
        cells = list(row) if row is not None else []
        code = _clean(at(cells, "code"))

        if code == CODE_HEADER:
            cols = _header_columns(cells)  # lock column positions from the header
            continue
        if code.startswith(POINT_PREFIX):
            name = _TRAILING_COUNT.sub("", code[len(POINT_PREFIX):].strip()).strip()
            current = ParsedOrder(point_of_sale=name)
            orders.append(current)
            continue
        if not code:
            continue  # subtotal / grand-total row (code column empty)

        if current is None:  # tolerate items before any marker row
            current = ParsedOrder(point_of_sale="")
            orders.append(current)
        current.items.append(
            ParsedLine(
                code=code,
                name=_clean(at(cells, "name")),
                quantity=_parse_qty(at(cells, "qty")) or 0,
                row=idx,
            )
        )

    return [order for order in orders if order.items]


def parse_price_list(rows):
    """price_list: a filled catalog price list → a single :class:`ParsedOrder`.

    Finds the header row (the one carrying «Код» and «Заказ»), then every row
    below with a positive «Заказ» becomes a line keyed by «Код» (our sku).
    """
    code_i = qty_i = name_i = None
    items = []
    for idx, row in enumerate(rows, start=1):
        cells = list(row) if row is not None else []
        if code_i is None:
            texts = [_clean(c) for c in cells]
            if PL_CODE_HEADER in texts and PL_QTY_HEADER in texts:
                code_i = texts.index(PL_CODE_HEADER)
                qty_i = texts.index(PL_QTY_HEADER)
                name_i = texts.index(PL_NAME_HEADER) if PL_NAME_HEADER in texts else None
            continue
        code = _clean(cells[code_i]) if code_i < len(cells) else ""
        quantity = _parse_qty(cells[qty_i]) if qty_i < len(cells) else None
        if not code or not quantity:
            continue  # category header / un-ordered row
        name = _clean(cells[name_i]) if (name_i is not None and name_i < len(cells)) else ""
        items.append(ParsedLine(code=code, name=name, quantity=quantity, row=idx))

    return [ParsedOrder(point_of_sale="", items=items)] if items else []


def _labeled_value(cells, label):
    """In a header row, the first non-empty cell to the right of the cell whose
    text is ``label`` (a trailing colon is ignored). '' if the label is absent.

    The report's cells are heavily merged, so a field's value sits some columns
    to the right of its label — hence "first non-empty cell after it", not a
    fixed offset."""
    target = label.lower()
    for i, cell in enumerate(cells):
        if _clean(cell).rstrip(" :").lower() == target:
            for other in cells[i + 1:]:
                value = _clean(other)
                if value:
                    return value
            return ""
    return ""


def parse_supplier_barcodes(rows):
    """supplier_barcodes: a «Заказ поставщику (штрих-коды)» → a single order.

    Finds the header row (the one carrying «Штрих-код» and «Количество»), then
    every row below with a barcode becomes a line keyed by that barcode. The
    barcode is matched against our ``Product.gtin`` (which may list several
    barcodes — any one matching wins). Rows with no barcode — blank rows, the
    «Итого» total, the footer — are ignored, so the table's end needs no marker.

    Document-level header fields above the table — «Склад» and «Адрес доставки»
    (:data:`SB_COMMENT_LABELS`) — are copied into the order comment.
    """
    code_i = qty_i = name_i = None
    items = []
    header = {}  # label -> value, captured from the rows above the table
    for idx, row in enumerate(rows, start=1):
        cells = list(row) if row is not None else []
        if code_i is None:
            texts = [_clean(c) for c in cells]
            if SB_CODE_HEADER in texts and SB_QTY_HEADER in texts:
                code_i = texts.index(SB_CODE_HEADER)
                qty_i = texts.index(SB_QTY_HEADER)
                name_i = texts.index(SB_NAME_HEADER) if SB_NAME_HEADER in texts else None
            else:  # a header row above the table — look for «Склад» / «Адрес доставки»
                for label in SB_COMMENT_LABELS:
                    if label not in header:
                        value = _labeled_value(cells, label)
                        if value:
                            header[label] = value
            continue
        code = _clean(cells[code_i]) if code_i < len(cells) else ""
        name = _clean(cells[name_i]) if (name_i is not None and name_i < len(cells)) else ""
        quantity = _parse_qty(cells[qty_i]) if qty_i < len(cells) else None
        if not code:
            # No barcode. Blank rows, the «Итого» total and the footer carry no
            # product name — skip those. But a row that still names a product is a
            # real item whose «Штрих-код» cell was left empty: keep it with an empty
            # code so it is reported as "not found" instead of silently dropped.
            if name and not _is_total_row(name):
                items.append(ParsedLine(code="", name=name, quantity=quantity or 0, row=idx))
            continue
        items.append(ParsedLine(code=code, name=name, quantity=quantity or 0, row=idx))

    if not items:
        return []
    comment_lines = [f"{label}: {header[label]}" for label in SB_COMMENT_LABELS if header.get(label)]
    # The consignee code is the first token of «Склад», e.g. «АЗС42408» in
    # «АЗС42408 Транспортная».
    sklad = (header.get(SB_CONSIGNEE_LABEL) or "").split()
    consignee_code = sklad[0] if sklad else ""
    return [ParsedOrder(
        point_of_sale="", items=items, comment_lines=comment_lines,
        consignee_code=consignee_code,
    )]


FORMATS = {
    "nkoil_sections": parse_sections,
    "price_list": parse_price_list,
    "supplier_barcodes": parse_supplier_barcodes,
}

# Back-compat alias (older tests import parse_order_rows).
parse_order_rows = parse_sections


def read_rows(filename, data):
    """First sheet of an .xlsx/.xls attachment as a list of row value-lists."""
    name = (filename or "").lower()
    if name.endswith(".xls") and not name.endswith(".xlsx"):
        import xlrd  # only needed for the legacy binary format

        book = xlrd.open_workbook(file_contents=data)
        sheet = book.sheet_by_index(0)
        return [sheet.row_values(r) for r in range(sheet.nrows)]
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    try:
        return [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    finally:
        wb.close()


def parse_attachment(filename, data, fmt="nkoil_sections"):
    """Parse an attachment's bytes with the parser for ``fmt``."""
    return FORMATS.get(fmt, parse_sections)(read_rows(filename, data))


def parse_order_workbook(path_or_file, fmt="nkoil_sections"):
    """Parse an .xlsx path/file-like (used by tests) with the parser for ``fmt``."""
    wb = openpyxl.load_workbook(path_or_file, data_only=True, read_only=True)
    try:
        rows = [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    finally:
        wb.close()
    return FORMATS.get(fmt, parse_sections)(rows)


# --------------------------------------------------------------------------- #
# Configuration / resolution helpers
# --------------------------------------------------------------------------- #
def get_config():
    """The EMAIL_ORDER_IMPORT settings dict (empty dict if unset)."""
    return getattr(settings, "EMAIL_ORDER_IMPORT", {}) or {}


def get_sources(config=None):
    """The list of source profiles, or a single legacy profile synthesised from
    the old flat keys if no SOURCES are configured."""
    config = config or get_config()
    sources = config.get("SOURCES")
    if sources:
        return sources
    return [{
        "name": "default",
        "folder": config.get("MAILBOX", "INBOX"),
        "format": "nkoil_sections",
        "match_by": "nkoil_code",
        "senders": config.get("ALLOWED_SENDERS", []),
        "sender_user_map": config.get("SENDER_USER_MAP", ""),
    }]


def _parse_sender_map(raw):
    """Parse "a@b=login1,c@d=login2" into {email: login} (lower-cased emails)."""
    mapping = {}
    for pair in (raw or "").split(","):
        pair = pair.strip()
        if "=" not in pair:
            continue
        email_addr, _, login = pair.partition("=")
        email_addr, login = email_addr.strip().lower(), login.strip()
        if email_addr and login:
            mapping[email_addr] = login
    return mapping


def _email_set(raw):
    """Parse a comma/semicolon-separated address list to a lower-cased set."""
    return {
        part.strip().lower()
        for part in (raw or "").replace(";", ",").split(",")
        if part.strip()
    }


def _resolve_user_by_fields(sender, mailbox=None):
    """Find the account whose admin-set «входящие email» list contains ``sender``.

    This is the primary, admin-managed resolution: an office user fills the
    account's «заказы по почте: входящие email» (the client's sending addresses)
    and, optionally, «наши email» (the box those orders arrive in). When
    ``mailbox`` is given and the account lists «наши email», the box must be one
    of them — so a sender is routed to the right account even if several of our
    mailboxes are polled. Returns the single active match, or None when there is
    no match or it is ambiguous (left for a human rather than guessed at).
    """
    from accounts.models import User

    sender = (sender or "").strip().lower()
    if not sender:
        return None
    mailbox = (mailbox or "").strip().lower()
    matches = []
    for user in User.objects.filter(
        order_incoming_emails__icontains=sender, is_active=True
    ):
        # icontains can over-match on a substring — confirm exact membership.
        if sender not in _email_set(user.order_incoming_emails):
            continue
        our = _email_set(user.order_our_emails)
        if mailbox and our and mailbox not in our:
            continue  # arrived in a box this account doesn't use
        matches.append(user)
    return matches[0] if len(matches) == 1 else None


def sender_allowed(sender, source):
    """Whether a message from ``sender`` should be processed for this source.

    A source with an explicit ``senders`` whitelist accepts only those; a source
    without one (e.g. resolve-by-email) accepts any sender and relies on user
    resolution as the gate.
    """
    senders = source.get("senders")
    if not senders:
        return True
    return (sender or "").strip().lower() in {s.strip().lower() for s in senders}


def resolve_user(sender, source, mailbox=None):
    """Find the site account an email's orders belong to.

    Resolution order (first hit wins):

    1. the account's admin-set «входящие email» list, scoped to the mailbox the
       order arrived in (:func:`_resolve_user_by_fields`) — the primary, office-
       managed route;
    2. ``resolve_by_email`` → the account whose email equals the sender;
    3. the explicit sender→login map (``sender_user_map``).

    Returns None when nothing matches, so the mail is reported and left for a
    human rather than guessed at.
    """
    from accounts.models import User

    sender = (sender or "").strip().lower()
    if not sender:
        return None

    user = _resolve_user_by_fields(sender, mailbox)
    if user is not None:
        return user

    if source.get("resolve_by_email"):
        return User.objects.filter(email__iexact=sender).first()
    smap = source.get("sender_user_map") or {}
    if isinstance(smap, str):
        smap = _parse_sender_map(smap)
    else:
        smap = {str(k).strip().lower(): v for k, v in smap.items()}
    login = smap.get(sender)
    return User.objects.filter(username=login).first() if login else None


def resolve_warehouse(config=None, name=None):
    """A warehouse for imported orders, looked up by name.

    ``name`` picks a specific warehouse (a source's ``ORDER_<NAME>_WAREHOUSE``);
    without it the configured default (``DEFAULT_WAREHOUSE``) is used. Returns
    None when the name is empty or no such warehouse exists.
    """
    from warehouses.models import Warehouse

    config = config or get_config()
    name = (name or config.get("DEFAULT_WAREHOUSE") or "").strip()
    if not name:
        return None
    return Warehouse.objects.filter(name=name).first()


def match_product(code, match_by="nkoil_code"):
    """Find a catalog product by a client code. ``match_by`` is the Product field
    to match on: 'nkoil_code' (the client's own code), 'sku' (our code) or 'gtin'
    (the barcode). A product may carry several GTINs — for 'gtin' it matches when
    *any* of them equals ``code``, ignoring leading zeros on either side (a client
    GTIN-14 «04640427714676» matches our GTIN-13 «4640427714676»). Prefers an
    active product on ties."""
    from catalog.models import Product, split_gtins

    code = (code or "").strip()
    if not code:
        return None
    if match_by == "gtin":
        # A product's GTIN field may list several barcodes, and the client's code
        # may carry leading zeros our value omits, so compare with leading zeros
        # stripped from both sides. The stripped code is a suffix of the raw code,
        # hence a substring of any barcode that matches — so it is a safe DB
        # prefilter. Then confirm the stripped values are equal, since an
        # icontains hit could be a substring of a longer barcode (e.g. "123"
        # inside "4601230000123").
        code_key = code.lstrip("0")
        candidates = [
            p
            for p in Product.objects.filter(gtin__icontains=code_key or code)
            if any(g.lstrip("0") == code_key for g in split_gtins(p.gtin))
        ]
        return next((p for p in candidates if p.is_active), None) or (
            candidates[0] if candidates else None
        )
    field_name = match_by if match_by in ("nkoil_code", "sku") else "nkoil_code"
    qs = Product.objects.filter(**{field_name: code})
    return qs.filter(is_active=True).first() or qs.first()


# --------------------------------------------------------------------------- #
# Order creation
# --------------------------------------------------------------------------- #
@dataclass
class OrderReport:
    """Per-section outcome for the «Отчёт об импорте»: the order (if created), its
    consignee, how many lines matched, and the lines that did not."""

    pk: object = None                 # Order pk, or None (dry-run draft / not created)
    point_of_sale: str = ""
    consignee_code: str = ""
    consignee_name: str = ""
    matched: int = 0
    unmatched: list = field(default_factory=list)  # (code, name, qty, row)
    skipped: list = field(default_factory=list)     # (code, name, qty, row)

    def _consignee(self):
        if not self.consignee_code:
            return "Грузополучатель: не указан"
        if self.consignee_name:
            return f"Грузополучатель: {self.consignee_code} «{self.consignee_name}»"
        return f"Грузополучатель: {self.consignee_code}"

    def _heading(self):
        if self.pk is not None:
            parts = [f"Заказ №{self.pk}"]
        elif self.matched:
            parts = ["Заказ (черновик)"]
        else:
            parts = ["Заказ не создан (нет сопоставленных позиций)"]
        if self.point_of_sale:
            parts.append(f"Точка продаж: {self.point_of_sale}")
        parts.append(self._consignee())
        return " — ".join(parts)

    def render(self):
        """The section's lines for the report."""
        out = [self._heading(), f"  Сопоставлено позиций: {self.matched}"]
        if self.unmatched:
            out.append(f"  Не найдено позиций: {len(self.unmatched)}")
            out += [f"    [стр.{row}] {code or 'без штрих-кода'} ×{qty} — {name}"
                    for code, name, qty, row in self.unmatched]
        if self.skipped:
            out.append(f"  Пропущено (нет количества): {len(self.skipped)}")
            out += [f"    [стр.{row}] {code} — {name}"
                    for code, name, qty, row in self.skipped]
        return out


@dataclass
class ImportResult:
    created_orders: list = field(default_factory=list)   # Order pks
    sections: int = 0
    lines: int = 0
    matched: int = 0
    unmatched: list = field(default_factory=list)        # (code, name, qty, row)
    skipped: list = field(default_factory=list)          # bad/zero qty lines
    notes: list = field(default_factory=list)
    order_reports: list = field(default_factory=list)    # one OrderReport per section

    def summary(self):
        return (
            f"секций: {self.sections}, заказов создано: {len(self.created_orders)}, "
            f"строк: {self.lines}, сопоставлено: {self.matched}, "
            f"не найдено: {len(self.unmatched)}, пропущено: {len(self.skipped)}"
        )

    def render_report(self):
        """The «Отчёт об импорте» stored on the ImportedOrderEmail row: a short summary
        line, then one section per order — its number, consignee, the number of matched
        positions and the positions that didn't match."""
        lines = [self.summary()]
        for rep in self.order_reports:
            lines.append("")
            lines.extend(rep.render())
        lines.extend(self.notes)
        return "\n".join(lines)


def _resolve_consignee_report(code):
    """Look up the Грузополучатель for the import report: ``(code, matched,
    name, has_guid)``. Matching/sending still happens at export; this only tells
    the manager, at import time, whether the GUID will be filled."""
    code = (code or "").strip()
    if not code:
        return ("", False, "", False)
    from accounts.models import Consignee

    consignee = Consignee.objects.filter(code=code).first()
    if consignee is None:
        return (code, False, "", False)
    return (code, True, consignee.name, bool((consignee.guid or "").strip()))


def _order_comment(source_label, point_of_sale, extra_lines=None):
    parts = ["Импортирован из письма"]
    if source_label:
        parts[0] += f" ({source_label})"
    if point_of_sale:
        parts.append(f"Точка продаж: {point_of_sale}")
    for line in (extra_lines or []):
        if line:
            parts.append(line)
    return "\n".join(parts)


def create_orders_for_email(
    sections, *, user, warehouse, match_by="nkoil_code",
    source_email=None, source_label="", dry_run=False,
):
    """Create one pending Order per section for ``user`` on ``warehouse``.

    Lines are matched to products by ``match_by`` ('nkoil_code' or 'sku');
    unmatched or quantity-less lines are recorded in the result rather than
    failing the import. A section that yields no matched line creates no order.
    With ``dry_run`` nothing is written. Everything is wrapped in one transaction.
    """
    from .models import Order, OrderItem

    result = ImportResult(sections=len(sections))

    # A B2B buyer usually has exactly one company — attach it so the 1С export
    # resolves the контрагент; leave it unset when ambiguous.
    companies = list(user.companies.all()[:2])
    company = companies[0] if len(companies) == 1 else None

    with transaction.atomic():
        for section in sections:
            rep = OrderReport(point_of_sale=section.point_of_sale)
            matched_lines = []
            for line in section.items:
                result.lines += 1
                entry = (line.code, line.name, line.quantity, line.row)
                if line.quantity <= 0:
                    result.skipped.append(entry)
                    rep.skipped.append(entry)
                    continue
                product = match_product(line.code, match_by)
                if product is None:
                    result.unmatched.append(entry)
                    rep.unmatched.append(entry)
                    continue
                price = product.price_for_user(user)
                if price is None:
                    price = Decimal("0")
                    result.notes.append(
                        f"нет цены: {product.sku} ({line.code}) — цена 0"
                    )
                matched_lines.append((product, price, line.quantity))
                result.matched += 1
                rep.matched += 1

            # Consignee code + name (the «Склад» АЗС code from the file). The 1С
            # transmission status is intentionally not reported (not wired up yet).
            code, _matched, name, _has_guid = _resolve_consignee_report(section.consignee_code)
            rep.consignee_code, rep.consignee_name = code, name
            result.order_reports.append(rep)

            if not matched_lines:
                continue  # don't create an empty order

            if dry_run:
                result.created_orders.append(None)  # a would-be order, no DB write
                continue

            order = Order.objects.create(
                user=user,
                warehouse=warehouse,
                company=company,
                status=Order.Status.PENDING,
                comment=_order_comment(
                    source_label, section.point_of_sale, section.comment_lines
                ),
                consignee_code=section.consignee_code,
                imported_from_email=source_email,
            )
            for product, price, quantity in matched_lines:
                OrderItem.objects.create(
                    order=order,
                    product=product,
                    sku=product.sku,
                    name=product.name,
                    price=price,
                    quantity=quantity,
                )
            order.recalculate_total()
            result.created_orders.append(order.pk)
            rep.pk = order.pk

        if dry_run:
            transaction.set_rollback(True)

    return result
