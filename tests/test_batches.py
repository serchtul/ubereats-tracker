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


def rate_limited_gmail_call():
    """Simulates a Gmail request inside the fetch that gets one 429 before succeeding."""
    import httplib2
    from googleapiclient.errors import HttpError
    import rate_limit

    attempts = []

    def call():
        attempts.append(1)
        if len(attempts) == 1:
            raise HttpError(httplib2.Response({"status": 429}), b"{}")
        return "ok"

    return rate_limit.call_with_rate_limit(call, "Gmail", sleep=lambda s: None)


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

    def test_gmail_rate_limit_writes_pending_batch_early(self):
        def fetch():
            for i in range(3):
                yield email(f"m{i}", f"order-{i}", 100.0, 10)
            rate_limited_gmail_call()          # 4th fetch is rate limited
            yield email("m3", "order-3", 100.0, 10)

        for i in range(4):
            self.cache.put({"message_id": f"m{i}"})
        rows = [HEADER]
        sheets = FakeSheets()
        written_before_m3 = []
        real_upsert = sheets.upsert_orders

        def upsert(orders, existing_rows):
            written_before_m3.append([o.message_id for o in orders])
            return real_upsert(orders, existing_rows)

        sheets.upsert_orders = upsert
        with self.assertLogs("main", "INFO") as logs, self.assertLogs("rate_limit", "WARNING"):
            totals = main.process_in_batches(fetch(), sheets, rows, self.cache, batch_size=100)

        self.assertEqual([sorted(b) for b in written_before_m3], [["m0", "m1", "m2"], ["m3"]])
        self.assertEqual(totals.added, 4)
        self.assertEqual(self.cache.message_ids(), set())
        self.assertTrue(any("Gmail rate limit" in line for line in logs.output))

    def test_sheets_rate_limit_does_not_trigger_a_write(self):
        writer = main.BatchWriter(FakeSheets(), [HEADER], self.cache, batch_size=100)
        writer.add(email("m0", "order-0", 100.0, 10))
        writer.on_rate_limit("Sheets", 60.0)
        self.assertEqual(writer.sheets.writes, 0)
        writer.on_rate_limit("Gmail", 60.0)
        self.assertEqual(writer.sheets.writes, 1)

    def test_keep_cache_leaves_written_emails_cached(self):
        emails = [email(f"m{i}", f"order-{i}", 100.0, 10) for i in range(3)]
        for e in emails:
            self.cache.put({"message_id": e["message_id"]})
        rows = [HEADER]
        with self.assertLogs("main", "INFO"):
            main.process_in_batches(iter(emails), FakeSheets(), rows, self.cache, batch_size=2, keep_cache=True)
        self.assertEqual(len(rows), 4)
        self.assertEqual(self.cache.message_ids(), {"m0", "m1", "m2"})

    def test_failed_write_keeps_that_batch_cached(self):
        emails = [email(f"m{i}", f"order-{i}", 100.0, 10) for i in range(4)]
        rows = [HEADER]
        with self.assertRaises(ConnectionResetError):
            self.run_batches(emails, FakeSheets(fail_on_write=2), rows)
        self.assertEqual(len(rows), 3)                                  # batch 1 written
        self.assertEqual(self.cache.message_ids(), {"m2", "m3"})        # batch 2 kept for next run


class ThreadLinkAcrossBatchesTest(unittest.TestCase):
    """Real parsing: a receipt and its ID-less update, written in separate batches."""

    def test_update_in_later_batch_updates_the_receipt_row(self):
        fixtures = Path(__file__).parent / "fixtures"

        def fetched(name, message_id, date_header):
            return {"message_id": message_id, "thread_id": "thread-1", "subject": "Tu pedido con Uber Eats",
                    "date_header": date_header, "body_html": (fixtures / f"{name}.html").read_text()}

        emails = [
            fetched("receipt_es_dotted_name", "m-receipt", "Fri, 14 Nov 2025 03:52:15 +0000"),
            fetched("update_es_no_xid", "m-update", "Fri, 14 Nov 2025 04:02:17 +0000"),
        ]
        with tempfile.TemporaryDirectory() as tmp, EmailCache(str(Path(tmp) / "c.sqlite3")) as cache:
            rows = [HEADER]
            with self.assertLogs(level="INFO") as logs:
                totals = main.process_in_batches(iter(emails), FakeSheets(), rows, cache, batch_size=1)

        self.assertEqual(len(rows), 2)                           # one order, not two
        self.assertEqual((rows[1][2], rows[1][5], rows[1][6]), ("270.0", "m-update", "Adjusted"))
        self.assertEqual(rows[1][COL_REPLACED_IDS], "m-receipt")
        self.assertEqual((totals.added, totals.updated), (1, 1))
        self.assertTrue(any("Linked message m-update" in line for line in logs.output))


