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

TRANSACTION_HEADERS = ["Date", "Restaurant", "Amount", "Currency", "Order ID", "Gmail Message ID", "Status"]
SUMMARY_HEADERS = ["Year", "Month", "Currency", "Total Amount", "Order Count"]

DEFAULT_CURRENCY = "MXN"

TOKEN_FILE = "token.json"
CREDENTIALS_FILE = "credentials.json"
