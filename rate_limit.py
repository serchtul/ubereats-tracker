"""Wait out Google API rate limits instead of hammering the API with 429s.

Gmail and Sheets quotas are per minute, so when a request is rate limited we
log it, sleep until the quota window has reset (the server's Retry-After if it
sends one, otherwise a full minute, growing on repeated hits), then retry.

Pass ``requestBuilder=RateLimitedHttpRequest`` to ``googleapiclient.discovery.build``
and every ``.execute()`` on that service gets this behavior.
"""
import logging
import time
from typing import Callable, TypeVar
from urllib.parse import urlparse

from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

logger = logging.getLogger(__name__)

DEFAULT_WAIT_SECONDS = 60   # one full per-minute quota window
MAX_WAIT_SECONDS = 300
MAX_RETRIES = 6

# Older Google APIs report rate limits as 403 with one of these reasons.
_RATE_LIMIT_REASONS = ("rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED")

T = TypeVar("T")


def is_rate_limited(error: HttpError) -> bool:
    status = error.resp.status
    if status == 429:
        return True
    if status == 403:
        content = error.content.decode("utf-8", "replace") if isinstance(error.content, bytes) else str(error.content)
        return any(reason in content for reason in _RATE_LIMIT_REASONS)
    return False


def wait_seconds(error: HttpError, attempt: int) -> float:
    retry_after = error.resp.get("retry-after")
    if retry_after:
        try:
            return max(1.0, float(retry_after))
        except ValueError:
            pass  # HTTP-date form; fall back to our own schedule
    return float(min(DEFAULT_WAIT_SECONDS * 2 ** (attempt - 1), MAX_WAIT_SECONDS))


def call_with_rate_limit(call: Callable[[], T], api: str, sleep: Callable[[float], None] | None = None) -> T:
    sleep = sleep or time.sleep
    attempt = 0
    while True:
        try:
            return call()
        except HttpError as e:
            if not is_rate_limited(e) or attempt >= MAX_RETRIES:
                raise
            attempt += 1
            wait = wait_seconds(e, attempt)
            logger.warning(
                f"{api} API rate limit hit (HTTP {e.resp.status}); "
                f"waiting {wait:.0f}s before retry {attempt}/{MAX_RETRIES}"
            )
            sleep(wait)
            logger.info(f"{api} API: resuming after {wait:.0f}s rate-limit wait")


class RateLimitedHttpRequest(HttpRequest):
    def execute(self, http=None, num_retries=0):
        api = urlparse(self.uri).hostname or "Google"
        api = api.split(".")[0].capitalize()  # "gmail.googleapis.com" -> "Gmail"
        parent = super().execute
        return call_with_rate_limit(lambda: parent(http=http, num_retries=num_retries), api)
