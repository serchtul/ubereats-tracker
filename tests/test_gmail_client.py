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
            emails = gmail_client.fetch_uber_eats_emails(creds=None, skip_message_ids={"m1", "m3"})

        fetched_ids = [c.kwargs["id"] for c in messages.get.call_args_list]
        self.assertEqual(fetched_ids, ["m2"])
        self.assertEqual(len(emails), 1)


if __name__ == "__main__":
    unittest.main()
