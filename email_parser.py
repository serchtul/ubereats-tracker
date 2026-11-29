import re
import logging
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any
from bs4 import BeautifulSoup
from models import Order, STATUS_COMPLETED, STATUS_ADJUSTED, STATUS_CANCELED
from config import DEFAULT_CURRENCY

logger = logging.getLogger(__name__)

# All patterns run against "flat" text: the email body with every run of
# whitespace collapsed to a single space, so table cells read as one line.

# Restaurant name patterns, in priority order. Names may contain " - "
# (e.g. "Taquería Ejemplo - Norte"), so a sentence-ending period or a verb
# phrase ends the name, not a dash.
_END = r"(?=\.(?:\s|$)|\s+(?:has been|was|ha sido|fue)\b)"
_RESTAURANT_PATTERNS = [
    re.compile(r"receipt for (.+?)" + _END, re.IGNORECASE),        # tip / receipt
    re.compile(r"canceled by (.+?)" + _END, re.IGNORECASE),        # cancellation body
    re.compile(r"order from (.+?)" + _END, re.IGNORECASE),         # adjustment, cancel subject
    re.compile(r"recibo de (.+?)" + _END, re.IGNORECASE),          # Spanish (unverified)
    re.compile(r"cancelado por (.+?)" + _END, re.IGNORECASE),      # Spanish (unverified)
    re.compile(r"pedido de (.+?)" + _END, re.IGNORECASE),          # Spanish (unverified)
    # Legacy subject formats
    re.compile(r"order from (.+?)(?:\s*[-–]\s*Receipt|\s*\||$)", re.IGNORECASE),
    re.compile(r"Tu .+? de (.+?)(?:\s*[-–]\s*Recibo|\s*\||$)", re.IGNORECASE),
]

# "<prev word> Total <currency><amount>", e.g. "New Total MX$15.50".
# \bTotal\b never matches inside "Subtotal".
_RE_TOTAL = re.compile(
    r"(?:(\w+)\s+)?\bTotal\b(?:\s+del\s+pedido)?\s*:?\s*(MX\$|US\$|CA\$|\$|€|£)?\s*([\d,]+\.\d{2})",
    re.IGNORECASE,
)
_SKIP_TOTAL_PREFIXES = {"previous", "anterior"}
_FINAL_TOTAL_PREFIXES = {"new", "nuevo"}

# Order identifiers
_RE_XID = re.compile(r"\bxid([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b")
_RE_ORDER_EN = re.compile(r"Order\s*#([A-Za-z0-9\-]{6,36})", re.IGNORECASE)
_RE_ORDER_ES = re.compile(r"Pedido\s*#([A-Za-z0-9\-]{6,36})", re.IGNORECASE)
_RE_ORDER_LINK = re.compile(r"ubereats\.com/orders/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")

# Order date printed at the top of receipts: "Jan 10, 2026 1:15 PM" or "Jan 10, 2026 , 1:15 PM"
_RE_ORDER_DATE = re.compile(r"\b([A-Z][a-z]{2} \d{1,2}, \d{4})\s*,?\s*(\d{1,2}:\d{2} [AP]M)\b")

# Status detection
_RE_CANCELED = re.compile(
    r"\b(?:has been|was) (?:canceled|cancelled)\b|\bcanceled by\b|\bcancelad[oa]\b",
    re.IGNORECASE,
)
_RE_ADJUSTED = re.compile(
    r"\bRefunded\b|\brefund has been applied\b|\badjusted the total\b|\breembolsad[oa]\b|\bajustamos el total\b",
    re.IGNORECASE,
)

# Currency detection
_SYMBOL_TO_CURRENCY = {"MX$": "MXN", "US$": "USD", "CA$": "CAD", "€": "EUR", "£": "GBP"}
_RE_CURRENCY_ISO = re.compile(r"\b(USD|MXN|EUR|GBP|CAD)\b")


def parse_order(email_data: dict[str, Any]) -> Order | None:
    try:
        return _parse(email_data)
    except Exception as e:
        logger.warning(f"Failed to parse email {email_data.get('message_id')}: {e}")
        return None


