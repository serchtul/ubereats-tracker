import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import Order  # noqa: E402
from models import Breakdown, STATUS_CANCELED  # noqa: E402
from config import (  # noqa: E402
    BREAKDOWN_COLUMNS, COL_EMAIL_RECEIVED, COL_REPLACED_IDS, COL_SAVINGS, COL_THREAD_ID,
)
from email_parser import group_by_order_id  # noqa: E402
from sheets_client import (  # noqa: E402
    SheetsClient, apply_plan, as_read_back, known_message_ids, order_to_row, plan_upsert,
)

HEADER = ["Date"]


def order(order_id: str, message_id: str, amount: float = 100.0, day: int = 10, status: str = "Completed") -> Order:
    return Order(
        date=datetime(2026, 1, 10, 13, 15),
        email_date=datetime(2026, 1, day, 21, 30, tzinfo=timezone.utc),
        status=status,
        restaurant="Café Prueba (Centro)",
        amount=amount,
        currency="MXN",
        order_id=order_id,
        message_id=message_id,
    )


def recorded(o: Order) -> list:
    """The row the sheet returns for an order written earlier."""
    return as_read_back(order_to_row(o))


class PlanUpsertTest(unittest.TestCase):
    def test_add_update_skip(self):
        rows = [HEADER, recorded(order("order-a", "msg-a")), recorded(order("order-b", "msg-b"))]
        orders = [
            order("order-a", "msg-a"),                         # already recorded -> skip
            order("order-b", "msg-b2", amount=15.5, day=11),   # newer email, known order -> update row 3
            order("order-c", "msg-c"),                         # new order -> append
            order("order-d", "msg-d"),                         # new order -> append
        ]
        plan = plan_upsert(orders, rows)
        self.assertEqual(plan.skipped, 1)
        self.assertEqual([r[4] for r in plan.appends], ["order-c", "order-d"])
        self.assertEqual(len(plan.updates), 1)
        sheet_row, row = plan.updates[0]
        self.assertEqual((sheet_row, row[2], row[5]), (3, 15.5, "'msg-b2"))

    def test_older_email_does_not_overwrite_newer_row(self):
        rows = [HEADER, recorded(order("order-a", "msg-refund", amount=15.5, day=11))]
        plan = plan_upsert([order("order-a", "msg-receipt", amount=200.0, day=10)], rows)
        self.assertEqual((plan.appends, plan.updates, plan.skipped), ([], [], 1))

    def test_canceled_row_is_not_overwritten(self):
        rows = [HEADER, recorded(order("order-a", "msg-cancel", amount=0.0, day=10, status=STATUS_CANCELED))]
        plan = plan_upsert([order("order-a", "msg-late-receipt", day=12)], rows)
        self.assertEqual((plan.updates, plan.skipped), ([], 1))

    def test_cancellation_overwrites_even_if_older(self):
        rows = [HEADER, recorded(order("order-a", "msg-receipt", day=12))]
        plan = plan_upsert([order("order-a", "msg-cancel", amount=0.0, day=10, status=STATUS_CANCELED)], rows)
        self.assertEqual(len(plan.updates), 1)
        self.assertEqual(plan.updates[0][1][6], STATUS_CANCELED)

    def test_legacy_row_without_email_date_is_updated(self):
        rows = [HEADER, ["2026-01-10 13:15:00", "x", "200", "MXN", "order-a", "msg-old", "Completed"]]
        plan = plan_upsert([order("order-a", "msg-new", amount=15.5)], rows)
        self.assertEqual(len(plan.updates), 1)

    def test_update_keeps_breakdown_details_from_row(self):
        older = order("order-a", "msg-receipt", amount=200.0, day=10)
        older.breakdown = Breakdown(savings=12.34, paid_card=200.0, tip=20.0)
        newer = order("order-a", "msg-refund", amount=15.5, day=11)
        newer.breakdown = Breakdown(paid_card=200.0, paid_uber_credits=-184.5)

        plan = plan_upsert([newer], [HEADER, recorded(older)])

        row = plan.updates[0][1]
        cols = {name: row[COL_SAVINGS + i] for i, (_, name) in enumerate(BREAKDOWN_COLUMNS)}
        self.assertEqual(row[2], 15.5)
        self.assertEqual(cols["savings"], 12.34)
        self.assertEqual(cols["tip"], 20.0)
        self.assertEqual((cols["paid_card"], cols["paid_uber_credits"]), (200.0, -184.5))

    def test_skip_reasons(self):
        older_row = [HEADER, recorded(order("order-a", "msg-tip", day=11))]
        plan = plan_upsert([order("order-a", "msg-receipt", day=10)], older_row)
        self.assertEqual(plan.skips, [("msg-receipt", "older than msg-tip, already in the row for order order-a")])

        canceled_row = [HEADER, recorded(order("order-a", "msg-cancel", amount=0.0, status=STATUS_CANCELED))]
        plan = plan_upsert([order("order-a", "msg-late", day=12)], canceled_row)
        self.assertEqual(plan.skips, [("msg-late", "order order-a is Canceled in the sheet")])

        plan = plan_upsert([order("order-a", "msg-tip", day=11)], older_row)
        self.assertEqual(plan.skips, [("msg-tip", "already in the sheet")])

    def test_known_message_ids(self):
        rows = [HEADER, recorded(order("order-a", "msg-a")), ["short row"], recorded(order("order-b", "msg-b"))]
        self.assertEqual(known_message_ids(rows), {"msg-a", "msg-b"})

    def test_row_cells(self):
        row = order_to_row(order("order-a", "msg-a"))
        self.assertEqual(row[:7], ["2026-01-10 13:15:00", "Café Prueba (Centro)", 100.0, "MXN", "order-a", "'msg-a", "Completed"])
        self.assertTrue(all(cell == "" for cell in row[7:COL_EMAIL_RECEIVED]))
        self.assertEqual(row[COL_EMAIL_RECEIVED], "'2026-01-10T21:30:00+00:00")
        self.assertEqual(row[COL_REPLACED_IDS], "")  # no replaced emails
        self.assertEqual(row[COL_THREAD_ID], "")     # no thread recorded


