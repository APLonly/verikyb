"""Chat history: one thread per request, workspace and tab, kept in SQLite.

A question has at most one answer, which the database itself enforces, so a browser that
reconnects, or two answers racing, can never store a second one.
"""

import sqlite3
import threading
from pathlib import Path

from verikyb.models import ChatMessage, Tab, Workspace

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_messages (
    message_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    workspace TEXT NOT NULL,
    tab TEXT NOT NULL,
    reply_to TEXT,
    created_at TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_by_thread ON chat_messages (request_id, workspace, tab, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS chat_one_answer ON chat_messages (reply_to) WHERE reply_to IS NOT NULL;
"""


class AlreadyAnsweredError(Exception):
    """The question has an answer stored already."""


class ChatHistory:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)  # the lock below keeps one call at a time
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)

    def add(self, message: ChatMessage) -> None:
        row = (message.message_id, message.request_id, message.workspace, message.tab, message.reply_to, message.created_at.isoformat(), message.model_dump_json())
        try:
            with self._lock, self._db:
                self._db.execute("INSERT INTO chat_messages VALUES (?, ?, ?, ?, ?, ?, ?)", row)
        except sqlite3.IntegrityError as error:
            if message.reply_to is not None and self.answer_to(message.reply_to) is not None:
                raise AlreadyAnsweredError(f"{message.reply_to} is answered already") from error
            raise

    def thread(self, request_id: str, workspace: Workspace, tab: Tab) -> list[ChatMessage]:
        """The thread's messages in the order they were added."""
        with self._lock:
            rows = self._db.execute("SELECT message FROM chat_messages WHERE request_id = ? AND workspace = ? AND tab = ? ORDER BY created_at, rowid", (request_id, workspace, tab)).fetchall()
        return [ChatMessage.model_validate_json(row[0]) for row in rows]

    def get(self, message_id: str) -> ChatMessage | None:
        return self._one("SELECT message FROM chat_messages WHERE message_id = ?", message_id)

    def answer_to(self, question_id: str) -> ChatMessage | None:
        return self._one("SELECT message FROM chat_messages WHERE reply_to = ?", question_id)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _one(self, query: str, value: str) -> ChatMessage | None:
        with self._lock:
            row = self._db.execute(query, (value,)).fetchone()
        return ChatMessage.model_validate_json(row[0]) if row else None