class UpdateBeforeReceiptTest(unittest.TestCase):
    """Gmail lists newest first: the ID-less update is fetched a batch before its receipt."""

    def fetched(self, name, message_id, date_header):
        fixtures = Path(__file__).parent / "fixtures"
        return {"message_id": message_id, "thread_id": "thread-1", "subject": "Tu pedido con Uber Eats",
                "date_header": date_header, "body_html": (fixtures / f"{name}.html").read_text()}

    def test_update_fetched_first_still_updates_the_receipt_row(self):
        emails = [
            self.fetched("update_es_no_xid", "m-update", "Fri, 14 Nov 2025 04:02:17 +0000"),
            self.fetched("receipt_es_dotted_name", "m-receipt", "Fri, 14 Nov 2025 03:52:15 +0000"),
        ]
        with tempfile.TemporaryDirectory() as tmp, EmailCache(str(Path(tmp) / "c.sqlite3")) as cache:
            rows = [HEADER]
            with self.assertLogs(level="INFO") as logs:
                main.process_in_batches(iter(emails), FakeSheets(), rows, cache, batch_size=1)

        self.assertEqual(len(rows), 2)                                    # one order
        self.assertEqual((rows[1][2], rows[1][4], rows[1][5]), ("270.0", "66666666-7777-5888-8999-aaaaaaaaaaaa", "m-update"))
        self.assertEqual(rows[1][COL_REPLACED_IDS], "m-receipt")
        self.assertTrue(any("Linked message m-update" in line for line in logs.output))

    def test_held_emails_stay_cached_until_the_final_write(self):
        emails = [
            self.fetched("update_es_no_xid", "m-update", "Fri, 14 Nov 2025 04:02:17 +0000"),
            self.fetched("receipt_es_dotted_name", "m-receipt", "Fri, 14 Nov 2025 03:52:15 +0000"),
        ]
        with tempfile.TemporaryDirectory() as tmp, EmailCache(str(Path(tmp) / "c.sqlite3")) as cache:
            for e in emails:
                cache.put(e)
            with self.assertLogs(level="INFO"), self.assertRaises(ConnectionResetError):
                main.process_in_batches(iter(emails), FakeSheets(fail_on_write=2), [HEADER], cache, batch_size=1)
            self.assertEqual(cache.message_ids(), {"m-update"})   # receipt's batch written; update held


class ThreadKeyAcrossBatchesTest(unittest.TestCase):
    """Real parsing: receipt, refund and tip receipt without IDs, one per batch."""

    def test_one_row_with_newest_total(self):
        fixtures = Path(__file__).parent / "fixtures"
        emails = [
            {"message_id": f"m{i}", "thread_id": "thread-x", "subject": "Your Friday afternoon order with Uber Eats",
             "date_header": f"Fri, 28 Nov 2025 19:{31 + i * 5}:00 +0000",
             "body_html": (fixtures / f"{name}.html").read_text()}
            for i, name in enumerate(("receipt_en_no_xid", "refund_en_no_xid", "tip_en_no_xid"))
        ]
        with tempfile.TemporaryDirectory() as tmp, EmailCache(str(Path(tmp) / "c.sqlite3")) as cache:
            rows = [HEADER]
            with self.assertLogs(level="INFO"):
                totals = main.process_in_batches(iter(emails), FakeSheets(), rows, cache, batch_size=1)

        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[1][2], rows[1][4], rows[1][5], rows[1][6]),
                         ("153.0", "THREAD-thread-x-202511281248", "m2", "Adjusted"))
        self.assertEqual(rows[1][COL_REPLACED_IDS], "m0,m1")
        self.assertEqual((totals.added, totals.updated), (1, 0))   # all held for the final write


if __name__ == "__main__":
    unittest.main()
