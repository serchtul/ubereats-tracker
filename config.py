SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]

GMAIL_QUERY = "from:uber.receipts@uber.com OR from:noreply@uber.com"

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
] + [header for header, _ in BREAKDOWN_COLUMNS]
SUMMARY_HEADERS = ["Year", "Month", "Currency", "Total Amount", "Order Count", "Total Savings"]

DEFAULT_CURRENCY = "MXN"

TOKEN_FILE = "token.json"
CREDENTIALS_FILE = "credentials.json"
