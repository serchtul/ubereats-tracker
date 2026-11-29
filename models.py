from dataclasses import dataclass, field, fields, replace
from datetime import datetime

STATUS_COMPLETED = "Completed"
STATUS_ADJUSTED = "Adjusted"   # price changed after the fact (refund / partial refund)
STATUS_CANCELED = "Canceled"


@dataclass
class Order:
    date: datetime          # when the order was placed (from the receipt body)
    email_date: datetime    # when this email was received; decides which email is newest
    restaurant: str
    amount: float           # final total charged; 0.0 for canceled orders
    currency: str
    order_id: str
    message_id: str
    status: str = STATUS_COMPLETED
    breakdown: "Breakdown" = field(default_factory=lambda: Breakdown())
    # Other emails for this order that this one superseded (older receipts/updates)
    replaced_message_ids: frozenset[str] = frozenset()
    thread_id: str = ""     # Gmail thread; links update emails that lack an order ID
    date_from_body: bool = False  # order time printed in the email (vs. its receive time)


@dataclass
class Breakdown:
    """Price details found in the email. None means the email didn't say.

    Savings and the payment split are in nearly every receipt. The itemized
    lines (subtotal, fees, tip, discounts) appear only in the rare email that
    includes them; the full breakdown otherwise lives in Uber's PDF.
    """
    savings: float | None = None        # "Uber One savings" / "Ahorraste $X"
    paid_card: float | None = None
    paid_uber_money: float | None = None
    paid_uber_credits: float | None = None  # negative when a refund went back as credits
    subtotal: float | None = None
    service_fee: float | None = None
    delivery_fee: float | None = None
    tip: float | None = None
    other_fees: float | None = None     # e.g. small order fee
    discounts: float | None = None      # membership / promo lines, negative

    def filled_from(self, older: "Breakdown") -> "Breakdown":
        """This (newer) breakdown, with details it lacks taken from an older email.

        Update emails often omit details the original receipt had (a refund
        email has no savings line). Payments are a set: if this email lists
        any payment, its payments replace the older ones entirely.
        """
        merged = {}
        has_payments = any(getattr(self, f) is not None for f in PAYMENT_FIELDS)
        for f in fields(self):
            mine = getattr(self, f.name)
            if f.name in PAYMENT_FIELDS:
                merged[f.name] = mine if has_payments else getattr(older, f.name)
            else:
                merged[f.name] = mine if mine is not None else getattr(older, f.name)
        return replace(self, **merged)


PAYMENT_FIELDS = ("paid_card", "paid_uber_money", "paid_uber_credits")
