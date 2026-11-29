import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gmail_client  # noqa: E402
from email_cache import EmailCache  # noqa: E402


def email(message_id: str) -> dict:
    return {"message_id": message_id, "subject": "Tu pedido con Uber Eats", "date_header": "x",
            "content_language": "", "body_html": "<p>Café • Total MX$1.00</p>", "body_plain": ""}


class EmailCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "cache.sqlite3")

    def test_put_get_delete_and_persistence(self):
        with EmailCache(self.path) as cache:
            cache.put(email("m1"))
            cache.put(email("m2"))
        with EmailCache(self.path) as cache:                 # survives reopening (a new run)
            self.assertEqual(cache.get("m1"), email("m1"))   # non-ASCII body round-trips
            self.assertEqual(cache.message_ids(), {"m1", "m2"})
            cache.delete(["m1"])
            self.assertIsNone(cache.get("m1"))
            self.assertEqual(cache.message_ids(), {"m2"})


class FetchWithCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = EmailCache(str(Path(self.tmp.name) / "cache.sqlite3"))
        self.addCleanup(self.cache.close)

        self.service = mock.MagicMock()
        self.messages = self.service.users().messages()
        self.messages.list().execute.return_value = {"messages": [{"id": f"m{i}"} for i in range(1, 5)]}
        self.messages.get.side_effect = lambda **kw: mock.Mock(
            execute=lambda: {"id": kw["id"], "payload": {"headers": []}}
        )

    def run_fetch(self, skip=()):
        with mock.patch.object(gmail_client, "build", return_value=self.service):
            emails = list(gmail_client.fetch_uber_eats_emails(None, skip_message_ids=skip, cache=self.cache))
        fetched = [c.kwargs["id"] for c in self.messages.get.call_args_list]
        self.messages.get.reset_mock()
        return emails, fetched

    def test_interrupted_run_resumes_from_cache(self):
        with mock.patch.object(gmail_client, "build", return_value=self.service):
            stream = gmail_client.fetch_uber_eats_emails(None, cache=self.cache)
            next(stream), next(stream)        # m1, m2 fetched, then the run dies
        self.messages.get.reset_mock()

        emails, fetched = self.run_fetch()
        self.assertEqual(fetched, ["m3", "m4"])           # m1, m2 came from the cache
        self.assertEqual(len(emails), 4)

    def test_emails_already_in_sheet_are_purged_from_cache(self):
        self.cache.put(email("m1"))                       # written last run, cleanup missed
        self.cache.put(email("m2"))                       # genuinely pending
        emails, fetched = self.run_fetch(skip={"m1"})
        self.assertEqual(fetched, ["m3", "m4"])
        self.assertEqual([e["message_id"] for e in emails][0], "m2")
        self.assertNotIn("m1", self.cache.message_ids())


    def test_keep_cache_does_not_purge_recorded_emails(self):
        self.cache.put(email("m1"))
        with mock.patch.object(gmail_client, "build", return_value=self.service):
            emails = list(gmail_client.fetch_uber_eats_emails(
                None, skip_message_ids={"m1"}, cache=self.cache, purge_recorded=False))
        self.assertIn("m1", self.cache.message_ids())             # kept for a later run
        self.assertNotIn("m1", [e["message_id"] for e in emails])  # but not reprocessed: it's in the sheet

    def test_cleared_sheet_rereads_everything_from_cache(self):
        _, first_fetch = self.run_fetch()                  # first run: all from Gmail
        self.assertEqual(first_fetch, ["m1", "m2", "m3", "m4"])
        emails, fetched = self.run_fetch()                 # sheet cleared, cache kept
        self.assertEqual(fetched, [])
        self.assertEqual(len(emails), 4)


if __name__ == "__main__":
    unittest.main()
