from dataclasses import dataclass, field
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
    other_fees: float | None = None     # e.g. "Monto extra"
    discounts: float | None = None      # membership / promo lines, negative
