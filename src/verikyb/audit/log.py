"""The append-only audit log: who changed what, when, from which value to which, and why.

Stored in SQLite, where triggers reject UPDATE and DELETE (and so INSERT OR REPLACE), so history
cannot be rewritten through the application, not even by a bug. Each event also carries a hash
of itself and of the event before it: someone who edits the file directly breaks the chain, and
`verify` finds where. (Cutting events off the end leaves no break: keep backups for that.)

Request IDs (KYB-01, KYB-02, ...) come from the `request_created` events; a unique index means
two requests can never be created under one ID, even when two creations race.
"""

import hashlib
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from verikyb.models import AuditEvent, KYBRequest, Persona

REQUEST_CREATED = "request_created"
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS audit_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    request_id TEXT NOT NULL,
    action TEXT NOT NULL,
    at TEXT NOT NULL,
    event TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_by_request ON audit_events (request_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS one_creation_per_request ON audit_events (request_id)
    WHERE action = '{REQUEST_CREATED}';
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit events are append-only'); END;
"""


class RequestIdTakenError(Exception):
    """A request was already created under this ID; allocate a new one and try again."""


class AuditLog:
    """One connection, shared by the threads of one process; writes from several processes are
    serialised by SQLite itself."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Autocommit mode: each write opens its own transaction below.
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
        # Without this, INSERT OR REPLACE deletes the old row without firing the DELETE trigger.
        self._db.execute("PRAGMA recursive_triggers = ON")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

    def record(
        self,
        request_id: str,
        user_id: str,
        persona: Persona,
        action: str,
        *,
        target: str | None = None,
        old_value: str | None = None,
        new_value: str | None = None,
        reason: str | None = None,
    ) -> AuditEvent:
        event = AuditEvent(
            event_id=uuid.uuid4().hex,
            request_id=request_id,
            user_id=user_id,
            persona=persona,
            at=datetime.now(UTC),
            action=action,
            target=target,
            old_value=old_value,
            new_value=new_value,
            reason=reason,
        )
        data = event.model_dump_json()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")  # no other writer between reading the last hash and appending
            try:
                self._db.execute(
                    "INSERT INTO audit_events (event_id, request_id, action, at, event, hash) VALUES (?, ?, ?, ?, ?, ?)",
                    (event.event_id, request_id, action, event.at.isoformat(), data, _chained(self._last_hash(), data)),
                )
                self._db.execute("COMMIT")
            except BaseException as error:
                self._db.execute("ROLLBACK")
                if isinstance(error, sqlite3.IntegrityError) and action == REQUEST_CREATED:
                    raise RequestIdTakenError(f"{request_id} has already been created") from error
                raise
        return event

    def events(self, request_id: str) -> list[AuditEvent]:
        """A request's events in the order they were recorded."""
        with self._lock:
            rows = self._db.execute("SELECT event FROM audit_events WHERE request_id = ? ORDER BY seq", (request_id,)).fetchall()
        return [AuditEvent.model_validate_json(row[0]) for row in rows]

    def created_requests(self) -> list[KYBRequest]:
        """Every request as it was created, oldest first."""
        with self._lock:
            rows = self._db.execute("SELECT event FROM audit_events WHERE action = ? ORDER BY seq", (REQUEST_CREATED,)).fetchall()
        return [_created(AuditEvent.model_validate_json(row[0])) for row in rows]

    def created_request(self, request_id: str) -> KYBRequest | None:
        """The request as it was created, or None if no request has this ID."""
        with self._lock:
            row = self._db.execute("SELECT event FROM audit_events WHERE request_id = ? AND action = ?", (request_id, REQUEST_CREATED)).fetchone()
        return _created(AuditEvent.model_validate_json(row[0])) if row else None

    def next_request_id(self) -> str:
        """The ID after the highest one created: KYB-10 follows KYB-09, KYB-100 follows KYB-99."""
        with self._lock:
            row = self._db.execute("SELECT MAX(CAST(SUBSTR(request_id, 5) AS INTEGER)) FROM audit_events WHERE action = ?", (REQUEST_CREATED,)).fetchone()
        return f"KYB-{(row[0] or 0) + 1:02d}"

    def verify(self) -> str | None:
        """The ID of the first event whose hash does not follow from the events before it, or None
        when the whole chain holds."""
        previous = ""
        with self._lock:
            rows = self._db.execute("SELECT event_id, event, hash FROM audit_events ORDER BY seq").fetchall()
        for event_id, data, stored in rows:
            if stored != _chained(previous, data):
                return str(event_id)
            previous = stored
        return None

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None) -> None:
        self.close()

    def _last_hash(self) -> str:
        row = self._db.execute("SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1").fetchone()
        return str(row[0]) if row else ""


def _created(event: AuditEvent) -> KYBRequest:
    """`request_created` keeps the whole request as its new value."""
    if event.new_value is None:
        raise ValueError(f"the request_created event of {event.request_id} has no request")
    return KYBRequest.model_validate_json(event.new_value)


def _chained(previous: str, data: str) -> str:
    return hashlib.sha256(f"{previous}\n{data}".encode()).hexdigest()
