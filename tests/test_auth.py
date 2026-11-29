import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from google.auth.exceptions import RefreshError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import auth  # noqa: E402


def fake_creds(valid: bool, expired: bool = False, refresh_token: str | None = "r", refresh_error: bool = False):
    creds = mock.MagicMock()
    creds.valid = valid
    creds.expired = expired
    creds.refresh_token = refresh_token
    creds.to_json.return_value = '{"token": "dummy"}'
    if refresh_error:
        creds.refresh.side_effect = RefreshError("invalid_grant: Token has been expired or revoked.")
    return creds


class GetCredentialsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.token = Path(self.tmp.name) / "token.json"
        patches = [
            mock.patch.object(auth, "TOKEN_FILE", str(self.token)),
            mock.patch.object(auth, "InstalledAppFlow"),
            mock.patch.object(auth.Credentials, "from_authorized_user_file"),
        ]
        self.flow_cls = patches[1].start()
        self.load = patches[2].start()
        patches[0].start()
        for p in patches:
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.new_creds = fake_creds(valid=True)
        self.flow_cls.from_client_secrets_file.return_value.run_local_server.return_value = self.new_creds

    def browser_opened(self) -> bool:
        return self.flow_cls.from_client_secrets_file.return_value.run_local_server.called

    def test_revoked_refresh_token_signs_in_again(self):
        self.token.write_text("{}")
        self.load.return_value = fake_creds(valid=False, expired=True, refresh_error=True)
        with self.assertLogs("auth", "WARNING") as logs:
            creds = auth.get_credentials()
        self.assertIs(creds, self.new_creds)
        self.assertTrue(self.browser_opened())
        self.assertIn("could not be refreshed", logs.output[0])
        self.assertEqual(self.token.read_text(), '{"token": "dummy"}')

    def test_expired_token_refreshes_without_browser(self):
        self.token.write_text("{}")
        saved = fake_creds(valid=False, expired=True)
        saved.refresh.side_effect = lambda request: setattr(saved, "valid", True)
        self.load.return_value = saved
        self.assertIs(auth.get_credentials(), saved)
        self.assertFalse(self.browser_opened())

    def test_valid_token_is_used(self):
        self.token.write_text("{}")
        saved = fake_creds(valid=True)
        self.load.return_value = saved
        self.assertIs(auth.get_credentials(), saved)
        self.assertFalse(self.browser_opened())

    def test_unreadable_token_signs_in_again(self):
        self.token.write_text("not json")
        self.load.side_effect = ValueError("bad token file")
        with self.assertLogs("auth", "WARNING"):
            self.assertIs(auth.get_credentials(), self.new_creds)
        self.assertTrue(self.browser_opened())

    def test_no_token_signs_in(self):
        self.assertIs(auth.get_credentials(), self.new_creds)
        self.assertTrue(self.token.exists())


if __name__ == "__main__":
    unittest.main()
