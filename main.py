import argparse
import logging
from auth import get_credentials
from gmail_client import fetch_uber_eats_emails
from email_parser import parse_order, group_by_order_id
from sheets_client import SheetsClient, known_message_ids
from email_cache import EmailCache
from config import CACHE_FILE

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)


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

    # 3-4. Fetch new emails and parse each one as it arrives, keeping only the
    #      small parsed Order so each email body can be freed before the next fetch.
    #      Fetched emails are also kept in a local cache until they reach the sheet,
    #      so a run that fails partway doesn't have to download them again.
    logger.info("Fetching Uber Eats emails from Gmail...")
    with EmailCache(CACHE_FILE) as cache:
        parsed = []
        processed_ids = []
        emails = fetch_uber_eats_emails(creds, skip_message_ids=known_message_ids(existing_rows), cache=cache)
        for email in emails:
            processed_ids.append(email["message_id"])
            if (order := parse_order(email)) is not None:
                parsed.append(order)
        fetched = len(processed_ids)
        logger.info(f"Fetched {fetched} emails, parsed {len(parsed)} orders ({fetched - len(parsed)} failed/skipped)")

        # 5. Deduplicate: one record per order (latest email wins; cancellation always wins),
        #    then upsert. The same rules are applied against rows already in the sheet.
        orders = group_by_order_id(parsed)
        logger.info(f"After dedup: {len(orders)} unique orders")
        added, updated, skipped = sheets.upsert_orders(orders, existing_rows)

        # Written to the sheet: these emails no longer need to be cached.
        cache.delete(processed_ids)

    # 6. Rebuild monthly summary
    sheets.rebuild_monthly_summary()

    # 7. Report
    print(f"\nDone: {added} added, {updated} updated (tip/price change or cancellation), {skipped} skipped")


if __name__ == "__main__":
    main()
