import re
import logging
from dataclasses import replace
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any
from bs4 import BeautifulSoup
from models import Order, Breakdown, STATUS_COMPLETED, STATUS_ADJUSTED, STATUS_CANCELED
from config import DEFAULT_CURRENCY

logger = logging.getLogger(__name__)

# Order ID used when an email has none (and no order could be found via its thread)
FALLBACK_ORDER_ID_PREFIX = "MSG-"
# Order ID made from the Gmail thread + order time, for layouts where none of an
# order's emails carry an ID (late-2025 receipts, tip receipts and refunds)
THREAD_ORDER_ID_PREFIX = "THREAD-"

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

# The receipt sentence ("Este es el recibo de Burger St. Ficticio Jr. (Centro).") sits in its own
# table cell, i.e. on its own line of the extracted text, so on a line the name
# runs to the end of the line. That keeps periods inside names ("Burger St. Ficticio Jr.",
# "St. Louis") which the sentence-boundary patterns above would cut at.
_LINE_END = r"(?:\.|\s+(?:has been|was|ha sido|fue)\b.*)?$"
_RESTAURANT_LINE_PATTERNS = [
    re.compile(prefix + r"(.+?)" + _LINE_END, re.IGNORECASE)
    for prefix in (r"receipt for ", r"canceled by ", r"order from ", r"recibo de ", r"cancelado por ", r"pedido de ")
]

_RE_UBER_EATS_SUFFIX = re.compile(r"\s+(?:y de|and(?: from)?)\s+Uber Eats$", re.IGNORECASE)

# "<prev word> Total <currency><amount>", e.g. "New Total MX$15.50".
# \bTotal\b never matches inside "Subtotal".
# Currency before an amount: a symbol ("MX$100.00", "$250.00", "€10.00") or an
# ISO code ("CAD 42.50", seen on receipts for orders outside Mexico).
_CURRENCY = r"(?:MX\$|US\$|CA\$|\$|€|£|(?:CAD|USD|MXN|EUR|GBP)\s?)"

# Spanish puts the qualifier after: "Total anterior" / "Total actualizado".
_RE_TOTAL = re.compile(
    r"(?:(\w+)\s+)?\bTotal\b(?:\s+(del pedido|anterior|actualizado|nuevo))?\s*:?\s*(" + _CURRENCY + r")?\s*([\d,]+\.\d{2})",
    re.IGNORECASE,
)
_SKIP_TOTAL_QUALIFIERS = {"previous", "anterior"}
_FINAL_TOTAL_QUALIFIERS = {"new", "nuevo", "actualizado"}

# Order identifiers
_RE_XID = re.compile(r"\bxid([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b")
_RE_ORDER_EN = re.compile(r"Order\s*#([A-Za-z0-9\-]{6,36})", re.IGNORECASE)
_RE_ORDER_ES = re.compile(r"Pedido\s*#([A-Za-z0-9\-]{6,36})", re.IGNORECASE)
_RE_ORDER_LINK = re.compile(r"ubereats\.com/orders/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")

# Order date printed at the top of receipts: "Jan 10, 2026 1:15 PM" or "Jan 10, 2026 , 1:15 PM"
_RE_ORDER_DATE = re.compile(r"\b([A-Z][a-z]{2} \d{1,2}, \d{4})\s*,?\s*(\d{1,2}:\d{2} [AP]M)\b")

# Spanish receipts: "05/02/2026 1:24 p.m." / "23/11/2025 8:53 pm" (day first) or "10 de marzo de 2025" (no time)
# The meridiem appears as "p.m.", "p. m." or "pm".
_RE_ORDER_DATE_ES = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\s*,?\s*(\d{1,2}):(\d{2})\s*([ap])\.?\s?m\b\.?", re.IGNORECASE)
_MONTHS_ES = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6, "julio": 7,
    "agosto": 8, "septiembre": 9, "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12,
}
# The older layout glues the date to the total ("$250.0010 de marzo"), so the day may follow cents.
_RE_DATE_ES_LONG = re.compile(
    r"(?:(?<=\.\d\d)|\b)(\d{1,2}) de (" + "|".join(_MONTHS_ES) + r") de (\d{4})\b", re.IGNORECASE
)

