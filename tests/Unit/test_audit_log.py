import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from verikyb.audit.log import REQUEST_CREATED, AuditLog, RequestIdTakenError
from verikyb.models import KYBRequest, Persona

ANALYST = ("analyst-1", Persona.ANALYST)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "audit.sqlite"  # the folder does not exist yet


@pytest.fixture
def log(path: Path) -> Iterator[AuditLog]:
    with AuditLog(path) as audit:
        yield audit


def test_each_event_records_who_what_when_and_why(log: AuditLog) -> None:
    event = log.record("KYB-01", *ANALYST, "answer_edited", target="nature_of_business", old_value="Freight", new_value="Freight forwarding", reason="Per the website")

    [stored] = log.events("KYB-01")
    assert stored == event
    assert (stored.user_id, stored.persona, stored.action, stored.target) == ("analyst-1", Persona.ANALYST, "answer_edited", "nature_of_business")
    assert (stored.old_value, stored.new_value, stored.reason) == ("Freight", "Freight forwarding", "Per the website")
    assert stored.at.tzinfo is not None


def test_events_come_back_in_the_order_they_were_recorded(log: AuditLog) -> None:
    actions = [f"step_{n}" for n in range(50)]  # many within the same microsecond
    for action in actions:
        log.record("KYB-01", *ANALYST, action)
    log.record("KYB-02", *ANALYST, "other_request")

    assert [event.action for event in log.events("KYB-01")] == actions
    assert log.events("KYB-03") == []


def test_an_invalid_event_is_never_stored(log: AuditLog) -> None:
    with pytest.raises(ValidationError):
        log.record("REQ-1", *ANALYST, "status_changed")
    with pytest.raises(ValidationError):
        log.record("KYB-01", *ANALYST, "")

    assert log.verify() is None


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_events SET action = 'nothing_happened'",
        "DELETE FROM audit_events",
        "INSERT OR REPLACE INTO audit_events (seq, event_id, request_id, action, at, event, hash) SELECT seq, event_id, request_id, 'rewritten', at, event, hash FROM audit_events",
    ],
)
def test_history_cannot_be_rewritten_through_the_database(log: AuditLog, path: Path, statement: str) -> None:
    log.record("KYB-01", *ANALYST, "decision_submitted", new_value="reject")
    other = sqlite3.connect(path)
    other.execute("PRAGMA recursive_triggers = ON")

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        other.execute(statement)
    other.close()

    assert [event.action for event in log.events("KYB-01")] == ["decision_submitted"]


def test_an_edit_that_gets_past_the_triggers_is_detected(log: AuditLog, path: Path) -> None:
    for action in ("request_created", "decision_submitted", "pdf_downloaded"):
        log.record("KYB-01", *ANALYST, action)
    assert log.verify() is None
    tampered = log.events("KYB-01")[1]
    other = sqlite3.connect(path)
    other.executescript("DROP TRIGGER audit_no_update;")
    other.execute("UPDATE audit_events SET event = replace(event, 'decision_submitted', 'decision_withdrawn') WHERE event_id = ?", (tampered.event_id,))
    other.commit()
    other.close()

    assert log.verify() == tampered.event_id


def test_a_deleted_event_is_detected_at_the_next_one(log: AuditLog, path: Path) -> None:
    for action in ("request_created", "decision_submitted", "pdf_downloaded"):
        log.record("KYB-01", *ANALYST, action)
    _, second, third = log.events("KYB-01")
    other = sqlite3.connect(path)
    other.executescript("DROP TRIGGER audit_no_delete;")
    other.execute("DELETE FROM audit_events WHERE event_id = ?", (second.event_id,))
    other.commit()
    other.close()

    assert log.verify() == third.event_id


def test_request_ids_count_up_from_the_created_requests(log: AuditLog) -> None:
    assert log.next_request_id() == "KYB-01"
    for number in range(1, 10):
        log.record(f"KYB-{number:02d}", *ANALYST, REQUEST_CREATED)
    log.record("KYB-50", *ANALYST, "answer_edited")  # not a creation: does not count

    assert log.next_request_id() == "KYB-10"  # numerically after KYB-09, not as text


def test_ids_go_past_99(log: AuditLog) -> None:
    log.record("KYB-99", *ANALYST, REQUEST_CREATED)

    assert log.next_request_id() == "KYB-100"


def test_two_requests_can_never_share_an_id(log: AuditLog) -> None:
    log.record("KYB-01", *ANALYST, REQUEST_CREATED)

    with pytest.raises(RequestIdTakenError, match="KYB-01 has already been created"):
        log.record("KYB-01", "analyst-2", Persona.ANALYST, REQUEST_CREATED)

    assert len(log.events("KYB-01")) == 1
    assert log.verify() is None  # the refused event left no trace in the chain


def test_threads_can_share_one_log(log: AuditLog) -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda n: log.record("KYB-01", *ANALYST, f"step_{n}"), range(40)))

    assert len(log.events("KYB-01")) == 40
    assert log.verify() is None


def test_events_survive_a_restart(path: Path) -> None:
    with AuditLog(path) as first:
        first.record("KYB-01", *ANALYST, REQUEST_CREATED)
    with AuditLog(path) as second:  # the schema is applied again, harmlessly
        second.record("KYB-01", *ANALYST, "status_changed")

        assert [event.action for event in second.events("KYB-01")] == [REQUEST_CREATED, "status_changed"]
        assert second.verify() is None
        assert second.next_request_id() == "KYB-02"


def test_created_requests_are_read_back_oldest_first(log: AuditLog) -> None:
    requests = [KYBRequest(request_id=f"KYB-0{n}", customer_name=f"Company {n}", jurisdiction="GB", created_by="analyst-1", created_at=datetime(2026, 12, n, tzinfo=UTC)) for n in (1, 2)]
    for request in requests:
        log.record(request.request_id, *ANALYST, REQUEST_CREATED, new_value=request.model_dump_json())
    log.record("KYB-01", *ANALYST, "status_changed")  # not a creation

    assert log.created_requests() == requests
    assert log.created_request("KYB-02") == requests[1]
    assert log.created_request("KYB-03") is None
