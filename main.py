import argparse
import logging
from dataclasses import dataclass
from typing import Iterable
from auth import get_credentials
from gmail_client import fetch_uber_eats_emails
from email_parser import parse_order, group_by_order_id
from sheets_client import SheetsClient, known_message_ids
from email_cache import EmailCache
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


def process_in_batches(
    emails: Iterable[dict],
    sheets: SheetsClient,
    existing_rows: list[list],
    cache: EmailCache,
    batch_size: int,
) -> Totals:
    """Parse emails as they arrive and write every `batch_size` of them to the sheet.

    Within a batch, an order's emails are merged (latest wins, cancellation always
    wins); across batches, the same rules are applied against the rows already
    written, which upsert_orders keeps current in existing_rows. A batch's emails
    are removed from the cache only after the batch is written.
    """
    totals = Totals()
    batch_ids: list[str] = []
    batch_orders = []

    def flush() -> None:
        if not batch_ids:
            return
        orders = group_by_order_id(batch_orders)
        added, updated, skipped = sheets.upsert_orders(orders, existing_rows)
        cache.delete(batch_ids)
        totals.added += added
        totals.updated += updated
        totals.skipped += skipped
        logger.info(
            f"Wrote batch of {len(batch_ids)} emails: {added} added, {updated} updated, {skipped} skipped "
            f"({totals.fetched} emails processed so far)"
        )
        batch_ids.clear()
        batch_orders.clear()

    for email in emails:
        totals.fetched += 1
        batch_ids.append(email["message_id"])
        if (order := parse_order(email)) is not None:
            totals.parsed += 1
            batch_orders.append(order)
        if len(batch_ids) >= batch_size:
            flush()
    flush()

    logger.info(
        f"Fetched {totals.fetched} emails, parsed {totals.parsed} orders "
        f"({totals.fetched - totals.parsed} failed/skipped)"
    )
    return totals


def main() -> None:
    parser = argparse.ArgumentParser(description="Uber Eats Gmail → Google Sheets tracker")
    parser.add_argument("--spreadsheet-id", required=True, help="Google Sheets spreadsheet ID")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args()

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
        emails = fetch_uber_eats_emails(creds, skip_message_ids=known_message_ids(existing_rows), cache=cache)
        totals = process_in_batches(emails, sheets, existing_rows, cache, WRITE_BATCH_SIZE)
    added, updated, skipped = totals.added, totals.updated, totals.skipped

    # 6. Rebuild monthly summary
    sheets.rebuild_monthly_summary()

    # 7. Report
    print(f"\nDone: {added} added, {updated} updated (tip/price change or cancellation), {skipped} skipped")


if __name__ == "__main__":
    main()