# Breakdown ----------------------------------------------------------------
_AMT = r"(-?)\s*" + _CURRENCY + r"\s*([\d,]+\.\d{2})"

_RE_SAVINGS = [
    re.compile(_AMT + r"\s+(?:Uber One savings|Se aplicaron ahorros)", re.IGNORECASE),
    re.compile(r"Ahorraste\s+" + _AMT, re.IGNORECASE),
    re.compile(r"You saved\s+" + _AMT, re.IGNORECASE),  # English older layout (unverified)
]

# Itemized lines: label immediately followed by its amount.
_IVA = r"(?:\s*\((?:IVA incluido|incl\. tax)\))?\s*"
_LINE_ITEMS = {
    "subtotal": [r"Subtotal"],
    "service_fee": [r"Cuota de servicio", r"Tarifa de servicio", r"Service Fee"],
    "delivery_fee": [r"Costo de envío", r"Tarifa de entrega", r"Delivery Fee"],
    # "Monto extra" is the Spanish tip ("Gracias por el monto extra" on tip receipts)
    "tip": [r"Monto extra", r"Propina", r"Tip"],
    "other_fees": [r"Small Order Fee", r"Cargo por pedido pequeño"],
}
_LINE_ITEM_RES = {
    name: re.compile(r"\b(?:" + "|".join(labels) + r")" + _IVA + _AMT, re.IGNORECASE)
    for name, labels in _LINE_ITEMS.items()
}
_RE_DISCOUNT = re.compile(
    r"(?:Ahorros en la entrega por ser miembro|Beneficio de la membresía|Promoción|Promotion|"
    r"Membership Benefit|Membership Savings)" + r"\s*(-)\s*" + _CURRENCY + r"\s*([\d,]+\.\d{2})",
    re.IGNORECASE,
)

# Payments section: starts at "Payments"/"Pagos", ends at the next block.
_RE_PAYMENTS_SECTION = re.compile(
    r"\b(?:Payments|Pagos)\b(.*?)(?=Want to switch|¿Quieres cambiar|Contact the restaurant|Contacta al restaurante|"
    r"Cambia el método|Order Details|Detalles del pedido|\bxid|$)",
    re.IGNORECASE,
)
_RE_PAYMENT_METHOD = re.compile(
    r"Uber Money|Uber Cash|Uber Credits|Créditos de Uber|[A-Z][A-Za-z]*(?: [A-Z][A-Za-z]*)* ••••\d{4}"
)

