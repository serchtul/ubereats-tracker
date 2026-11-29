import logging
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from rate_limit import RateLimitedHttpRequest
from google.oauth2.credentials import Credentials
from email_parser import has_order_id
from models import Breakdown, Order, STATUS_ADJUSTED, STATUS_CANCELED, STATUS_COMPLETED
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
    COL_REPLACED_IDS,
    COL_THREAD_ID,
)

logger = logging.getLogger(__name__)

_LAST_COL = chr(ord("A") + len(TRANSACTION_HEADERS) - 1)  # e.g. "Q"
_REPLACED_IDS_COL = chr(ord("A") + COL_REPLACED_IDS)
_SUMMARY_LAST_COL = chr(ord("A") + len(SUMMARY_HEADERS) - 1)


class SheetsClient:
    def __init__(self, creds: Credentials, spreadsheet_id: str):
        self.service = build("sheets", "v4", credentials=creds, requestBuilder=RateLimitedHttpRequest, cache_discovery=False)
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
            try:
                self._sheets_api.batchUpdate(
                    spreadsheetId=self.spreadsheet_id,
                    body={"requests": requests},
                ).execute()
            except HttpError as e:
                # A retry after a dropped connection can find the sheets already created.
                if e.resp.status != 400 or b"already exists" not in (e.content or b""):
                    raise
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
        Updated in place with what was written.
        """
        if existing_rows is None:
            existing_rows = self.read_rows()
        plan = plan_upsert(orders, existing_rows)

        # New rows go at explicit row numbers right after the existing data, not via
        # values.append: if a dropped connection makes us retry, rewriting the same
        # cells is harmless, while a retried append could add the rows twice.
        first_new_row = len(existing_rows) + 1
        if plan.appends:
            self._ensure_row_count(first_new_row + len(plan.appends) - 1)

        data = [
            {
                "range": f"'{SHEET_TRANSACTIONS}'!A{first_new_row}:{_LAST_COL}{first_new_row + len(plan.appends) - 1}",
                "values": plan.appends,
            }
        ] if plan.appends else []
        data += [
            {"range": f"'{SHEET_TRANSACTIONS}'!A{n}:{_LAST_COL}{n}", "values": [row]}
            for n, row in plan.updates
        ] + [
            {"range": f"'{SHEET_TRANSACTIONS}'!{_REPLACED_IDS_COL}{n}", "values": [[cell]]}
            for n, cell in plan.id_updates
        ]
        if data:
            self._sheets_api.values().batchUpdate(
                spreadsheetId=self.spreadsheet_id,
                body={"valueInputOption": "USER_ENTERED", "data": data},
            ).execute()

        # Keep the caller's copy of the sheet current, so a later batch in the same
        # run is planned against what's now in the sheet.
        apply_plan(existing_rows, plan)
        for message_id, reason in plan.skips:
            logger.info(f"Kept existing row instead of email {message_id}: {reason}; recorded it as replaced")
        return len(plan.appends), len(plan.updates), plan.skipped

    def _ensure_row_count(self, rows_needed: int) -> None:
        """Grow the Transactions grid to at least rows_needed rows (a new sheet has
        1,000; writing past the end fails). Sets an absolute row count, so it is
        safe to retry."""
        meta = self._sheets_api.get(
            spreadsheetId=self.spreadsheet_id, fields="sheets.properties"
        ).execute()
        props = next(
            sheet["properties"] for sheet in meta["sheets"]
            if sheet["properties"]["title"] == SHEET_TRANSACTIONS
        )
        current = props.get("gridProperties", {}).get("rowCount", 0)
        if current >= rows_needed:
            return
        self._sheets_api.batchUpdate(
            spreadsheetId=self.spreadsheet_id,
            body={"requests": [{
                "updateSheetProperties": {
                    "properties": {"sheetId": props["sheetId"], "gridProperties": {"rowCount": rows_needed}},
                    "fields": "gridProperties.rowCount",
                }
            }]},
        ).execute()
        logger.info(f"Grew '{SHEET_TRANSACTIONS}' from {current} to {rows_needed} rows")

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
        _text(order.message_id),
        order.status,
    ] + [
        "" if (value := getattr(order.breakdown, name)) is None else value
        for _, name in BREAKDOWN_COLUMNS
    ] + [
        _text(_utc(order.email_date).isoformat(timespec="seconds")),
        _ids_cell(order.replaced_message_ids),
        _text(order.thread_id) if order.thread_id else "",
    ]


def _text(value: str) -> str:
    """Leading apostrophe makes Sheets store the value as text (not a number or
    date), so it reads back verbatim. Matters for all-digit Gmail message IDs."""
    return "'" + value


def _ids_cell(ids) -> str:
    return _text(",".join(sorted(ids))) if ids else ""


def _row_replaced_ids(row: list) -> set[str]:
    return {i for i in _cell(row, COL_REPLACED_IDS).lstrip("'").split(",") if i}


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
    """Gmail message IDs already accounted for: each row's email plus the ones it
    replaced (row 0 is the header)."""
    ids: set[str] = set()
    for row in rows[1:]:
        if _cell(row, COL_MESSAGE_ID):
            ids.add(row[COL_MESSAGE_ID].lstrip("'"))
        ids |= _row_replaced_ids(row)
    return ids


def thread_order_ids(rows: list[list]) -> dict[str, set[str]]:
    """Gmail thread ID -> order IDs recorded for it (row 0 is the header)."""
    result: dict[str, set[str]] = {}
    for row in rows[1:]:
        thread, order_id = _cell(row, COL_THREAD_ID).lstrip("'"), _cell(row, COL_ORDER_ID)
        if thread and has_order_id(order_id):
            result.setdefault(thread, set()).add(order_id)
    return result


@dataclass
class UpsertPlan:
    appends: list[list] = field(default_factory=list)              # rows to add at the bottom
    updates: list[tuple[int, list]] = field(default_factory=list)  # (1-based sheet row, row)
    # Rows that keep their values but must record more replaced message IDs
    id_updates: list[tuple[int, str]] = field(default_factory=list)  # (1-based sheet row, cell)
    # Emails whose order's row was left as is, with why: (message ID, reason)
    skips: list[tuple[str, str]] = field(default_factory=list)

    @property
    def skipped(self) -> int:
        return len(self.skips)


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
        i = index_by_order_id.get(order.order_id)
        email_ids = {order.message_id} | set(order.replaced_message_ids)

        if order.message_id in recorded_messages:
            plan.skips.append((order.message_id, "already in the sheet"))
            if i is not None and email_ids - recorded_messages:
                row = rows[i]
                plan.id_updates.append((i + 1, _ids_cell(_row_replaced_ids(row) | (email_ids - {_cell(row, COL_MESSAGE_ID).lstrip("'")}))))
            continue

        if i is None:
            plan.appends.append(order_to_row(order))
            continue

        row = rows[i]
        row_message_id = _cell(row, COL_MESSAGE_ID).lstrip("'")
        row_replaced = _row_replaced_ids(row)
        if order.status != STATUS_CANCELED:
            row_received = _row_email_received(row)
            older = row_received is not None and _utc(order.email_date) <= row_received
            if _cell(row, COL_STATUS) == STATUS_CANCELED or older:
                # Row stays as is, but remember these emails so they aren't fetched again.
                reason = (
                    f"order {order.order_id} is Canceled in the sheet" if _cell(row, COL_STATUS) == STATUS_CANCELED
                    else f"older than {row_message_id}, already in the row for order {order.order_id}"
                )
                plan.skips.append((order.message_id, reason))
                plan.id_updates.append((i + 1, _ids_cell(row_replaced | email_ids)))
                continue
            # Keep details the recorded email had and this one lacks (e.g. savings).
            order = replace(order, breakdown=order.breakdown.filled_from(_row_breakdown(row)))
            if order.status == STATUS_COMPLETED and _cell(row, COL_STATUS) == STATUS_ADJUSTED:
                order = replace(order, status=STATUS_ADJUSTED)   # price was adjusted earlier
        replaced = (row_replaced | set(order.replaced_message_ids) | {row_message_id}) - {order.message_id, ""}
        order = replace(order, replaced_message_ids=frozenset(replaced))
        plan.updates.append((i + 1, order_to_row(order)))
    return plan


def as_read_back(row: list) -> list:
    """A written row as Sheets returns it: strings, text-marking apostrophe dropped."""
    return [str(c)[1:] if str(c).startswith("'") else str(c) for c in row]


def apply_plan(rows: list[list], plan: UpsertPlan) -> None:
    """Apply a written plan to an in-memory copy of the sheet (header first)."""
    for row in plan.appends:
        rows.append(as_read_back(row))
    for n, row in plan.updates:
        rows[n - 1] = as_read_back(row)
    for n, cell in plan.id_updates:
        row = rows[n - 1]
        row += [""] * (COL_REPLACED_IDS + 1 - len(row))
        row[COL_REPLACED_IDS] = as_read_back([cell])[0]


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
