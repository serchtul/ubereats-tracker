# Uber Eats Gmail → Google Sheets Tracker

Reads Uber Eats receipt emails (English + Spanish) from Gmail and populates a Google Sheet with transactions and monthly summaries. Idempotent — safe to run multiple times.

---

## Google Cloud Setup

1. Go to [console.cloud.google.com](https://console.cloud.google.com) and create a new project.

2. **Enable APIs**: APIs & Services → Library → search and enable:
   - **Gmail API**
   - **Google Sheets API**

3. **Create credentials**: Credentials → Create Credentials → OAuth client ID → **Desktop app** → Download JSON → rename to `credentials.json` and place in this directory.

4. **OAuth consent screen**: OAuth consent screen → External → add your Google email as a test user → add scopes:
   - `https://www.googleapis.com/auth/gmail.readonly`
   - `https://www.googleapis.com/auth/spreadsheets`

5. **Create a Google Sheet**: Go to [sheets.google.com](https://sheets.google.com), create a blank sheet, and copy the spreadsheet ID from the URL:
   ```
   https://docs.google.com/spreadsheets/d/SPREADSHEET_ID_HERE/edit
   ```

---

## Local Setup

### Prerequisites

- [mise](https://mise.jdx.dev/) for Python version management
- [uv](https://docs.astral.sh/uv/) for dependency management

### Install

```bash
mise install        # installs Python version from .mise.toml / mise defaults
uv sync             # creates .venv and installs dependencies from pyproject.toml
```

---

## Running

Put the spreadsheet ID in a `.env` file next to `main.py` (gitignored) so you don't have to pass it every time:

```bash
cp .env.example .env    # then set SPREADSHEET_ID=...
uv run python main.py
```

`--spreadsheet-id` overrides `.env`, and so does a `SPREADSHEET_ID` already set in your shell.

```bash
uv run python main.py --spreadsheet-id YOUR_SPREADSHEET_ID
```

The first run opens a browser window for Google OAuth authorization. After completing the flow, a `token.json` is saved and subsequent runs are fully headless.

### Options

```
--spreadsheet-id   Google Sheets spreadsheet ID (or set SPREADSHEET_ID in .env)
--debug            Enable verbose debug logging
--batch-size N     Write to the sheet every N fetched emails, or sooner if Gmail
                   rate limits us (default 100)
--keep-cache       Keep fetched emails in email_cache.sqlite3 after writing them,
                   so test runs (e.g. after clearing the sheet) read them from
                   disk instead of Gmail. Delete the file to start fresh
```

### Using mise tasks

```bash
mise run -- --spreadsheet-id YOUR_SPREADSHEET_ID
```

---

## Output

The tool creates two tabs in your spreadsheet:

### Transactions

| Date | Restaurant | Amount | Currency | Order ID | Gmail Message ID | Status |
|------|------------|--------|----------|----------|-----------------|--------|
| 2026-03-15 14:22:00 | Example Diner | 245.50 | MXN | 1111…5555 | 18e4f... | Completed |

`Status` is one of:
- **Completed**: a normal receipt (including receipts sent after adding a tip).
- **Adjusted**: Uber changed the price after the fact (refund / partial refund). `Amount` is the new total.
- **Canceled**: the order was canceled. `Amount` is 0 and the order is left out of the Monthly Summary.

After `Status` come the price-detail columns. A blank cell means the email didn't include that detail:

| Column | Filled |
|--------|--------|
| Savings | Nearly always ("Uber One savings" / "Ahorraste $X") |
| Paid Card / Paid Uber Money / Paid Uber Credits | Nearly always. Card and credits amounts are summed per kind; a refund paid back as credits shows as a negative `Paid Uber Credits` |
| Subtotal / Service Fee / Delivery Fee / Tip / Other Fees / Discounts | Rarely. Most Uber Eats emails show only the total; the itemized breakdown is in the PDF linked from the email, which this tool does not download |

### Monthly Summary

| Year | Month | Currency | Total Amount | Order Count | Total Savings |
|------|-------|----------|--------------|-------------|---------------|
| 2026 | 03 | MXN | 1842.75 | 9 | 215.40 |

---

## Idempotency

- Running the tool multiple times will **never duplicate rows**.
- Orders are keyed by the `xid…` order ID in each receipt's footer, so a tip receipt and a later price-adjustment email update the **same row** with the newest amount. The row keeps the original order date.
- A cancellation email always wins over other emails for the same order.
- Emails already recorded in the sheet (by `Gmail Message ID`) are not fetched again, so later runs only download new emails. The last column, `Email Received`, records when the winning email arrived: a row is only replaced by a newer email or a cancellation, and a canceled row is never replaced. `Replaced Message IDs` lists the order's other emails that the row's email superseded, so those aren't fetched again either. Some emails carry no order ID. If another email in the same Gmail thread has one (older Spanish updates), they take it; if none does (late-2025 receipts, tip receipts and refunds), the order is identified by thread + order time, which every email of an order repeats (`Gmail Thread ID` column).
- The tool reports: `X added, Y updated (tip/price change or cancellation), Z skipped`

---

## Currency Handling

- `MX$` → `MXN`, `US$` → `USD`; emails with only `$` → defaults to `MXN`
- Emails with explicit `USD`, `EUR`, `GBP`, or `MXN` → uses that currency
- The `Currency` column always shows the detected code

---

## Gmail search and rate limits

- Only Uber Eats order emails are fetched (receipts, tip receipts, price adjustments, cancellations), by subject. Rides, Uber Money top-ups and promos from the same sender are skipped. The query is `GMAIL_QUERY` in `config.py`.
- If Gmail or Sheets returns a rate-limit error (HTTP 429, or 403 `rateLimitExceeded`), the tool logs it, waits (the server's `Retry-After`, otherwise 60s, doubling up to 5 min) and retries, up to 6 times per request:
  ```
  [WARNING] Sheets API rate limit hit (HTTP 429); waiting 60s before retry 1/6
  ```
- Fetched emails are kept in `email_cache.sqlite3` until they're written to the sheet, so if a run fails partway the next one reads them from there instead of downloading them again. The file holds full email bodies (gitignored) and is emptied as emails are processed.
- Dropped connections (SSL EOF, reset, timeout) are retried up to 4 times on a fresh connection, after 2–16s. All writes are safe to retry: new rows are written to explicit row numbers rather than appended, so a retry can't add them twice.

---

## Tests

```bash
uv run python -m unittest discover -s tests -v
```

Fixtures in `tests/fixtures/` are trimmed copies of real email layouts with all data replaced by dummy values.
