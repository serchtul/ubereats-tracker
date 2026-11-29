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
            ["2026-01-10 13:15:00", "Café Prueba (Centro)", "15.5", "MXN", "a", "m1", "Adjusted", "12.34"],
            ["2026-01-11 20:00:00", "Taquería Ejemplo - Norte", "0", "MXN", "b", "m2", "Canceled", "5"],
            ["2026-01-12 12:00:00", "Old row without status", "100", "MXN", "c", "m3"],
            ["2026-01-13 12:00:00", "Row with blank savings", "50", "MXN", "d", "m4", "Completed", ""],
        ]
        self.assertEqual(summarize_transactions(rows), [["2026", "01", "MXN", 165.5, 3, 12.34]])


def es(name: str, message_id: str):
    return load(name, "Tu pedido con Uber Eats del lunes por la tarde",
                "Mon, 05 Feb 2026 19:55:00 +0000", message_id)


class BreakdownTest(unittest.TestCase):
    def test_tip_receipt_savings_and_card(self):
        b = tip_receipt().breakdown
        self.assertEqual(b.savings, 12.34)
        self.assertEqual(b.paid_card, 200.00)
        self.assertIsNone(b.paid_uber_money)
        self.assertIsNone(b.tip)  # the "Tip" status label is not a tip amount
        self.assertIsNone(b.subtotal)

    def test_refund_goes_back_as_negative_credits(self):
        b = refund_adjustment().breakdown
        self.assertEqual(b.paid_card, 200.00)
        self.assertEqual(b.paid_uber_credits, -184.50)
        self.assertEqual(b.paid_card + b.paid_uber_credits, refund_adjustment().amount)

    def test_canceled_has_empty_breakdown(self):
        b = canceled().breakdown
        self.assertTrue(all(v is None for v in vars(b).values()))

    def test_spanish_current_layout(self):
        o = es("receipt_es_current", "m-es1")
        self.assertEqual(o.restaurant, "Fonda Ficticia (Sur)")
        self.assertEqual(o.amount, 300.00)
        self.assertEqual(o.date, datetime(2026, 2, 5, 13, 24))
        self.assertEqual(o.breakdown.savings, 20.00)
        self.assertEqual(o.breakdown.paid_uber_money, 300.00)
        self.assertIsNone(o.breakdown.tip)  # "una propina." in prose is not a tip line

    def test_spanish_itemized_layout(self):
        o = es("receipt_es_itemized", "m-es2")
        b = o.breakdown
        self.assertEqual(o.amount, 250.00)
        self.assertEqual(o.date, datetime(2025, 3, 10))
        self.assertEqual(o.restaurant, "Antojitos Inventados y Algo Más WTC")
        self.assertEqual(b.subtotal, 230.00)
        self.assertEqual(b.service_fee, 15.00)
        self.assertEqual(b.delivery_fee, 25.00)
        self.assertIsNone(b.other_fees)
        self.assertEqual(b.tip, 20.00)                  # "Monto extra" is the tip
        self.assertEqual(b.discounts, -40.00)
        self.assertEqual(b.savings, 40.00)
        self.assertEqual(b.paid_card, 250.00)
        items = b.subtotal + b.service_fee + b.delivery_fee + b.tip + b.discounts
        self.assertAlmostEqual(items, o.amount)

    def test_spanish_split_payment(self):
        o = es("receipt_es_split_payment", "m-es3")
        self.assertEqual(o.amount, 180.00)
        self.assertEqual(o.date, datetime(2025, 7, 25))
        self.assertEqual(o.breakdown.paid_uber_money, 130.00)
        self.assertEqual(o.breakdown.paid_uber_credits, 50.00)
        self.assertIsNone(o.breakdown.paid_card)


class SpanishTimeFormatsTest(unittest.TestCase):
    def test_meridiem_variants(self):
        from email_parser import _extract_order_date
        for text in ("23/11/2025 8:53 pm", "23/11/2025 8:53 p.m.", "23/11/2025 , 8:53 p. m.", "23/11/2025 8:53 PM"):
            self.assertEqual(_extract_order_date(text), datetime(2025, 11, 23, 20, 53), text)
        self.assertEqual(_extract_order_date("21/11/2025 11:40 am"), datetime(2025, 11, 21, 11, 40))
        self.assertEqual(_extract_order_date("21/11/2025 12:41 pm"), datetime(2025, 11, 21, 12, 41))
        self.assertEqual(_extract_order_date("21/11/2025 12:05 am"), datetime(2025, 11, 21, 0, 5))