class FakeSheet:
    """Applies upsert plans the way Sheets would, to replay several runs."""

    def __init__(self):
        self.rows = [HEADER]

    def run(self, inbox: list[Order]) -> list[str]:
        """One tool run over the inbox; returns the message IDs it had to fetch."""
        skip = known_message_ids(self.rows)
        fetched = [o for o in inbox if o.message_id not in skip]
        apply_plan(self.rows, plan_upsert(group_by_order_id(fetched), self.rows))
        return sorted(o.message_id for o in fetched)


class MultipleEmailsPerOrderTest(unittest.TestCase):
    """Order completed (E1), then updated twice (E2, E3)."""

    def emails(self):
        return [
            order("order-a", "E1", amount=200.0, day=10),
            order("order-a", "E2", amount=150.0, day=11),
            order("order-a", "E3", amount=120.0, day=12),
        ]

    def test_all_emails_before_first_run(self):
        sheet = FakeSheet()
        self.assertEqual(sheet.run(self.emails()), ["E1", "E2", "E3"])
        self.assertEqual(sheet.run(self.emails()), [])   # superseded E1, E2 not refetched
        self.assertEqual(len(sheet.rows), 2)
        self.assertEqual((sheet.rows[1][2], sheet.rows[1][5]), ("120.0", "E3"))

    def test_emails_arrive_between_runs(self):
        sheet = FakeSheet()
        e1, e2, e3 = self.emails()
        self.assertEqual(sheet.run([e1]), ["E1"])
        self.assertEqual(sheet.run([e1, e2]), ["E2"])
        self.assertEqual(sheet.run([e1, e2, e3]), ["E3"])
        self.assertEqual(sheet.run([e1, e2, e3]), [])
        self.assertEqual((sheet.rows[1][2], sheet.rows[1][5]), ("120.0", "E3"))
        self.assertEqual(sheet.rows[1][COL_REPLACED_IDS], "E1,E2")

    def test_late_older_email_is_recorded_and_not_refetched(self):
        sheet = FakeSheet()
        e1, e2, e3 = self.emails()
        sheet.run([e1, e3])                               # E2 missing (e.g. fetch failed)
        self.assertEqual(sheet.run([e1, e2, e3]), ["E2"])  # E2 shows up, older than E3
        self.assertEqual(sheet.rows[1][5], "E3")           # row unchanged
        self.assertEqual(sheet.run([e1, e2, e3]), [])      # and E2 is now recorded

    def test_rows_from_before_replaced_ids_column(self):
        e1, e2, e3 = self.emails()
        sheet = FakeSheet()
        sheet.rows.append(recorded(e3)[:COL_REPLACED_IDS])  # legacy row: no replaced-IDs cell
        self.assertEqual(sheet.run([e1, e2, e3]), ["E1", "E2"])
        self.assertEqual(sheet.run([e1, e2, e3]), [])


