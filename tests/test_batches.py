import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402
from config import COL_REPLACED_IDS  # noqa: E402
from email_cache import EmailCache  # noqa: E402
from models import Order  # noqa: E402
from sheets_client import apply_plan, plan_upsert  # noqa: E402

HEADER = ["Date"]


def email(message_id: str, order_id: str, amount: float, day: int) -> dict:
    """A fetched email; parse_order is patched to return the attached Order."""
    return {"message_id": message_id, "order": Order(
        date=datetime(2026, 1, 10, 13, 15),
        email_date=datetime(2026, 1, day, 12, 0, tzinfo=timezone.utc),
        restaurant="Café Prueba (Centro)", amount=amount, currency="MXN",
        order_id=order_id, message_id=message_id,
    )}


class FakeSheets:
    """Real planning logic, in-memory sheet, counts writes; can fail on a given write."""

    def __init__(self, fail_on_write: int | None = None):
        self.writes = 0
        self.fail_on_write = fail_on_write

    def upsert_orders(self, orders, existing_rows):
        self.writes += 1
        if self.writes == self.fail_on_write:
            raise ConnectionResetError("connection dropped")
        plan = plan_upsert(orders, existing_rows)
        apply_plan(existing_rows, plan)
        return len(plan.appends), len(plan.updates), plan.skipped


class ProcessInBatchesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = EmailCache(str(Path(self.tmp.name) / "cache.sqlite3"))
        self.addCleanup(self.cache.close)
        patcher = mock.patch.object(main, "parse_order", side_effect=lambda e: e["order"])
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_batches(self, emails, sheets, rows, batch_size=2):
        for e in emails:
            self.cache.put({"message_id": e["message_id"]})   # as the fetcher would
        with self.assertLogs("main", "INFO"):
            return main.process_in_batches(iter(emails), sheets, rows, self.cache, batch_size)

    def test_writes_every_batch_and_clears_cache(self):
        emails = [email(f"m{i}", f"order-{i}", 100.0, 10) for i in range(5)]
        rows = [HEADER]
        sheets = FakeSheets()
        totals = self.run_batches(emails, sheets, rows)
        self.assertEqual(sheets.writes, 3)                     # 2 + 2 + 1
        self.assertEqual((totals.fetched, totals.added), (5, 5))
        self.assertEqual(len(rows), 6)
        self.assertEqual(self.cache.message_ids(), set())

    def test_order_split_across_batches_keeps_newest(self):
        # Gmail lists newest first: E3 lands in batch 1, E1 and E2 in batch 2.
        emails = [
            email("E3", "order-a", 120.0, 12),
            email("x1", "order-b", 50.0, 9),
            email("E2", "order-a", 150.0, 11),
            email("E1", "order-a", 200.0, 10),
        ]
        rows = [HEADER]
        totals = self.run_batches(emails, FakeSheets(), rows)
        order_a = [r for r in rows[1:] if r[4] == "order-a"]
        self.assertEqual(len(order_a), 1)
        self.assertEqual((order_a[0][2], order_a[0][5]), ("120.0", "E3"))
        self.assertEqual(order_a[0][COL_REPLACED_IDS], "E1,E2")   # recorded, not refetched next run
        self.assertEqual((totals.added, totals.updated), (2, 0))

    def test_failed_write_keeps_that_batch_cached(self):
        emails = [email(f"m{i}", f"order-{i}", 100.0, 10) for i in range(4)]
        rows = [HEADER]
        with self.assertRaises(ConnectionResetError):
            self.run_batches(emails, FakeSheets(fail_on_write=2), rows)
        self.assertEqual(len(rows), 3)                                  # batch 1 written
        self.assertEqual(self.cache.message_ids(), {"m2", "m3"})        # batch 2 kept for next run


if __name__ == "__main__":
    unittest.main()
