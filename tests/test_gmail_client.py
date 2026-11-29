import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gmail_client  # noqa: E402


class FetchSkipsRecordedTest(unittest.TestCase):
    def test_only_unrecorded_messages_are_fetched(self):
        service = mock.MagicMock()
        messages = service.users().messages()
        messages.list().execute.return_value = {"messages": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]}
        messages.get().execute.return_value = {"id": "x", "payload": {"headers": []}}
        messages.get.reset_mock()

        with mock.patch.object(gmail_client, "build", return_value=service):
            emails = list(gmail_client.fetch_uber_eats_emails(creds=None, skip_message_ids={"m1", "m3"}))

        fetched_ids = [c.kwargs["id"] for c in messages.get.call_args_list]
        self.assertEqual(fetched_ids, ["m2"])
        self.assertEqual(len(emails), 1)


    def test_fetches_lazily_one_email_at_a_time(self):
        service = mock.MagicMock()
        messages = service.users().messages()
        messages.list().execute.return_value = {"messages": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]}
        messages.get().execute.return_value = {"id": "x", "payload": {"headers": []}}
        messages.get.reset_mock()

        with mock.patch.object(gmail_client, "build", return_value=service):
            stream = gmail_client.fetch_uber_eats_emails(creds=None)
            self.assertEqual(messages.get.call_count, 0)   # nothing fetched until consumed
            next(stream)
            self.assertEqual(messages.get.call_count, 1)
            next(stream)
            self.assertEqual(messages.get.call_count, 2)

    def test_failed_fetch_is_logged_and_skipped(self):
        service = mock.MagicMock()
        messages = service.users().messages()
        messages.list().execute.return_value = {"messages": [{"id": "m1"}, {"id": "m2"}]}
        messages.get().execute.side_effect = [RuntimeError("boom"), {"id": "m2", "payload": {"headers": []}}]

        with mock.patch.object(gmail_client, "build", return_value=service), \
                self.assertLogs("gmail_client", "WARNING") as logs:
            emails = list(gmail_client.fetch_uber_eats_emails(creds=None))

        self.assertEqual([e["message_id"] for e in emails], ["m2"])
        self.assertIn("Failed to fetch message m1", logs.output[0])


if __name__ == "__main__":
    unittest.main()