class UpsertRequestCountTest(unittest.TestCase):
    def make_client(self, existing_values: list[list], row_count: int = 1000) -> tuple[SheetsClient, mock.MagicMock]:
        client = object.__new__(SheetsClient)   # skip __init__ (no credentials needed)
        client.spreadsheet_id = "dummy"
        api = mock.MagicMock()
        api.values().get().execute.return_value = {"values": existing_values}
        api.get().execute.return_value = {"sheets": [
            {"properties": {"title": "Monthly Summary", "sheetId": 7, "gridProperties": {"rowCount": 1000}}},
            {"properties": {"title": "Transactions", "sheetId": 3, "gridProperties": {"rowCount": row_count}}},
        ]}
        client._sheets_api = api
        return client, api

    @staticmethod
    def calls(method) -> list:
        return [c for c in method.call_args_list if c.kwargs]

    def test_many_orders_take_one_write_request(self):
        existing = [HEADER, ["2026-01-01", "x", "1", "MXN", "order-0", "msg-0"]]
        client, api = self.make_client(existing)
        orders = [order("order-0", "msg-0-new")] + [order(f"order-{i}", f"msg-{i}") for i in range(1, 501)]

        added, updated, skipped = client.upsert_orders(orders)

        self.assertEqual((added, updated, skipped), (500, 1, 0))
        writes = self.calls(api.values().batchUpdate)
        self.assertEqual(len(writes), 1)
        data = writes[0].kwargs["body"]["data"]
        self.assertTrue(data[0]["range"].endswith("!A3:T502"))   # new rows right after row 2
        self.assertEqual(len(data[0]["values"]), 500)
        self.assertTrue(data[1]["range"].endswith("!A2:T2"))     # updated row
        api.values().append.assert_not_called()                  # append isn't safe to retry
        self.assertEqual(self.calls(api.batchUpdate), [])        # 1,000 rows is enough

    def test_grows_grid_before_writing_past_it(self):
        existing = [HEADER] + [["2026-01-01", "x", "1", "MXN", f"old-{i}", f"m-{i}"] for i in range(998)]
        client, api = self.make_client(existing, row_count=1000)
        client.upsert_orders([order(f"order-{i}", f"msg-{i}") for i in range(5)])

        grow = self.calls(api.batchUpdate)
        self.assertEqual(len(grow), 1)
        props = grow[0].kwargs["body"]["requests"][0]["updateSheetProperties"]
        self.assertEqual(props["properties"], {"sheetId": 3, "gridProperties": {"rowCount": 1004}})
        data = self.calls(api.values().batchUpdate)[0].kwargs["body"]["data"]
        self.assertTrue(data[0]["range"].endswith("!A1000:T1004"))

    def test_each_skip_is_logged_with_its_message_id(self):
        client, api = self.make_client([HEADER, recorded(order("order-a", "msg-tip", day=11))])
        with self.assertLogs("sheets_client", "INFO") as logs:
            client.upsert_orders([order("order-a", "msg-receipt", day=10)])
        self.assertIn(
            "Kept existing row instead of email msg-receipt: older than msg-tip, already in the row "
            "for order order-a; recorded it as replaced",
            logs.output[-1],
        )

    def test_nothing_new_makes_no_writes(self):
        client, api = self.make_client([HEADER, ["2026-01-01", "x", "1", "MXN", "order-0", "msg-0"]])
        self.assertEqual(client.upsert_orders([order("order-0", "msg-0")]), (0, 0, 1))
        self.assertEqual(self.calls(api.values().batchUpdate), [])
        self.assertEqual(self.calls(api.batchUpdate), [])


if __name__ == "__main__":
    unittest.main()
