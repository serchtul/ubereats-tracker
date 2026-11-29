"""Wait out Google API rate limits and retry dropped connections.

Gmail and Sheets quotas are per minute, so when a request is rate limited we
log it, sleep until the quota window has reset (the server's Retry-After if it
sends one, otherwise a full minute, growing on repeated hits), then retry.

Network failures (a connection Google closed while it sat idle, a reset, a
timeout) are retried after a short wait on a fresh connection: httplib2 leaves
the dead socket in its pool, so it is closed first.

Pass ``requestBuilder=RateLimitedHttpRequest`` to ``googleapiclient.discovery.build``
and every ``.execute()`` on that service gets this behavior.
"""
import errno
import logging
import socket
import ssl
import time
from contextlib import contextmanager
from typing import Callable, Iterator, TypeVar
from urllib.parse import urlparse

import httplib2
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest

logger = logging.getLogger(__name__)

DEFAULT_WAIT_SECONDS = 60   # one full per-minute quota window
MAX_WAIT_SECONDS = 300
MAX_RETRIES = 6

NETWORK_RETRIES = 4
NETWORK_WAIT_SECONDS = 2   # doubles per attempt: 2, 4, 8, 16

_TRANSIENT_ERRNOS = {errno.ETIMEDOUT, errno.EPIPE, errno.ECONNABORTED, errno.ECONNRESET, errno.ECONNREFUSED}

# Older Google APIs report rate limits as 403 with one of these reasons.
_RATE_LIMIT_REASONS = ("rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED")

T = TypeVar("T")

# Called with (api, wait_seconds) when a request is rate limited, before waiting.
# Lets the caller use the wait (e.g. write pending rows); the time it spends is
# taken off the wait.
_listeners: list[Callable[[str, float], None]] = []


@contextmanager
def rate_limit_listener(fn: Callable[[str, float], None]) -> Iterator[None]:
    _listeners.append(fn)
    try:
        yield
    finally:
        _listeners.remove(fn)


def is_rate_limited(error: HttpError) -> bool:
    status = error.resp.status
    if status == 429:
        return True
    if status == 403:
        content = error.content.decode("utf-8", "replace") if isinstance(error.content, bytes) else str(error.content)
        return any(reason in content for reason in _RATE_LIMIT_REASONS)
    return False


def is_transient_network_error(error: BaseException) -> bool:
    if isinstance(error, (ssl.SSLError, ConnectionError, socket.timeout, TimeoutError, httplib2.ServerNotFoundError)):
        return True
    return isinstance(error, OSError) and error.errno in _TRANSIENT_ERRNOS


def wait_seconds(error: HttpError, attempt: int) -> float:
    retry_after = error.resp.get("retry-after")
    if retry_after:
        try:
            return max(1.0, float(retry_after))
        except ValueError:
            pass  # HTTP-date form; fall back to our own schedule
    return float(min(DEFAULT_WAIT_SECONDS * 2 ** (attempt - 1), MAX_WAIT_SECONDS))


def call_with_rate_limit(
    call: Callable[[], T],
    api: str,
    sleep: Callable[[float], None] | None = None,
    reset_connections: Callable[[], None] = lambda: None,
    clock: Callable[[], float] = time.monotonic,
) -> T:
    sleep = sleep or time.sleep
    rate_limit_attempt = network_attempt = 0
    while True:
        try:
            return call()
        except HttpError as e:
            if not is_rate_limited(e) or rate_limit_attempt >= MAX_RETRIES:
                raise
            rate_limit_attempt += 1
            wait = wait_seconds(e, rate_limit_attempt)
            logger.warning(
                f"{api} API rate limit hit (HTTP {e.resp.status}); "
                f"waiting {wait:.0f}s before retry {rate_limit_attempt}/{MAX_RETRIES}"
            )
            if _listeners:
                started = clock()
                for fn in list(_listeners):
                    fn(api, wait)
                used = clock() - started
                remaining = max(0.0, wait - used)
                if used >= 1:
                    logger.info(f"{api} API: used {used:.0f}s of the wait, {remaining:.0f}s left")
                sleep(remaining)
            else:
                sleep(wait)
            logger.info(f"{api} API: resuming after {wait:.0f}s rate-limit wait")
        except Exception as e:
            if not is_transient_network_error(e) or network_attempt >= NETWORK_RETRIES:
                raise
            network_attempt += 1
            wait = NETWORK_WAIT_SECONDS * 2 ** (network_attempt - 1)
            logger.warning(
                f"{api} API connection failed ({type(e).__name__}: {e}); "
                f"reconnecting in {wait}s, retry {network_attempt}/{NETWORK_RETRIES}"
            )
            reset_connections()
            sleep(wait)


def close_pooled_connections(http) -> None:
    """Drop httplib2's kept-alive connections so the next request reconnects.
    `http` may be an AuthorizedHttp wrapping an httplib2.Http."""
    inner = getattr(http, "http", http)
    connections = getattr(inner, "connections", None)
    if not connections:
        return
    for conn in list(connections.values()):
        try:
            conn.close()
        except Exception:
            pass
    connections.clear()


class RateLimitedHttpRequest(HttpRequest):
    def execute(self, http=None, num_retries=0):
        api = urlparse(self.uri).hostname or "Google"
        api = api.split(".")[0].capitalize()  # "gmail.googleapis.com" -> "Gmail"
        parent = super().execute
        return call_with_rate_limit(
            lambda: parent(http=http, num_retries=num_retries),
            api,
            reset_connections=lambda: close_pooled_connections(http or self.http),
        )