def _parse(email_data: dict) -> Order | None:
    message_id = email_data["message_id"]
    subject = email_data["subject"]
    date_header = email_data["date_header"]

    try:
        email_date = parsedate_to_datetime(date_header)
    except Exception:
        logger.warning(f"Could not parse date '{date_header}' for message {message_id}")
        return None

    body_html = email_data.get("body_html", "")
    body_plain = email_data.get("body_plain", "")
    if body_html:
        text = BeautifulSoup(body_html, "html.parser").get_text(separator="\n")
    else:
        text = body_plain
    flat = _flatten(text)
    raw = body_html or body_plain

    status = _detect_status(subject, flat)

    restaurant = _extract_restaurant(_flatten(subject)) or _extract_restaurant(flat)
    if not restaurant:
        logger.warning(f"No restaurant found in message {message_id} (subject: {subject!r})")
        return None

    if status == STATUS_CANCELED:
        amount, symbol = 0.0, None
    else:
        found = _extract_amount(flat)
        if found is None:
            logger.warning(f"No amount found in message {message_id}")
            return None
        amount, symbol = found

    order_id = _extract_order_id(flat, raw)
    if not order_id:
        logger.warning(f"No order ID found in message {message_id}, using message ID as fallback")
        order_id = f"MSG-{message_id}"

    return Order(
        date=_extract_order_date(flat) or email_date,
        email_date=email_date,
        restaurant=restaurant,
        amount=amount,
        currency=_extract_currency(symbol, flat),
        order_id=order_id,
        message_id=message_id,
        status=status,
    )


def _flatten(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _detect_status(subject: str, flat: str) -> str:
    if _RE_CANCELED.search(subject) or _RE_CANCELED.search(flat):
        return STATUS_CANCELED
    if _RE_ADJUSTED.search(flat):
        return STATUS_ADJUSTED
    return STATUS_COMPLETED


def _extract_restaurant(text: str) -> str | None:
    for pattern in _RESTAURANT_PATTERNS:
        m = pattern.search(text)
        if m:
            name = m.group(1).strip()
            if name:
                return name
    return None


def _extract_amount(flat: str) -> tuple[float, str | None] | None:
    """Return (amount, currency_symbol) of the order's final total.

    Prefers "New Total" (price adjustments), ignores "Previous Total",
    otherwise takes the first "Total" in the email.
    """
    first = None
    for m in _RE_TOTAL.finditer(flat):
        prefix = (m.group(1) or "").lower()
        if prefix in _SKIP_TOTAL_PREFIXES:
            continue
        try:
            value = float(m.group(3).replace(",", ""))
        except ValueError:
            continue
        candidate = (value, m.group(2))
        if prefix in _FINAL_TOTAL_PREFIXES:
            return candidate
        if first is None:
            first = candidate
    return first


def _extract_order_id(flat: str, raw: str) -> str | None:
    for pattern in (_RE_XID, _RE_ORDER_EN, _RE_ORDER_ES):
        m = pattern.search(flat)
        if m:
            return m.group(1)
    m = _RE_ORDER_LINK.search(raw)
    if m:
        return m.group(1)
    return None


def _extract_order_date(flat: str) -> datetime | None:
    m = _RE_ORDER_DATE.search(flat)
    if not m:
        return None
    try:
        return datetime.strptime(f"{m.group(1)} {m.group(2)}", "%b %d, %Y %I:%M %p")
    except ValueError:
        return None


def _extract_currency(symbol: str | None, flat: str) -> str:
    if symbol in _SYMBOL_TO_CURRENCY:
        return _SYMBOL_TO_CURRENCY[symbol]
    m = _RE_CURRENCY_ISO.search(flat)
    if m:
        return m.group(1)
    return DEFAULT_CURRENCY


def group_by_order_id(orders: list[Order]) -> list[Order]:
    """Collapse all emails for one order into a single record.

    The most recently received email wins (tip added, price adjusted), except
    that a cancellation always wins, whenever it arrived.
    """
    groups: dict[str, list[Order]] = {}
    for order in orders:
        groups.setdefault(order.order_id, []).append(order)

    result = []
    for group in groups.values():
        canceled = [o for o in group if o.status == STATUS_CANCELED]
        pool = canceled or group
        result.append(max(pool, key=lambda o: o.email_date))
    return result
