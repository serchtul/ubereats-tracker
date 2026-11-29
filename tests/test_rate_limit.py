import ssl
import sys
import unittest
from pathlib import Path
from unittest import mock

import httplib2
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpMockSequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import rate_limit  # noqa: E402
from rate_limit import RateLimitedHttpRequest, call_with_rate_limit  # noqa: E402

RATE_LIMIT_BODY = b'{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}'


def http_error(status: int, content: bytes = b"{}", headers: dict | None = None) -> HttpError:
    resp = httplib2.Response({"status": status, **(headers or {})})
    return HttpError(resp, content)


class FakeCall:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class CallWithRateLimitTest(unittest.TestCase):
    def test_waits_retry_after_then_succeeds(self):
        call = FakeCall(http_error(429, headers={"retry-after": "7"}), "ok")
        sleeps = []
        with self.assertLogs("rate_limit", "WARNING") as logs:
            self.assertEqual(call_with_rate_limit(call, "Sheets", sleep=sleeps.append), "ok")
        self.assertEqual(sleeps, [7.0])
        self.assertIn("Sheets API rate limit hit (HTTP 429); waiting 7s before retry 1/6", logs.output[0])

    def test_without_retry_after_waits_a_full_minute_then_backs_off(self):
        call = FakeCall(http_error(429), http_error(429), http_error(429), "ok")
        sleeps = []
        with self.assertLogs("rate_limit", "WARNING"):
            call_with_rate_limit(call, "Gmail", sleep=sleeps.append)
        self.assertEqual(sleeps, [60.0, 120.0, 240.0])

    def test_wait_is_capped(self):
        call = FakeCall(*[http_error(429)] * 6, "ok")
        sleeps = []
        with self.assertLogs("rate_limit", "WARNING"):
            call_with_rate_limit(call, "Gmail", sleep=sleeps.append)
        self.assertEqual(max(sleeps), rate_limit.MAX_WAIT_SECONDS)

    def test_gives_up_after_max_retries(self):
        call = FakeCall(*[http_error(429)] * (rate_limit.MAX_RETRIES + 1))
        with self.assertLogs("rate_limit", "WARNING"), self.assertRaises(HttpError):
            call_with_rate_limit(call, "Gmail", sleep=lambda s: None)
        self.assertEqual(call.calls, rate_limit.MAX_RETRIES + 1)

    def test_403_rate_limit_reason_is_retried(self):
        call = FakeCall(http_error(403, b'{"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}'), "ok")
        sleeps = []
        with self.assertLogs("rate_limit", "WARNING"):
            self.assertEqual(call_with_rate_limit(call, "Gmail", sleep=sleeps.append), "ok")
        self.assertEqual(len(sleeps), 1)

    def test_other_errors_are_not_retried(self):
        for error in (http_error(403, b'{"error": {"errors": [{"reason": "forbidden"}]}}'), http_error(500)):
            call = FakeCall(error)
            sleeps = []
            with self.assertRaises(HttpError):
                call_with_rate_limit(call, "Gmail", sleep=sleeps.append)
            self.assertEqual((call.calls, sleeps), (1, []))


class RateLimitListenerTest(unittest.TestCase):
    def test_listener_runs_before_wait_and_its_time_is_deducted(self):
        now = [100.0]
        seen = []

        def listener(api, wait):
            seen.append((api, wait))
            now[0] += 25          # pretend writing pending rows took 25s

        call = FakeCall(http_error(429), "ok")
        sleeps = []
        with rate_limit.rate_limit_listener(listener), self.assertLogs("rate_limit", "INFO") as logs:
            call_with_rate_limit(call, "Gmail", sleep=sleeps.append, clock=lambda: now[0])
        self.assertEqual(seen, [("Gmail", 60.0)])
        self.assertEqual(sleeps, [35.0])
        self.assertTrue(any("used 25s of the wait, 35s left" in line for line in logs.output))

    def test_listener_is_removed_after_the_block(self):
        with rate_limit.rate_limit_listener(lambda api, wait: None):
            self.assertEqual(len(rate_limit._listeners), 1)
        self.assertEqual(rate_limit._listeners, [])


class NetworkErrorTest(unittest.TestCase):
    def test_transient_errors_retry_with_reconnect(self):
        for error in (ssl.SSLEOFError(8, "EOF occurred in violation of protocol"),
                      ConnectionResetError(54, "Connection reset by peer"),
                      TimeoutError("timed out")):
            call = FakeCall(error, "ok")
            sleeps, resets = [], []
            with self.assertLogs("rate_limit", "WARNING") as logs:
                result = call_with_rate_limit(call, "Sheets", sleep=sleeps.append,
                                              reset_connections=lambda: resets.append(1))
            self.assertEqual((result, sleeps, len(resets)), ("ok", [2], 1))
            self.assertIn("Sheets API connection failed", logs.output[0])

    def test_network_retries_back_off_then_give_up(self):
        call = FakeCall(*[ssl.SSLEOFError()] * (rate_limit.NETWORK_RETRIES + 1))
        sleeps = []
        with self.assertLogs("rate_limit", "WARNING"), self.assertRaises(ssl.SSLEOFError):
            call_with_rate_limit(call, "Sheets", sleep=sleeps.append)
        self.assertEqual(sleeps, [2, 4, 8, 16])

    def test_programming_errors_are_not_retried(self):
        call = FakeCall(ValueError("bug"))
        with self.assertRaises(ValueError):
            call_with_rate_limit(call, "Sheets", sleep=lambda s: None)
        self.assertEqual(call.calls, 1)


class StaleConnectionHttp:
    """Stands in for httplib2.Http: first request dies like a stale keep-alive socket."""

    def __init__(self):
        self.connections = {"https:sheets.googleapis.com": mock.MagicMock()}
        self.pooled_conn = self.connections["https:sheets.googleapis.com"]
        self.calls = 0

    def request(self, uri, method="GET", body=None, headers=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol (_ssl.c:2437)")
        return httplib2.Response({"status": "200"}), b'{"updatedRows": 1}'


class RequestBuilderTest(unittest.TestCase):
    def test_stale_connection_is_closed_and_request_retried(self):
        http = StaleConnectionHttp()
        service = build("sheets", "v4", http=http, requestBuilder=RateLimitedHttpRequest)
        with mock.patch.object(rate_limit.time, "sleep"), self.assertLogs("rate_limit", "WARNING") as logs:
            result = service.spreadsheets().values().batchUpdate(spreadsheetId="dummy", body={"data": []}).execute()
        self.assertEqual(result, {"updatedRows": 1})
        self.assertEqual(http.calls, 2)
        http.pooled_conn.close.assert_called_once()
        self.assertEqual(http.connections, {})
        self.assertIn("SSLEOFError", logs.output[0])

    def test_real_client_waits_out_429(self):
        http = HttpMockSequence([
            ({"status": "429", "retry-after": "3"}, RATE_LIMIT_BODY),
            ({"status": "200"}, b'{"values": [["Date"]]}'),
        ])
        service = build("sheets", "v4", http=http, requestBuilder=RateLimitedHttpRequest)
        with mock.patch.object(rate_limit.time, "sleep") as sleep, self.assertLogs("rate_limit", "WARNING") as logs:
            result = service.spreadsheets().values().get(spreadsheetId="dummy", range="A1").execute()
        self.assertEqual(result, {"values": [["Date"]]})
        sleep.assert_called_once_with(3.0)
        self.assertIn("Sheets API rate limit hit", logs.output[0])


if __name__ == "__main__":
    unittest.main()
