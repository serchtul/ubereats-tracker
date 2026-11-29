import logging
from collections import defaultdict
from googleapiclient.discovery import build
from rate_limit import RateLimitedHttpRequest
from google.oauth2.credentials import Credentials
from models import Order, STATUS_CANCELED
from config import (
    SHEET_TRANSACTIONS,
    SHEET_SUMMARY,
    TRANSACTION_HEADERS,
    SUMMARY_HEADERS,
    COL_DATE,
    COL_RESTAURANT,
    COL_AMOUNT,
    COL_CURRENCY,
    COL_ORDER_ID,
    COL_MESSAGE_ID,
    COL_STATUS,
    COL_SAVINGS,
    BREAKDOWN_COLUMNS,
)

logger = logging.getLogger(__name__)

_LAST_COL = chr(ord("A") + len(TRANSACTION_HEADERS) - 1)  # e.g. "Q"
_SUMMARY_LAST_COL = chr(ord("A") + len(SUMMARY_HEADERS) - 1)


class SheetsClient:
    def __init__(self, creds: Credentials, spreadsheet_id: str):
        self.service = build("sheets", "v4", credentials=creds, requestBuilder=RateLimitedHttpRequest)
        self.spreadsheet_id = spreadsheet_id
        self._sheets_api = self.service.spreadsheets()

    # -------------------------------------------------------------------------
    # Initialisation
    # -------------------------------------------------------------------------

    def ensure_sheets(self) -> None:
        meta = self._sheets_api.get(spreadsheetId=self.spreadsheet_id).execute()
        existing_titles = {s["properties"]["title"] for s in meta["sheets"]}

        requests = []
        for title in (SHEET_TRANSACTIONS, SHEET_SUMMARY):
            if title not in existing_titles:
                requests.append({"addSheet": {"properties": {"title": title}}})

        if requests:
            self._sheets_api.batchUpdate(
                spreadsheetId=self.spreadsheet_id,
                body={"requests": requests},
            ).execute()
            logger.info(f"Created missing sheets: {[r['addSheet']['properties']['title'] for r in requests]}")

        # Write headers if sheets were just created (or are empty)
        self._ensure_headers(SHEET_TRANSACTIONS, TRANSACTION_HEADERS)
        self._ensure_headers(SHEET_SUMMARY, SUMMARY_HEADERS)

    def _ensure_headers(self, sheet: str, headers: list[str]) -> None:
        result = self._sheets_api.values().get(
            spreadsheetId=self.spreadsheet_id,
            range=f"'{sheet}'!A1:Z1",
        ).execute()
        rows = result.get("values", [])
        if not rows or rows[0] != headers:
            self._sheets_api.values().update(
                spreadsheetId=self.spreadsheet_id,
                range=f"'{sheet}'!A1",
                valueInputOption="RAW",
                body={"values": [headers]},
            ).execute()

    # -------------------------------------------------------------------------
    # Read existing transactions
    # -------------------------------------------------------------------------

    def read_transactions(self) -> tuple[dict[str, int], set[str], list[list]]:
        """Return (order_id_to_row_index, message_id_set, all_rows)."""
        result = self._sheets_api.values().get(
            spreadsheetId=self.spreadsheet_id,
            range=f"'{SHEET_TRANSACTIONS}'!A:{_LAST_COL}",
        ).execute()
        all_rows = result.get("values", [])

        order_id_to_row_index: dict[str, int] = {}
        message_id_set: set[str] = set()

        # Row 0 = headers, data starts at row 1 (sheet row 2)
        for i, row in enumerate(all_rows[1:], start=1):
            if len(row) > COL_ORDER_ID:
                order_id_to_row_index[row[COL_ORDER_ID]] = i
            if len(row) > COL_MESSAGE_ID:
                message_id_set.add(row[COL_MESSAGE_ID])

        return order_id_to_row_index, message_id_set, all_rows

    # -------------------------------------------------------------------------
    # Upsert
    # -------------------------------------------------------------------------

    def upsert_orders(self, orders: list[Order]) -> tuple[int, int, int]:
        order_id_to_row_index, message_id_set, _ = self.read_transactions()
        added = updated = skipped = 0

        for order in orders:
            if order.message_id in message_id_set:
                skipped += 1
                continue
            elif order.order_id in order_id_to_row_index:
                row_index = order_id_to_row_index[order.order_id]
                self._update_row(row_index, order)
                updated += 1
            else:
                self._append_row(order)
                added += 1

        return added, updated, skipped

    def _order_to_row(self, order: Order) -> list:
        return [
            order.date.strftime("%Y-%m-%d %H:%M:%S"),
            order.restaurant,
            order.amount,
            order.currency,
            order.order_id,
            order.message_id,
            order.status,
        ] + [
            "" if (value := getattr(order.breakdown, name)) is None else value
            for _, name in BREAKDOWN_COLUMNS
        ]

    def _append_row(self, order: Order) -> None:
        self._sheets_api.values().append(
            spreadsheetId=self.spreadsheet_id,
            range=f"'{SHEET_TRANSACTIONS}'!A:{_LAST_COL}",
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": [self._order_to_row(order)]},
        ).execute()

    def _update_row(self, row_index: int, order: Order) -> None:
        # row_index is 0-based within all_rows; sheet row = row_index + 1 (1-based)
        sheet_row = row_index + 1
        self._sheets_api.values().update(
            spreadsheetId=self.spreadsheet_id,
            range=f"'{SHEET_TRANSACTIONS}'!A{sheet_row}:{_LAST_COL}{sheet_row}",
            valueInputOption="USER_ENTERED",
            body={"values": [self._order_to_row(order)]},
        ).execute()

    # -------------------------------------------------------------------------
    # Monthly Summary
    # -------------------------------------------------------------------------

    def rebuild_monthly_summary(self) -> None:
        result = self._sheets_api.values().get(
            spreadsheetId=self.spreadsheet_id,
            range=f"'{SHEET_TRANSACTIONS}'!A:{_LAST_COL}",
        ).execute()
        all_rows = result.get("values", [])

        summary_rows = summarize_transactions(all_rows[1:])  # skip header

        # Clear existing summary data (keep headers)
        self._sheets_api.values().clear(
            spreadsheetId=self.spreadsheet_id,
            range=f"'{SHEET_SUMMARY}'!A2:{_SUMMARY_LAST_COL}",
        ).execute()

        if summary_rows:
            self._sheets_api.values().update(
                spreadsheetId=self.spreadsheet_id,
                range=f"'{SHEET_SUMMARY}'!A2",
                valueInputOption="USER_ENTERED",
                body={"values": summary_rows},
            ).execute()

        logger.info(f"Monthly summary rebuilt: {len(summary_rows)} rows")


def summarize_transactions(rows: list[list]) -> list[list]:
    """Aggregate transaction rows into [year, month, currency, total, count, savings].

    Canceled orders are excluded. Rows written before the Status column
    existed have no status and count as completed.
    """
    aggregates: dict[tuple, list] = defaultdict(lambda: [0.0, 0, 0.0])

    for row in rows:
        if len(row) < 4:
            continue
        if len(row) > COL_STATUS and row[COL_STATUS] == STATUS_CANCELED:
            continue
        try:
            year, month = row[COL_DATE][:7].split("-")
        except (ValueError, IndexError):
            continue
        try:
            amount = float(row[COL_AMOUNT])
        except (ValueError, IndexError):
            continue

        currency = row[COL_CURRENCY] or "MXN"
        key = (year, month, currency)
        aggregates[key][0] += amount
        aggregates[key][1] += 1
        try:
            aggregates[key][2] += float(row[COL_SAVINGS])
        except (ValueError, IndexError):
            pass  # no savings recorded for this order

    return [
        [year, month, currency, round(total, 2), count, round(savings, 2)]
        for (year, month, currency), (total, count, savings) in sorted(aggregates.items())
    ]