class IsoCurrencyTest(unittest.TestCase):
    def test_amount_written_with_currency_code(self):
        o = es("receipt_es_iso_currency", "m-cad")
        self.assertIsNotNone(o)
        self.assertEqual(o.amount, 42.50)
        self.assertEqual(o.currency, "CAD")
        self.assertEqual(o.restaurant, "Pâtisserie Fictive (Centre)")   # no "y de Uber Eats"
        self.assertEqual(o.date, datetime(2025, 8, 15))
        self.assertEqual(o.breakdown.paid_card, 42.50)

    def test_symbol_receipts_unchanged(self):
        self.assertEqual((tip_receipt().amount, tip_receipt().currency), (200.00, "MXN"))
        self.assertEqual(es("receipt_es_current", "m").currency, "MXN")


class SpanishUpdateTest(unittest.TestCase):
    def test_name_with_periods_is_kept_whole(self):
        o = es("receipt_es_dotted_name", "m-dot")
        self.assertEqual(o.restaurant, "Burger St. Ficticio Jr. (Centro)")
        self.assertEqual((o.amount, o.status), (310.00, STATUS_COMPLETED))

    def test_spanish_price_update(self):
        with self.assertLogs("email_parser", "INFO"):          # no xid in this layout
            o = es("update_es_no_xid", "m-upd")
        self.assertEqual(o.restaurant, "Burger St. Ficticio Jr. (Centro)")
        self.assertEqual((o.amount, o.status), (270.00, STATUS_ADJUSTED))
        self.assertEqual((o.breakdown.paid_card, o.breakdown.paid_uber_credits), (310.00, -40.00))

    def test_total_actualizado_wins_and_total_anterior_is_ignored(self):
        from email_parser import _extract_amount
        flat = "Total anterior $310.00 Total $999.99 Total actualizado $270.00"
        self.assertEqual(_extract_amount(flat), (270.00, "$"))
        self.assertEqual(_extract_amount("Total anterior $310.00 Total $280.00"), (280.00, "$"))


class LinkByThreadTest(unittest.TestCase):
    def receipt_and_update(self, update_thread="thread-1"):
        from dataclasses import replace
        receipt = replace(es("receipt_es_dotted_name", "m-receipt"), thread_id="thread-1")
        with self.assertLogs("email_parser", "INFO"):
            update = es("update_es_no_xid", "m-update")
        from datetime import timedelta
        update = replace(update, thread_id=update_thread, email_date=update.email_date + timedelta(minutes=10))
        return receipt, update

    def test_update_takes_order_id_from_its_thread(self):
        from email_parser import link_by_thread
        receipt, update = self.receipt_and_update()
        with self.assertLogs("email_parser", "INFO") as logs:
            linked = link_by_thread([receipt, update])
        self.assertEqual(linked[1].order_id, receipt.order_id)
        self.assertIn("Linked message m-update", logs.output[0])
        merged = group_by_order_id(linked)
        self.assertEqual(len(merged), 1)
        self.assertEqual((merged[0].amount, merged[0].status), (270.00, STATUS_ADJUSTED))
        self.assertEqual(merged[0].breakdown.savings, 30.00)         # kept from the receipt
        self.assertEqual(merged[0].replaced_message_ids, frozenset({"m-receipt"}))

    def test_links_to_order_already_in_the_sheet(self):
        from email_parser import link_by_thread
        _, update = self.receipt_and_update()
        with self.assertLogs("email_parser", "INFO"):
            linked = link_by_thread([update], known={"thread-1": {"order-from-sheet"}})
        self.assertEqual(linked[0].order_id, "order-from-sheet")

    def test_no_link_when_thread_is_ambiguous_or_missing(self):
        from dataclasses import replace
        from email_parser import link_by_thread
        _, update = self.receipt_and_update(update_thread="thread-2")
        cases = [
            (update, {"thread-2": {"order-a", "order-b"}}, "several orders in its thread"),
            (replace(update, thread_id=""), {}, "no Gmail thread"),
        ]
        for email, known, reason in cases:
            with self.assertLogs("email_parser", "WARNING") as logs:
                linked = link_by_thread([email], known=known)
            self.assertTrue(linked[0].order_id.startswith("MSG-"))
            self.assertIn(reason, logs.output[0])


