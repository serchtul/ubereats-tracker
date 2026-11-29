import argparse
import logging
import os
from pathlib import Path
from dataclasses import dataclass
from typing import Iterable
from dotenv import load_dotenv
from auth import get_credentials
from gmail_client import fetch_uber_eats_emails
from email_parser import parse_order, group_by_order_id, has_order_id, link_by_thread
from sheets_client import SheetsClient, known_message_ids, thread_order_ids
from email_cache import EmailCache
from rate_limit import rate_limit_listener
from config import CACHE_FILE, WRITE_BATCH_SIZE

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


@dataclass
class Totals:
    fetched: int = 0
    parsed: int = 0
    added: int = 0
    updated: int = 0
    skipped: int = 0


class BatchWriter:
    """Collects parsed emails and writes them to the sheet in batches.

    A batch is written when it reaches `batch_size` emails or when Gmail rate
    limits us, whichever comes first: the rate-limit wait is dead time anyway,
    so the pending rows go to the sheet during it.

    Within a batch, an order's emails are merged (latest wins, cancellation always
    wins); across batches, the same rules are applied against the rows already
    written, which upsert_orders keeps current in existing_rows. A batch's emails
    are removed from the cache only after the batch is written.

    Emails without an order ID are held back until the final write: they are
    matched to their order through their Gmail thread, and Gmail lists newest
    first, so an update often arrives a batch before the receipt that carries
    the ID. Holding them until every email of the run has been seen avoids
    writing the update as its own order.
    """

    def __init__(
        self,
        sheets: SheetsClient,
        existing_rows: list[list],
        cache: EmailCache,
        batch_size: int,
        keep_cache: bool = False,
    ):
        self.sheets = sheets
        self.existing_rows = existing_rows
        self.cache = cache
        self.batch_size = batch_size
        self.keep_cache = keep_cache    # leave written emails in the cache (test runs)
        self.totals = Totals()
        self._ids: list[str] = []
        self._orders = []
        self._held_ids: list[str] = []      # emails without an order ID, written at the end
        self._held_orders = []
        self._writing = False

    def add(self, email: dict) -> None:
        self.totals.fetched += 1
        order = parse_order(email)
        if order is not None:
            self.totals.parsed += 1
        if order is not None and not has_order_id(order.order_id):
            self._held_ids.append(email["message_id"])
            self._held_orders.append(order)
            return
        self._ids.append(email["message_id"])
        if order is not None:
            self._orders.append(order)
        if len(self._ids) >= self.batch_size:
            self.flush("batch full")

    def on_rate_limit(self, api: str, wait: float) -> None:
        if api == "Gmail" and self._ids and not self._writing:
            logger.info(f"Gmail rate limited for {wait:.0f}s: writing the {len(self._ids)} pending emails meanwhile")
            self.flush("Gmail rate limit")

    def flush(self, reason: str = "batch full", final: bool = False) -> None:
        """Write the pending batch; the final write also includes the held-back emails."""
        ids = self._ids + (self._held_ids if final else [])
        orders = self._orders + (self._held_orders if final else [])
        if not ids or self._writing:
            return
        self._writing = True
        try:
            linked = link_by_thread(orders, thread_order_ids(self.existing_rows))
            added, updated, skipped = self.sheets.upsert_orders(group_by_order_id(linked), self.existing_rows)
            if not self.keep_cache:
                self.cache.delete(ids)
        finally:
            self._writing = False
        self.totals.added += added
        self.totals.updated += updated
        self.totals.skipped += skipped
        held = f", incl. {len(self._held_ids)} without an order ID" if final and self._held_ids else ""
        logger.info(
            f"Wrote batch of {len(ids)} emails ({reason}{held}): {added} added, {updated} updated, "
            f"{skipped} older/superseded emails recorded ({self.totals.fetched} emails processed so far)"
        )
        self._ids.clear()
        self._orders.clear()
        if final:
            self._held_ids.clear()
            self._held_orders.clear()


def process_in_batches(
    emails: Iterable[dict],
    sheets: SheetsClient,
    existing_rows: list[list],
    cache: EmailCache,
    batch_size: int,
    keep_cache: bool = False,
) -> Totals:
    """Parse emails as they arrive and write them to the sheet in batches (see BatchWriter)."""
    writer = BatchWriter(sheets, existing_rows, cache, batch_size, keep_cache=keep_cache)
    with rate_limit_listener(writer.on_rate_limit):
        for email in emails:
            writer.add(email)
        writer.flush("end of fetch", final=True)

    totals = writer.totals
    logger.info(
        f"Fetched {totals.fetched} emails, parsed {totals.parsed} orders "
        f"({totals.fetched - totals.parsed} failed/skipped)"
    )
    return totals


def parse_args(argv: list[str] | None = None, env_file: str | None = None) -> argparse.Namespace:
    # SPREADSHEET_ID may come from .env (next to main.py, or env_file); variables
    # already set in the environment win over .env, and flags win over both.
    load_dotenv(env_file or Path(__file__).resolve().with_name(".env"))
    parser = argparse.ArgumentParser(description="Uber Eats Gmail → Google Sheets tracker")
    parser.add_argument(
        "--spreadsheet-id", default=os.environ.get("SPREADSHEET_ID"),
        help="Google Sheets spreadsheet ID (default: SPREADSHEET_ID from the environment or .env)",
    )
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    parser.add_argument(
        "--batch-size", type=int, default=WRITE_BATCH_SIZE,
        help=f"Write to the sheet every N fetched emails, or sooner if Gmail rate limits us (default {WRITE_BATCH_SIZE})",
    )
    parser.add_argument(
        "--keep-cache", action="store_true",
        help="Keep fetched emails in the local cache after writing them, so later runs (e.g. after "
             "clearing the sheet) read them from disk instead of Gmail. For test runs; delete "
             f"{CACHE_FILE} to start fresh",
    )
    args = parser.parse_args(argv)
    if not args.spreadsheet_id:
        parser.error("no spreadsheet ID: pass --spreadsheet-id or set SPREADSHEET_ID in .env")
    if args.batch_size < 1:
        parser.error("--batch-size must be at least 1")

    return args


def main() -> None:
    args = parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    # 1. Authenticate
    logger.info("Authenticating with Google...")
    creds = get_credentials()

    # 2. Read what the sheet already has, so emails recorded there aren't fetched again
    sheets = SheetsClient(creds, args.spreadsheet_id)
    sheets.ensure_sheets()
    existing_rows = sheets.read_rows()

    # 3-5. Fetch new emails, parse them as they arrive and write them to the sheet
    #      in batches. Fetched emails stay in a local cache until their batch is
    #      written, so a run that fails partway doesn't download them again.
    logger.info("Fetching Uber Eats emails from Gmail...")
    with EmailCache(CACHE_FILE) as cache:
        emails = fetch_uber_eats_emails(
            creds, skip_message_ids=known_message_ids(existing_rows), cache=cache,
            purge_recorded=not args.keep_cache,
        )
        totals = process_in_batches(emails, sheets, existing_rows, cache, args.batch_size, keep_cache=args.keep_cache)
    added, updated, skipped = totals.added, totals.updated, totals.skipped

    # 6. Rebuild monthly summary
    sheets.rebuild_monthly_summary()

    # 7. Report
    print(
        f"\nDone: {added} added, {updated} updated (tip/price change or cancellation), "
        f"{skipped} older/superseded emails recorded (row already had a newer email or a cancellation)"
    )


if __name__ == "__main__":
    main()
