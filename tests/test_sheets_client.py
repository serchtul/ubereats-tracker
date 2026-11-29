import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from models import Order  # noqa: E402
from sheets_client import SheetsClient, plan_upsert, order_to_row  # noqa: E402


def order(order_id: str, message_id: str, amount: float = 100.0) -> Order:
    return Order(
        date=datetime(2026, 1, 10, 13, 15),
        email_date=datetime(2026, 1, 10, 21, 30, tzinfo=timezone.utc),
        restaurant="Café Prueba (Centro)",
        amount=amount,
        currency="MXN",
        order_id=order_id,
        message_id=message_id,
    )


class PlanUpsertTest(unittest.TestCase):
    def test_add_update_skip(self):
        existing_rows = {"order-a": 1, "order-b": 2}   # sheet rows 2 and 3
        seen_messages = {"msg-a"}
        orders = [
            order("order-a", "msg-a"),                 # already recorded -> skip
            order("order-b", "msg-b2", amount=15.5),   # new email, known order -> update row 3
            order("order-c", "msg-c"),                 # new order -> append
            order("order-d", "msg-d"),                 # new order -> append
        ]
        plan = plan_upsert(orders, existing_rows, seen_messages)
        self.assertEqual(plan.skipped, 1)
        self.assertEqual([r[4] for r in plan.appends], ["order-c", "order-d"])
        self.assertEqual(len(plan.updates), 1)
        sheet_row, row = plan.updates[0]
        self.assertEqual((sheet_row, row[2], row[5]), (3, 15.5, "msg-b2"))

    def test_blank_breakdown_cells(self):
        row = order_to_row(order("order-a", "msg-a"))
        self.assertEqual(row[:7], ["2026-01-10 13:15:00", "Café Prueba (Centro)", 100.0, "MXN", "order-a", "msg-a", "Completed"])
        self.assertTrue(all(cell == "" for cell in row[7:]))


class UpsertRequestCountTest(unittest.TestCase):
    def make_client(self, existing_values: list[list]) -> tuple[SheetsClient, mock.MagicMock]:
        client = object.__new__(SheetsClient)   # skip __init__ (no credentials needed)
        client.spreadsheet_id = "dummy"
        api = mock.MagicMock()
        api.values().get().execute.return_value = {"values": existing_values}
        client._sheets_api = api
        return client, api

    def test_many_orders_take_two_write_requests(self):
        header = ["Date"]
        existing = [header, ["2026-01-01", "x", "1", "MXN", "order-0", "msg-0"]]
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
        self.assertTrue(data[0]["range"].endswith("!A2:Q2"))
        api.values().update.assert_not_called()

    def test_nothing_new_makes_no_writes(self):
        client, api = self.make_client([["Date"], ["2026-01-01", "x", "1", "MXN", "order-0", "msg-0"]])
        self.assertEqual(client.upsert_orders([order("order-0", "msg-0")]), (0, 0, 1))
        self.assertFalse([c for c in api.values().append.call_args_list if c.kwargs])
        self.assertFalse([c for c in api.values().batchUpdate.call_args_list if c.kwargs])


if __name__ == "__main__":
    unittest.main()
