import base64
import logging
from typing import Any, Collection, Iterator
from googleapiclient.discovery import build
from rate_limit import RateLimitedHttpRequest
from google.oauth2.credentials import Credentials
from config import GMAIL_QUERY
from email_cache import EmailCache

logger = logging.getLogger(__name__)


def fetch_uber_eats_emails(
    creds: Credentials,
    skip_message_ids: Collection[str] = (),
    cache: EmailCache | None = None,
    purge_recorded: bool = True,
) -> Iterator[dict[str, Any]]:
    """Yield full Uber Eats emails one at a time, except those whose IDs are in
    skip_message_ids (already recorded in the sheet).

    A generator, so the caller can parse each email and drop its body before the
    next one is fetched, instead of holding every body in memory at once.

    With a cache, emails left over from an interrupted run are read from it
    instead of Gmail, and each newly fetched email is saved to it. The caller
    deletes entries once they're written to the sheet; cached emails that are
    already in the sheet are purged here, unless purge_recorded is False
    (--keep-cache).
    """
    service = build("gmail", "v1", credentials=creds, requestBuilder=RateLimitedHttpRequest, cache_discovery=False)
    message_ids = _list_all_messages(service)
    to_fetch = [m for m in message_ids if m["id"] not in skip_message_ids]

    cached_ids: set[str] = set()
    if cache is not None:
        cached_ids = cache.message_ids()
        stale = cached_ids & set(skip_message_ids)   # written to the sheet, cleanup missed
        if stale and purge_recorded:
            cache.delete(stale)
            cached_ids -= stale
    from_cache = sum(1 for m in to_fetch if m["id"] in cached_ids)
    logger.info(
        f"Found {len(message_ids)} Uber Eats emails: "
        f"{len(message_ids) - len(to_fetch)} already in the sheet, "
        f"{from_cache} cached from an earlier run, fetching {len(to_fetch) - from_cache}"
    )

    for msg_meta in to_fetch:
        if msg_meta["id"] in cached_ids:
            cached = cache.get(msg_meta["id"])
            if cached is not None:
                yield cached
                continue
        try:
            msg = service.users().messages().get(
                userId="me", id=msg_meta["id"], format="full"
            ).execute()
        except Exception as e:
            logger.warning(f"Failed to fetch message {msg_meta['id']}: {e}")
            continue
        email = _extract_email_data(msg)
        if cache is not None:
            cache.put(email)
        yield email


def _list_all_messages(service) -> list[dict]:
    messages = []
    page_token = None

    while True:
        kwargs = {"userId": "me", "q": GMAIL_QUERY, "maxResults": 500}
        if page_token:
            kwargs["pageToken"] = page_token

        result = service.users().messages().list(**kwargs).execute()
        messages.extend(result.get("messages", []))

        page_token = result.get("nextPageToken")
        if not page_token:
            break

    return messages


def _extract_email_data(msg: dict) -> dict[str, Any]:
    headers = {h["name"]: h["value"] for h in msg["payload"].get("headers", [])}
    body_html, body_plain = _extract_body(msg["payload"])

    return {
        "message_id": msg["id"],
        "thread_id": msg.get("threadId", ""),
        "subject": headers.get("Subject", ""),
        "date_header": headers.get("Date", ""),
        "content_language": headers.get("Content-Language", headers.get("Accept-Language", "")),
        "body_html": body_html,
        "body_plain": body_plain,
    }


def _extract_body(payload: dict) -> tuple[str, str]:
    html_parts = []
    plain_parts = []
    _walk_parts(payload, html_parts, plain_parts)
    return "\n".join(html_parts), "\n".join(plain_parts)


def _walk_parts(part: dict, html_parts: list, plain_parts: list) -> None:
    mime_type = part.get("mimeType", "")
    body = part.get("body", {})
    data = body.get("data")

    if data:
        decoded = base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace")
        if mime_type == "text/html":
            html_parts.append(decoded)
        elif mime_type == "text/plain":
            plain_parts.append(decoded)

    for sub in part.get("parts", []):
        _walk_parts(sub, html_parts, plain_parts)
