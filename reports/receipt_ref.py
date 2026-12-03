"""Parse a 1С document *presentation* string into a (type, number, date) key.

1С refers to a source document by a presentation string like
``"Приходная накладная 5886 (вх. УТ-3532) от 26.11.2026"`` — a document-type
name, a short number, an optional ``(вх. …)`` supplier number, and the date. The
short number is the document's number without the ``00НФ-`` prefix and leading
zeros (1С zero-pads it to 6 digits). Several feeds reference other documents this
way — additional expenses (``receiptDoc``) and receipt corrections
(``correctedDoc``) — so both reconstruct the number here to join on (number, date)
(a soft key: the mirror tables full-refresh independently, so no FK).

Verified against the full receipts feed: posted «Приходная накладная» references
resolve to a receipt exactly; the only misses are unposted («не проведён»).
"""
import re
from datetime import date

RECEIPT_PREFIX = "00НФ-"
RECEIPT_PAD = 6

# "<type words> <number> (вх. …)? от DD.MM.YYYY [ (не проведён) ]"
_DOC_RE = re.compile(
    r"^(?P<type>.+?)\s+(?P<num>\d+)\s*(?:\([^)]*\))?\s*от\s+"
    r"(?P<dd>\d{2})\.(?P<mm>\d{2})\.(?P<yy>\d{4})"
)


def parse_doc_ref(text):
    """``"Приходная накладная 5886 (вх. УТ-3532) от 26.11.2026"`` →
    ``("Приходная накладная", "00НФ-005886", date(2026, 11, 26))``.
    Returns ``("", "", None)`` when it can't be parsed."""
    if not text:
        return "", "", None
    m = _DOC_RE.match(text)
    if not m:
        return "", "", None
    try:
        d = date(int(m.group("yy")), int(m.group("mm")), int(m.group("dd")))
    except ValueError:
        d = None
    return m.group("type").strip(), RECEIPT_PREFIX + m.group("num").zfill(RECEIPT_PAD), d


def parse_receipt_doc(text):
    """Back-compat for feeds whose reference is always a goods receipt: returns
    only ``(number, date)`` (the document type is dropped)."""
    _type, number, d = parse_doc_ref(text)
    return number, d
