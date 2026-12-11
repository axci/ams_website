"""Resolve the 1С (УНФ) HTTP service host.

Every 1С sync hits the same service: product/stock (``sync_erp``), debts
(``sync_debts``) and the profit-report mirrors (``sync_receipts`` … ``sync_kitting``,
configured in :mod:`ams.settings`). The service is reachable on the office LAN as
``http://192.168.0.10`` and from outside over a public address.

Set the ``ONEC_HOST`` environment variable to that public address to run the syncs
from home (e.g. ``ONEC_HOST=http://46.181.248.12:60497``); leave it unset to use each
feed's URL exactly as written (the office LAN). ``ONEC_HOST`` only swaps the
scheme/host/port — the per-feed path (``/UNF3/hs/test/…``) is always preserved.
"""
import os
from urllib.parse import urlsplit, urlunsplit


def _normalize_host(host):
    """``(scheme, netloc)`` for a user-supplied host that may omit the scheme
    (``'46.1.2.3:60497'`` or ``'http://46.1.2.3:60497'``), or ``None`` if empty."""
    host = (host or "").strip().rstrip("/")
    if not host:
        return None
    if "://" not in host:
        host = "http://" + host
    parts = urlsplit(host)
    if not parts.netloc:
        return None
    return parts.scheme or "http", parts.netloc


def apply_host(url, host=None):
    """Rewrite ``url``'s scheme/host/port to ``host`` (the ``ONEC_HOST`` env var by
    default), keeping the path and query. A no-op when ``url`` is empty or no host is
    configured, so the office LAN URL is used as-is unless ``ONEC_HOST`` is set."""
    if host is None:
        host = os.environ.get("ONEC_HOST", "")
    normalized = _normalize_host(host)
    if not url or normalized is None:
        return url
    scheme, netloc = normalized
    parts = urlsplit(url)
    return urlunsplit((scheme, netloc, parts.path, parts.query, parts.fragment))
