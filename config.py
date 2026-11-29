SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]

# Uber sends rides, Eats, Uber Money top-ups and promos from the same address,
# so filter on the subjects Eats order emails use:
#   receipts, tip receipts and price adjustments: "Your Saturday afternoon order with Uber Eats",
#                                                 "Tu pedido con Uber Eats del lunes por la tarde"
#   cancellations: "Your order from <restaurant> has been canceled" (Spanish forms unverified)
GMAIL_QUERY = (
    "from:(noreply@uber.com OR uber.receipts@uber.com) "
    'subject:("order with Uber Eats" OR "pedido con Uber Eats" '
    'OR "has been canceled" OR "has been cancelled" OR "ha sido cancelado" OR "fue cancelado")'
)

SHEET_TRANSACTIONS = "Transactions"
SHEET_SUMMARY = "Monthly Summary"

# Column indices (0-based) for Transactions sheet
COL_DATE = 0
COL_RESTAURANT = 1
COL_AMOUNT = 2
COL_CURRENCY = 3
COL_ORDER_ID = 4
COL_MESSAGE_ID = 5
COL_STATUS = 6

COL_SAVINGS = 7

# Breakdown columns follow Status, in this order (header, Breakdown field name)
BREAKDOWN_COLUMNS = [
    ("Savings", "savings"),
    ("Paid Card", "paid_card"),
    ("Paid Uber Money", "paid_uber_money"),
    ("Paid Uber Credits", "paid_uber_credits"),
    ("Subtotal", "subtotal"),
    ("Service Fee", "service_fee"),
    ("Delivery Fee", "delivery_fee"),
    ("Tip", "tip"),
    ("Other Fees", "other_fees"),
    ("Discounts", "discounts"),
]

TRANSACTION_HEADERS = [
    "Date", "Restaurant", "Amount", "Currency", "Order ID", "Gmail Message ID", "Status",
] + [header for header, _ in BREAKDOWN_COLUMNS] + ["Email Received", "Replaced Message IDs", "Gmail Thread ID"]
# When the winning email arrived (UTC). Lets later runs tell whether a newly
# fetched email is newer than the one already recorded for that order.
COL_EMAIL_RECEIVED = TRANSACTION_HEADERS.index("Email Received")
# Other emails for the same order that the row's email superseded (comma-separated),
# so they are not fetched again on every run.
COL_REPLACED_IDS = TRANSACTION_HEADERS.index("Replaced Message IDs")
# Gmail thread of the order's emails. Some update emails carry no order ID but
# are threaded with the original receipt; this lets them find their order.
COL_THREAD_ID = TRANSACTION_HEADERS.index("Gmail Thread ID")
SUMMARY_HEADERS = ["Year", "Month", "Currency", "Total Amount", "Order Count", "Total Savings"]

DEFAULT_CURRENCY = "MXN"

# Fetched emails are parsed and written to the sheet in batches of this many
# (or sooner, when Gmail rate limits us), so a failure partway keeps what was
# already written. ~9 writes for a full run of ~900 emails, well under the
# 60 writes/min Sheets quota. Override with --batch-size.
WRITE_BATCH_SIZE = 100

# Fetched emails waiting to be written to the sheet (see email_cache.py)
CACHE_FILE = "email_cache.sqlite3"

TOKEN_FILE = "token.json"
CREDENTIALS_FILE = "credentials.json"
