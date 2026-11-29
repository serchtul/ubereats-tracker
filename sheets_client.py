import logging
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from googleapiclient.discovery import build
from rate_limit import RateLimitedHttpRequest
from google.oauth2.credentials import Credentials
from models import Breakdown, Order, STATUS_CANCELED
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
    COL_EMAIL_RECEIVED,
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

    def read_rows(self) -> list[list]:
        """All Transactions values, header row included."""
        result = self._sheets_api.values().get(
            spreadsheetId=self.spreadsheet_id,
            range=f"'{SHEET_TRANSACTIONS}'!A:{_LAST_COL}",
        ).execute()
        return result.get("values", [])

    # -------------------------------------------------------------------------
    # Upsert
    # -------------------------------------------------------------------------

    def upsert_orders(self, orders: list[Order], existing_rows: list[list] | None = None) -> tuple[int, int, int]:
        """Write all changes in at most two requests (one append, one batch update),
        instead of one request per row, which would hit the 60 writes/min quota.

        existing_rows: the sheet as read earlier in this run (read again if omitted).
        """
        if existing_rows is None:
            existing_rows = self.read_rows()
        plan = plan_upsert(orders, existing_rows)

        if plan.appends:
            self._sheets_api.values().append(
                spreadsheetId=self.spreadsheet_id,
                range=f"'{SHEET_TRANSACTIONS}'!A:{_LAST_COL}",
                valueInputOption="USER_ENTERED",
                insertDataOption="INSERT_ROWS",
                body={"values": plan.appends},
            ).execute()

        if plan.updates:
            self._sheets_api.values().batchUpdate(
                spreadsheetId=self.spreadsheet_id,
                body={
                    "valueInputOption": "USER_ENTERED",
                    "data": [
                        {"range": f"'{SHEET_TRANSACTIONS}'!A{n}:{_LAST_COL}{n}", "values": [row]}
                        for n, row in plan.updates
                    ],
                },
            ).execute()

        return len(plan.appends), len(plan.updates), plan.skipped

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




def order_to_row(order: Order) -> list:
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
    ] + [
        # Leading apostrophe keeps Sheets from turning it into a date, so it reads back verbatim.
        "'" + _utc(order.email_date).isoformat(timespec="seconds"),
    ]


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _cell(row: list, col: int) -> str:
    return row[col] if len(row) > col else ""


def _row_email_received(row: list) -> datetime | None:
    try:
        return _utc(datetime.fromisoformat(_cell(row, COL_EMAIL_RECEIVED).lstrip("'")))
    except ValueError:
        return None  # rows written before this column existed


def _row_breakdown(row: list) -> Breakdown:
    """Breakdown values as recorded in a sheet row (blank cells -> None)."""
    values = {}
    for offset, (_, name) in enumerate(BREAKDOWN_COLUMNS):
        try:
            values[name] = float(_cell(row, COL_SAVINGS + offset).replace(",", ""))
        except ValueError:
            values[name] = None
    return Breakdown(**values)


def known_message_ids(rows: list[list]) -> set[str]:
    """Gmail message IDs already recorded (row 0 is the header)."""
    return {row[COL_MESSAGE_ID] for row in rows[1:] if _cell(row, COL_MESSAGE_ID)}


@dataclass
class UpsertPlan:
    appends: list[list] = field(default_factory=list)              # rows to add at the bottom
    updates: list[tuple[int, list]] = field(default_factory=list)  # (1-based sheet row, row)
    skipped: int = 0


def plan_upsert(orders: list[Order], rows: list[list]) -> UpsertPlan:
    """Decide what to write without touching the API.

    rows: the sheet's current values, header first (so sheet row number = index + 1).

    Runs only fetch emails not yet in the sheet, so the "latest email wins,
    cancellation always wins" rules are checked against the recorded row too:
    an existing row is replaced only by a newer email or by a cancellation, and
    a canceled row is never replaced by a non-cancellation.
    """
    index_by_order_id = {
        row[COL_ORDER_ID]: i for i, row in enumerate(rows) if i > 0 and _cell(row, COL_ORDER_ID)
    }
    recorded_messages = known_message_ids(rows)

    plan = UpsertPlan()
    for order in orders:
        if order.message_id in recorded_messages:
            plan.skipped += 1
            continue

        i = index_by_order_id.get(order.order_id)
        if i is None:
            plan.appends.append(order_to_row(order))
            continue

        row = rows[i]
        if order.status != STATUS_CANCELED:
            row_received = _row_email_received(row)
            older = row_received is not None and _utc(order.email_date) <= row_received
            if _cell(row, COL_STATUS) == STATUS_CANCELED or older:
                plan.skipped += 1
                continue
            # Keep details the recorded email had and this one lacks (e.g. savings).
            order = replace(order, breakdown=order.breakdown.filled_from(_row_breakdown(row)))
        plan.updates.append((i + 1, order_to_row(order)))
    return plan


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
