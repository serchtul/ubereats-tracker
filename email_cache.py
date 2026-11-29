"""SQLite key-value store for fetched emails that haven't reached the sheet yet.

If a run dies after fetching (network error, crash, Ctrl-C), the next run reads
those emails from here instead of downloading them again. Entries are deleted
as soon as their emails are written to the sheet, so the file only ever holds
in-flight emails. It contains full email bodies: keep it out of git.
"""
import json
import sqlite3
from typing import Any, Iterable


class EmailCache:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS emails (message_id TEXT PRIMARY KEY, data TEXT NOT NULL)"
        )
        self._conn.commit()

    def get(self, message_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT data FROM emails WHERE message_id = ?", (message_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, email: dict[str, Any]) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO emails (message_id, data) VALUES (?, ?)",
            (email["message_id"], json.dumps(email)),
        )
        self._conn.commit()

    def delete(self, message_ids: Iterable[str]) -> None:
        self._conn.executemany("DELETE FROM emails WHERE message_id = ?", [(i,) for i in message_ids])
        self._conn.commit()

    def message_ids(self) -> set[str]:
        return {row[0] for row in self._conn.execute("SELECT message_id FROM emails")}

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "EmailCache":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