# Status detection
_RE_CANCELED = re.compile(
    r"\b(?:has been|was) (?:canceled|cancelled)\b|\bcanceled by\b|\bcancelad[oa]\b",
    re.IGNORECASE,
)
_RE_ADJUSTED = re.compile(
    r"\bRefunded\b|\brefund has been applied\b|\badjusted the total\b|\breembolsad[oa]\b|\bajustamos el total\b|\bactualizamos el recibo\b",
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

    lines = [line for line in (_flatten(l) for l in text.split("\n")) if line]
    restaurant = (
        _extract_restaurant_from_lines([_flatten(subject)])
        or _extract_restaurant_from_lines(lines)
        or _extract_restaurant(_flatten(subject))
        or _extract_restaurant(flat)
    )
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
        # link_by_thread() later tries to find the order through the Gmail thread.
        logger.info(f"No order ID in message {message_id}; will try to link it to an order via its Gmail thread")
        order_id = FALLBACK_ORDER_ID_PREFIX + message_id

    body_date = _extract_order_date(flat)
    return Order(
        date=body_date or email_date,
        date_from_body=body_date is not None,
        email_date=email_date,
        restaurant=restaurant,
        amount=amount,
        currency=_extract_currency(symbol, flat),
        order_id=order_id,
        message_id=message_id,
        status=status,
        breakdown=Breakdown() if status == STATUS_CANCELED else extract_breakdown(flat),
        thread_id=email_data.get("thread_id", ""),
    )


def _flatten(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _detect_status(subject: str, flat: str) -> str:
    if _RE_CANCELED.search(subject) or _RE_CANCELED.search(flat):
        return STATUS_CANCELED
    if _RE_ADJUSTED.search(flat):
        return STATUS_ADJUSTED
    return STATUS_COMPLETED


def _extract_restaurant_from_lines(lines: list[str]) -> str | None:
    for pattern in _RESTAURANT_LINE_PATTERNS:
        for line in lines:
            m = pattern.search(line)
            if m:
                name = _RE_UBER_EATS_SUFFIX.sub("", m.group(1)).strip()
                if name:
                    return name
    return None


def _extract_restaurant(text: str) -> str | None:
    for pattern in _RESTAURANT_PATTERNS:
        m = pattern.search(text)
        if m:
            # "Este es el recibo de X y de Uber Eats." (Uber Eats as co-seller)
            name = _RE_UBER_EATS_SUFFIX.sub("", m.group(1)).strip()
            if name:
                return name
    return None


def _extract_amount(flat: str) -> tuple[float, str | None] | None:
    """Return (amount, currency_symbol) of the order's final total.

    Prefers "New Total" / "Total actualizado" (price adjustments), ignores
    "Previous Total" / "Total anterior",
    otherwise takes the first "Total" in the email.
    """
    first = None
    for m in _RE_TOTAL.finditer(flat):
        qualifiers = {(m.group(1) or "").lower(), (m.group(2) or "").lower()}
        if qualifiers & _SKIP_TOTAL_QUALIFIERS:
            continue
        try:
            value = float(m.group(4).replace(",", ""))
        except ValueError:
            continue
        candidate = (value, m.group(3))
        if qualifiers & _FINAL_TOTAL_QUALIFIERS:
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
    if m:
        try:
            return datetime.strptime(f"{m.group(1)} {m.group(2)}", "%b %d, %Y %I:%M %p")
        except ValueError:
            pass

    m = _RE_ORDER_DATE_ES.search(flat)
    if m:
        day, month, year, hour, minute, ampm = m.groups()
        hour = int(hour) % 12 + (12 if ampm.lower() == "p" else 0)
        try:
            return datetime(int(year), int(month), int(day), hour, int(minute))
        except ValueError:
            pass

    m = _RE_DATE_ES_LONG.search(flat)
    if m:
        try:
            return datetime(int(m.group(3)), _MONTHS_ES[m.group(2).lower()], int(m.group(1)))
        except ValueError:
            pass
    return None


def _to_amount(sign: str, digits: str) -> float:
    value = float(digits.replace(",", ""))
    return -value if sign == "-" else value


def extract_breakdown(flat: str) -> Breakdown:
    b = Breakdown()

    for pattern in _RE_SAVINGS:
        m = pattern.search(flat)
        if m:
            b.savings = abs(_to_amount(*m.groups()))
            break

    for name, pattern in _LINE_ITEM_RES.items():
        m = pattern.search(flat)
        if m:
            setattr(b, name, _to_amount(*m.groups()))

    discounts = [_to_amount(*m.groups()) for m in _RE_DISCOUNT.finditer(flat)]
    if discounts:
        b.discounts = round(sum(discounts), 2)

    section = _RE_PAYMENTS_SECTION.search(flat)
    if section:
        _parse_payments(section.group(1), b)
    return b


def _parse_payments(section: str, b: Breakdown) -> None:
    """Sum payments by kind. Each method's amount is the first amount after its
    name (a date may sit between them, depending on the layout)."""
    methods = list(_RE_PAYMENT_METHOD.finditer(section))
    for i, m in enumerate(methods):
        end = methods[i + 1].start() if i + 1 < len(methods) else len(section)
        amt = re.search(_AMT, section[m.end():end])
        if not amt:
            continue
        value = _to_amount(*amt.groups())
        name = m.group(0)
        if "••••" in name:
            field_name = "paid_card"
        elif name in ("Uber Credits", "Créditos de Uber"):
            field_name = "paid_uber_credits"
        else:
            field_name = "paid_uber_money"
        current = getattr(b, field_name) or 0.0
        setattr(b, field_name, round(current + value, 2))


def _extract_currency(symbol: str | None, flat: str) -> str:
    symbol = (symbol or "").strip().upper()
    if symbol in _SYMBOL_TO_CURRENCY:
        return _SYMBOL_TO_CURRENCY[symbol]
    if symbol in _SYMBOL_TO_CURRENCY.values():   # ISO code written before the amount
        return symbol
    m = _RE_CURRENCY_ISO.search(flat)
    if m:
        return m.group(1)
    return DEFAULT_CURRENCY


def has_order_id(order_id: str) -> bool:
    """True for an ID Uber put in the email (not one we made up)."""
    return bool(order_id) and not order_id.startswith((FALLBACK_ORDER_ID_PREFIX, THREAD_ORDER_ID_PREFIX))


def thread_order_id(order: Order) -> str:
    """Thread + order time: every email for one order repeats the same order time
    ("Nov 28, 2025 12:48 PM"), so two orders that share a thread still differ."""
    key = THREAD_ORDER_ID_PREFIX + order.thread_id
    return key + order.date.strftime("-%Y%m%d%H%M") if order.date_from_body else key


def link_by_thread(orders: list[Order], known: dict[str, set[str]] | None = None) -> list[Order]:
    """Find the order for emails without an order ID, through their Gmail thread.

    - Some update emails (e.g. "Actualizamos el recibo de ...") have no xid, but
      Gmail threads them with the original receipt, which does: take that ID.
      known maps thread IDs to order IDs already recorded (from the sheet).
    - In some layouts no email of the order has an ID at all; then the order is
      identified by thread + order time (see thread_order_id).
    - If the thread holds several order IDs, the email keeps its fallback ID.
    """
    by_thread: dict[str, set[str]] = {t: set(ids) for t, ids in (known or {}).items()}
    for o in orders:
        if o.thread_id and has_order_id(o.order_id):
            by_thread.setdefault(o.thread_id, set()).add(o.order_id)

    result = []
    for o in orders:
        if has_order_id(o.order_id):
            result.append(o)
            continue
        candidates = by_thread.get(o.thread_id, set()) if o.thread_id else set()
        if len(candidates) == 1:
            (order_id,) = candidates
            logger.info(f"Linked message {o.message_id} (no order ID) to order {order_id} via its Gmail thread")
            result.append(replace(o, order_id=order_id))
        elif not candidates and o.thread_id:
            key = thread_order_id(o)
            logger.info(f"No order ID in message {o.message_id} or its thread; identifying the order as {key}")
            result.append(replace(o, order_id=key))
        else:
            reason = "several orders in its thread" if candidates else "no Gmail thread"
            logger.warning(f"No order ID for message {o.message_id} ({reason}); recording it as its own order")
            result.append(o)
    return result


def group_by_order_id(orders: list[Order]) -> list[Order]:
    """Collapse all emails for one order into a single record.

    The most recently received email wins (tip added, price adjusted), except
    that a cancellation always wins, whenever it arrived. An order that had a
    price adjustment stays Adjusted even if a later tip receipt wins.
    """
    groups: dict[str, list[Order]] = {}
    for order in orders:
        groups.setdefault(order.order_id, []).append(order)

    result = []
    for group in groups.values():
        canceled = [o for o in group if o.status == STATUS_CANCELED]
        pool = canceled or group
        winner = max(pool, key=lambda o: o.email_date)
        if winner.status != STATUS_CANCELED:
            breakdown = winner.breakdown
            for older in sorted(group, key=lambda o: o.email_date, reverse=True):
                if older is not winner:
                    breakdown = breakdown.filled_from(older.breakdown)
            winner = replace(winner, breakdown=breakdown)
        if winner.status == STATUS_COMPLETED and any(o.status == STATUS_ADJUSTED for o in group):
            # e.g. receipt -> refund -> tip receipt: the price was still adjusted
            winner = replace(winner, status=STATUS_ADJUSTED)
        replaced = frozenset(o.message_id for o in group if o.message_id != winner.message_id)
        result.append(replace(winner, replaced_message_ids=winner.replaced_message_ids | replaced))
    return result
