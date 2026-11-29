import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import Order  # noqa: E402
from models import Breakdown, STATUS_CANCELED  # noqa: E402
from config import BREAKDOWN_COLUMNS, COL_SAVINGS  # noqa: E402
from sheets_client import SheetsClient, known_message_ids, order_to_row, plan_upsert  # noqa: E402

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
    """The row the sheet returns for an order written earlier (apostrophe stripped)."""
    row = order_to_row(o)
    row[-1] = row[-1].lstrip("'")
    return [str(c) for c in row]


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
        self.assertEqual((sheet_row, row[2], row[5]), (3, 15.5, "msg-b2"))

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

    def test_known_message_ids(self):
        rows = [HEADER, recorded(order("order-a", "msg-a")), ["short row"], recorded(order("order-b", "msg-b"))]
        self.assertEqual(known_message_ids(rows), {"msg-a", "msg-b"})

    def test_row_cells(self):
        row = order_to_row(order("order-a", "msg-a"))
        self.assertEqual(row[:7], ["2026-01-10 13:15:00", "Café Prueba (Centro)", 100.0, "MXN", "order-a", "msg-a", "Completed"])
        self.assertTrue(all(cell == "" for cell in row[7:-1]))
        self.assertEqual(row[-1], "'2026-01-10T21:30:00+00:00")


class UpsertRequestCountTest(unittest.TestCase):
    def make_client(self, existing_values: list[list]) -> tuple[SheetsClient, mock.MagicMock]:
        client = object.__new__(SheetsClient)   # skip __init__ (no credentials needed)
        client.spreadsheet_id = "dummy"
        api = mock.MagicMock()
        api.values().get().execute.return_value = {"values": existing_values}
        client._sheets_api = api
        return client, api

    def test_many_orders_take_two_write_requests(self):
        existing = [HEADER, ["2026-01-01", "x", "1", "MXN", "order-0", "msg-0"]]
        client, api = self.make_client(existing)
        orders = [order("order-0", "msg-0-new")] + [order(f"order-{i}", f"msg-{i}") for i in range(1, 501)]

        added, updated, skipped = client.upsert_orders(orders)

        self.assertEqual((added, updated, skipped), (500, 1, 0))
        append_calls = [c for c in api.values().append.call_args_list if c.kwargs]
        batch_calls = [c for c in api.values().batchUpdate.call_args_list if c.kwargs]
        self.assertEqual(len(append_calls), 1)
        self.assertEqual(len(append_calls[0].kwargs["body"]["values"]), 500)
        self.assertEqual(len(batch_calls), 1)
        data = batch_calls[0].kwargs["body"]["data"]
        self.assertEqual(len(data), 1)
        self.assertTrue(data[0]["range"].endswith("!A2:R2"))
        api.values().update.assert_not_called()

    def test_nothing_new_makes_no_writes(self):
        client, api = self.make_client([["Date"], ["2026-01-01", "x", "1", "MXN", "order-0", "msg-0"]])
        self.assertEqual(client.upsert_orders([order("order-0", "msg-0")]), (0, 0, 1))
        self.assertFalse([c for c in api.values().append.call_args_list if c.kwargs])
        self.assertFalse([c for c in api.values().batchUpdate.call_args_list if c.kwargs])


if __name__ == "__main__":
    unittest.main()
