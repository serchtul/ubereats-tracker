import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import main  # noqa: E402


class SpreadsheetIdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env_file = Path(self.tmp.name) / ".env"
        env = mock.patch.dict(os.environ)          # restores os.environ after each test
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("SPREADSHEET_ID", None)

    def parse(self, argv, env_text=None):
        if env_text is not None:
            self.env_file.write_text(env_text)
        return main.parse_args(argv, env_file=str(self.env_file))

    def test_read_from_env_file(self):
        self.assertEqual(self.parse([], "SPREADSHEET_ID=sheet-from-dotenv\n").spreadsheet_id, "sheet-from-dotenv")

    def test_flag_overrides_env_file(self):
        args = self.parse(["--spreadsheet-id", "sheet-from-flag"], "SPREADSHEET_ID=sheet-from-dotenv\n")
        self.assertEqual(args.spreadsheet_id, "sheet-from-flag")

    def test_real_environment_variable_overrides_env_file(self):
        os.environ["SPREADSHEET_ID"] = "sheet-from-shell"
        self.assertEqual(self.parse([], "SPREADSHEET_ID=sheet-from-dotenv\n").spreadsheet_id, "sheet-from-shell")

    def test_missing_everywhere_is_an_error(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.parse([], "SPREADSHEET_ID=\n")
        self.assertIn("set SPREADSHEET_ID in .env", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
