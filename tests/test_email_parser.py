"""Parser tests against trimmed copies of real Uber Eats emails (all data is dummy)."""
import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from email_parser import parse_order, group_by_order_id  # noqa: E402
from models import STATUS_ADJUSTED, STATUS_CANCELED, STATUS_COMPLETED  # noqa: E402
from sheets_client import summarize_transactions  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
ORDER_XID = "11111111-2222-5333-8444-555555555555"


def load(name: str, subject: str, date_header: str, message_id: str | None = None):
    return parse_order({
        "message_id": message_id or name,
        "subject": subject,
        "date_header": date_header,
        "body_html": (FIXTURES / f"{name}.html").read_text(),
    })


def tip_receipt():
    return load("tip_receipt", "Your Saturday afternoon order with Uber Eats",
                "Sat, 10 Jan 2026 21:30:00 +0000", "msg-tip")


def refund_adjustment():
    return load("refund_adjustment", "Your Saturday afternoon order with Uber Eats",
                "Sun, 11 Jan 2026 15:00:00 +0000", "msg-refund")


def canceled():
    return load("canceled", "Your order from Taquería Ejemplo - Norte has been canceled",
                "Mon, 12 Jan 2026 04:00:00 +0000", "msg-cancel")


class TipReceiptTest(unittest.TestCase):
    def test_parses_receipt(self):
        o = tip_receipt()
        self.assertIsNotNone(o)
        self.assertEqual(o.restaurant, "Café Prueba (Centro)")
        self.assertEqual(o.amount, 200.00)          # not the MX$12.34 savings line
        self.assertEqual(o.currency, "MXN")
        self.assertEqual(o.order_id, ORDER_XID)
        self.assertEqual(o.status, STATUS_COMPLETED)
        self.assertEqual(o.date, datetime(2026, 1, 10, 13, 15))


class RefundAdjustmentTest(unittest.TestCase):
    def test_uses_new_total(self):
        o = refund_adjustment()
        self.assertIsNotNone(o)
        self.assertEqual(o.amount, 15.50)
        self.assertEqual(o.status, STATUS_ADJUSTED)
        self.assertEqual(o.restaurant, "Café Prueba (Centro)")

    def test_same_order_id_as_receipt(self):
        self.assertEqual(refund_adjustment().order_id, tip_receipt().order_id)

    def test_keeps_original_order_date(self):
        # The email arrived the next day; the order date must not move.
        self.assertEqual(refund_adjustment().date, datetime(2026, 1, 10, 13, 15))

    def test_adjustment_replaces_receipt_regardless_of_input_order(self):
        for emails in ([tip_receipt(), refund_adjustment()], [refund_adjustment(), tip_receipt()]):
            merged = group_by_order_id(emails)
            self.assertEqual(len(merged), 1)
            self.assertEqual(merged[0].amount, 15.50)
            self.assertEqual(merged[0].message_id, "msg-refund")


class CanceledTest(unittest.TestCase):
    def test_parses_cancellation(self):
        o = canceled()
        self.assertIsNotNone(o)
        self.assertEqual(o.status, STATUS_CANCELED)
        self.assertEqual(o.restaurant, "Taquería Ejemplo - Norte")  # dash kept in name
        self.assertEqual(o.amount, 0.0)
        self.assertEqual(o.order_id, "99999999-8888-4777-a666-000000000000")

    def test_cancellation_wins_even_if_older(self):
        later = tip_receipt()
        later.order_id = canceled().order_id
        later.email_date = datetime(2030, 1, 1, tzinfo=later.email_date.tzinfo)
        merged = group_by_order_id([canceled(), later])
        self.assertEqual(merged[0].status, STATUS_CANCELED)


class SummaryTest(unittest.TestCase):
    def test_excludes_canceled_and_counts_legacy_rows(self):
        rows = [
            ["2026-01-10 13:15:00", "Café Prueba (Centro)", "15.5", "MXN", "a", "m1", "Adjusted"],
            ["2026-01-11 20:00:00", "Taquería Ejemplo - Norte", "0", "MXN", "b", "m2", "Canceled"],
            ["2026-01-12 12:00:00", "Old row without status", "100", "MXN", "c", "m3"],
        ]
        self.assertEqual(summarize_transactions(rows), [["2026", "01", "MXN", 115.5, 2]])


if __name__ == "__main__":
    unittest.main()
