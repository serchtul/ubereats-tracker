from dataclasses import dataclass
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