class ThreadOrderKeyTest(unittest.TestCase):
    """Late-2025 layout: no email of the order has an ID; same thread, same order time."""

    def emails(self, thread="thread-x"):
        from dataclasses import replace
        made = []
        for i, name in enumerate(("receipt_en_no_xid", "refund_en_no_xid", "tip_en_no_xid")):
            with self.assertLogs("email_parser", "INFO"):
                o = load(name, "Your Friday afternoon order with Uber Eats",
                         f"Fri, 28 Nov 2025 19:{31 + i * 5}:00 +0000", f"m-{name}")
            made.append(replace(o, thread_id=thread))
        return made

    def test_receipt_refund_and_tip_receipt_are_one_order(self):
        from email_parser import link_by_thread
        linked = link_by_thread(self.emails())
        self.assertEqual({o.order_id for o in linked}, {"THREAD-thread-x-202511281248"})
        merged = group_by_order_id(linked)
        self.assertEqual(len(merged), 1)
        o = merged[0]
        self.assertEqual((o.amount, o.message_id), (153.00, "m-tip_en_no_xid"))   # newest: tip receipt
        self.assertEqual(o.status, STATUS_ADJUSTED)                                # refund happened
        self.assertEqual(o.restaurant, "Diner Ficticio - Sur")
        self.assertEqual(o.breakdown.savings, 25.00)                                # from the receipt
        self.assertEqual(o.replaced_message_ids, frozenset({"m-receipt_en_no_xid", "m-refund_en_no_xid"}))

    def test_two_orders_in_one_thread_stay_separate(self):
        from dataclasses import replace
        from email_parser import link_by_thread
        receipt = self.emails()[0]
        other = replace(receipt, message_id="m-other", date=datetime(2025, 11, 28, 19, 5))
        linked = link_by_thread([receipt, other])
        self.assertEqual(len({o.order_id for o in linked}), 2)

    def test_has_order_id_excludes_made_up_ids(self):
        from email_parser import has_order_id
        self.assertTrue(has_order_id(ORDER_XID))
        self.assertFalse(has_order_id("MSG-abc"))
        self.assertFalse(has_order_id("THREAD-abc-202511281248"))


class MergeAcrossEmailsTest(unittest.TestCase):
    def test_refund_keeps_savings_from_receipt(self):
        merged = group_by_order_id([tip_receipt(), refund_adjustment()])[0]
        self.assertEqual(merged.amount, 15.50)                  # newest total
        self.assertEqual(merged.breakdown.savings, 12.34)       # only the receipt had it
        self.assertEqual(merged.breakdown.paid_card, 200.00)    # payments: refund email's set
        self.assertEqual(merged.breakdown.paid_uber_credits, -184.50)

    def test_replaced_ids_exclude_the_winning_email(self):
        merged = group_by_order_id([tip_receipt(), refund_adjustment()])[0]
        self.assertEqual(merged.message_id, "msg-refund")
        self.assertEqual(merged.replaced_message_ids, frozenset({"msg-tip"}))
        single = group_by_order_id([tip_receipt()])[0]
        self.assertEqual(single.replaced_message_ids, frozenset())

    def test_payments_are_not_mixed_between_emails(self):
        from models import Breakdown
        newer = Breakdown(paid_uber_money=50.0)
        older = Breakdown(paid_card=200.0, savings=3.0)
        merged = newer.filled_from(older)
        self.assertEqual((merged.paid_uber_money, merged.paid_card, merged.savings), (50.0, None, 3.0))

    def test_payments_taken_from_older_when_newer_has_none(self):
        from models import Breakdown
        merged = Breakdown(savings=1.0).filled_from(Breakdown(paid_card=200.0, paid_uber_credits=-5.0))
        self.assertEqual((merged.paid_card, merged.paid_uber_credits), (200.0, -5.0))

    def test_canceled_order_keeps_empty_breakdown(self):
        cancel = canceled()
        receipt = tip_receipt()
        receipt.order_id = cancel.order_id
        merged = group_by_order_id([receipt, cancel])[0]
        self.assertEqual(merged.status, STATUS_CANCELED)
        self.assertTrue(all(v is None for v in vars(merged.breakdown).values()))


if __name__ == "__main__":
    unittest.main()
