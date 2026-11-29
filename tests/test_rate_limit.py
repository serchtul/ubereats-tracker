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


class RequestBuilderTest(unittest.TestCase):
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
