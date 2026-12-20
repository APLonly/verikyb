"""The append-only audit log: who changed what, when, from which value to which, and why.

Stored in Postgres, where a trigger rejects UPDATE and DELETE, so history cannot be rewritten
through the application, not even by a bug. Each event also carries a hash of itself and of the
event before it: someone who edits the table directly breaks the chain, and `verify` finds where.
(Cutting events off the end leaves no break: keep backups for that.)

Request IDs (KYB-01, KYB-02, ...) come from the `request_created` events; a unique index means
two requests can never be created under one ID, even when two creations race.
"""

import hashlib
import uuid
from datetime import UTC, datetime
from types import TracebackType
from typing import Self

from sqlalchemy import Engine, Integer, Select, cast, func, insert, select, text
from sqlalchemy.exc import IntegrityError

from verikyb.db.schema import audit_events
from verikyb.models import AuditEvent, KYBRequest, Persona

REQUEST_CREATED = "request_created"
CREATION_INDEX = "one_creation_per_request"


class RequestIdTakenError(Exception):
    """A request was already created under this ID; allocate a new one and try again."""


class AuditLog:
    """The log on the shared engine: safe for the threads of one process and for several processes,
    since every write takes the table's lock for the length of its own transaction."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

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
        try:
            with self._engine.begin() as connection:
                # No other writer between reading the last hash and appending; readers carry on.
                connection.execute(text(f"LOCK TABLE {audit_events.name} IN SHARE ROW EXCLUSIVE MODE"))
                last = connection.execute(select(audit_events.c.hash).order_by(audit_events.c.seq.desc()).limit(1)).scalar_one_or_none()
                connection.execute(insert(audit_events).values(event_id=event.event_id, request_id=request_id, action=action, at=event.at, event=data, hash=_chained(last or "", data)))
        except IntegrityError as error:
            if action == REQUEST_CREATED and CREATION_INDEX in str(error.orig):
                raise RequestIdTakenError(f"{request_id} has already been created") from error
            raise
        return event

    def events(self, request_id: str) -> list[AuditEvent]:
        """A request's events in the order they were recorded."""
        query = select(audit_events.c.event).where(audit_events.c.request_id == request_id).order_by(audit_events.c.seq)
        return [AuditEvent.model_validate_json(data) for data in self._all(query)]

    def created_requests(self) -> list[KYBRequest]:
        """Every request as it was created, oldest first."""
        query = select(audit_events.c.event).where(audit_events.c.action == REQUEST_CREATED).order_by(audit_events.c.seq)
        return [_created(AuditEvent.model_validate_json(data)) for data in self._all(query)]

    def created_request(self, request_id: str) -> KYBRequest | None:
        """The request as it was created, or None if no request has this ID."""
        query = select(audit_events.c.event).where(audit_events.c.request_id == request_id, audit_events.c.action == REQUEST_CREATED)
        with self._engine.connect() as connection:
            data = connection.execute(query).scalar_one_or_none()
        return _created(AuditEvent.model_validate_json(data)) if data else None

    def next_request_id(self) -> str:
        """The ID after the highest one created: KYB-10 follows KYB-09, KYB-100 follows KYB-99."""
        number = cast(func.substr(audit_events.c.request_id, 5), Integer)
        with self._engine.connect() as connection:
            highest = connection.execute(select(func.max(number)).where(audit_events.c.action == REQUEST_CREATED)).scalar_one_or_none()
        return f"KYB-{(highest or 0) + 1:02d}"

    def verify(self) -> str | None:
        """The ID of the first event whose hash does not follow from the events before it, or None
        when the whole chain holds."""
        previous = ""
        with self._engine.connect() as connection:
            rows = connection.execute(select(audit_events.c.event_id, audit_events.c.event, audit_events.c.hash).order_by(audit_events.c.seq))
            for event_id, data, stored in rows:
                if stored != _chained(previous, data):
                    return str(event_id)
                previous = stored
        return None

    def close(self) -> None:
        """Nothing to close: the engine belongs to whoever opened it."""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, traceback: TracebackType | None) -> None:
        self.close()

    def _all(self, query: Select[str]) -> list[str]:
        with self._engine.connect() as connection:
            return list(connection.execute(query).scalars())


def _created(event: AuditEvent) -> KYBRequest:
    """`request_created` keeps the whole request as its new value."""
    if event.new_value is None:
        raise ValueError(f"the request_created event of {event.request_id} has no request")
    return KYBRequest.model_validate_json(event.new_value)


def _chained(previous: str, data: str) -> str:
    return hashlib.sha256(f"{previous}\n{data}".encode()).hexdigest()
