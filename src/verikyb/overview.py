"""The admin's overall reports, and what they export.

Reports count `request_summaries`: one row per request, rewritten whenever the request changes (at
the end of every run, which every action that changes a request ends with, and when it is created),
so a report over a year of requests is a few queries, not a year of checkpoints read back. A request
created before the table existed, or one whose summary could not be written, is summarised the
first time a report is read. Activity (answers corrected, flags cleared, second reviews) is counted
from the audit log; spend from the ledger (observability/spend.py).

Exports: every request of a period as CSV, and every chat question with its answer as JSON Lines,
for QA and for training. Both hold names and case details, so only admins export them, and each
export is recorded in `admin_events`.
"""

import csv
import io
import json
import logging
import statistics
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, insert, null, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert

from verikyb.audit.log import REQUEST_CREATED, request_as_created
from verikyb.case import CaseView
from verikyb.chat.assistant import DECISION, INSTRUCTION, NO_MODEL, REFUSAL, UNANSWERED
from verikyb.db.engine import at_once
from verikyb.db.schema import admin_events, audit_events, request_summaries
from verikyb.finance.concentration import PortfolioEntry, portfolio_entry
from verikyb.models import DomainModel, FlagStatus, KYBRequest, RequestStatus
from verikyb.observability.spend import COSTED_CALLS

logger = logging.getLogger(__name__)
SUBMITTED_ACTION = "decision_submitted"
ALL_TIME, FOREVER = datetime(2000, 1, 1, tzinfo=UTC), datetime(2200, 1, 1, tzinfo=UTC)  # bounds that include every call
CSV_COLUMNS = (
    "request_id",
    "customer_name",
    "company_number",
    "jurisdiction",
    "created_by",
    "created_at",
    "status",
    "suggested_risk",
    "decided_risk",
    "outcome",
    "overridden",
    "override_reason",
    "decided_by",
    "second_reviewer",
    "submitted_at",
    "hours_to_decision",
    "sent_back",
    "flags",
    "open_flags",
    "failed_step",
    "cost_usd",
    "unpriced_calls",
)


# Keeping the summaries


class RequestSummaries:
    def __init__(self, engine: Engine, now: Any = None) -> None:
        self._engine = engine
        self._now = now or (lambda: datetime.now(UTC))

    def write(self, view: CaseView) -> None:
        """The request's summary as it stands now. Never raises: a report a little behind is better
        than a run that fails for it; the next change, or the next report, writes it again."""
        try:
            self._upsert(self._row(view))
        except Exception:
            logger.exception("the summary of %s could not be written", view.case.request.request_id)

    def behind(self, request_id: str) -> None:
        """The request is about to change: until it is summarised again, lists read the case itself."""
        with at_once(self._engine) as connection:
            connection.execute(update(request_summaries).where(request_summaries.c.request_id == request_id).values(request=null(), portfolio=null()))

    def requests(self) -> tuple[list[KYBRequest], list[str]]:
        """Every request, newest first, as last summarised, and which of them have no summary to go by
        now (a run is changing them, or they were never summarised): those are as they were created."""
        created = select(audit_events.c.event, request_summaries.c.request).join_from(audit_events, request_summaries, audit_events.c.request_id == request_summaries.c.request_id, isouter=True)
        with at_once(self._engine) as connection:
            rows = connection.execute(created.where(audit_events.c.action == REQUEST_CREATED).order_by(audit_events.c.seq.desc())).all()
        listed = [KYBRequest.model_validate(row.request) if row.request else request_as_created(row.event) for row in rows]
        return listed, [request.request_id for request, row in zip(listed, rows, strict=True) if not row.request]

    def portfolio(self) -> list[PortfolioEntry]:
        """What the portfolio measures compare, for every request that has a summary."""
        with at_once(self._engine) as connection:
            return [PortfolioEntry.model_validate(row) for row in connection.execute(select(request_summaries.c.portfolio).where(request_summaries.c.portfolio.is_not(None))).scalars()]

    def missing(self, request_ids: list[str]) -> list[str]:
        """Those of the requests that have no summary yet."""
        with at_once(self._engine) as connection:
            known = set(connection.execute(select(request_summaries.c.request_id)).scalars())
        return [request_id for request_id in request_ids if request_id not in known]

    def _row(self, view: CaseView) -> dict[str, Any]:
        case, request = view.case, view.case.request
        decision = case.decision
        submitted = None
        if request.status == RequestStatus.SUBMITTED:
            with at_once(self._engine) as connection:
                submitted = connection.execute(text("SELECT max(at) FROM audit_events WHERE request_id = :id AND action = :action"), {"id": request.request_id, "action": SUBMITTED_ACTION}).scalar_one()
        return {
            "request_id": request.request_id,
            "customer_name": request.customer_name[:200],
            "company_number": request.company_number,
            "jurisdiction": request.jurisdiction,
            "created_by": request.created_by,
            "created_at": request.created_at,
            "status": request.status,
            "suggested_risk": decision.suggested_risk_level if decision else request.risk_tier,
            "decided_risk": decision.risk_level if decision else None,
            "outcome": decision.outcome if decision else None,
            "overridden": bool(decision and decision.is_override),
            "override_reason": decision.override_reason if decision else None,
            "decided_by": decision.decided_by if decision else None,
            "second_reviewer": decision.second_reviewer if decision else None,
            "submitted_at": submitted,
            "sent_back": len(case.returned_reviews),
            "flags": len(case.flags),
            "open_flags": sum(flag.status is FlagStatus.OPEN for flag in case.flags),
            "failed_step": view.failed.step if view.failed else None,
            "updated_at": self._now(),
            "request": request.model_dump(mode="json"),
            "portfolio": portfolio_entry(case).model_dump(mode="json"),
        }

    def _upsert(self, row: dict[str, Any]) -> None:
        statement = postgres_insert(request_summaries).values(**row)
        statement = statement.on_conflict_do_update(index_elements=[request_summaries.c.request_id], set_={name: statement.excluded[name] for name in row if name != "request_id"})
        with at_once(self._engine) as connection:
            connection.execute(statement)


# The report


class Count(DomainModel):
    key: str
    count: int


class PersonRow(DomainModel):
    user: str
    created: int = 0  # requests (analysts)
    submitted: int = 0  # of those, decided
    median_hours: float | None = None  # from creation to decision, of those decided
    answers_corrected: int = 0
    decisions: int = 0  # reviewers
    overrides: int = 0
    second_reviews: int = 0
    sent_back: int = 0
    flags_cleared: int = 0


class WeekRow(DomainModel):
    week: str  # its Monday, YYYY-MM-DD
    created: int
    submitted: int


class RiskRow(DomainModel):
    tier: str
    suggested: int
    decided: int


class Overview(DomainModel):
    days: int
    created: int
    submitted: int
    open: int  # not yet decided
    failed: int  # stopped on an error, waiting to be run again
    median_hours: float | None  # from creation to the decision, of those decided
    mean_hours: float | None
    overrides: int  # a tier other than the suggested one
    override_rate: float | None  # of the decided
    by_status: list[Count]
    by_outcome: list[Count]
    by_risk: list[RiskRow]
    by_week: list[WeekRow]  # every week of the period, oldest first
    analysts: list[PersonRow]
    reviewers: list[PersonRow]
    spend_usd: float  # on the period's requests, priced calls only
    spend_per_request_usd: float | None
    unpriced_calls: int


class OverviewReports:
    def __init__(self, engine: Engine, now: Any = None) -> None:
        self._engine = engine
        self._now = now or (lambda: datetime.now(UTC))

    def report(self, days: int = 30) -> Overview:
        """The requests created in the last `days` days, today included."""
        since, until = self._period(days)
        with at_once(self._engine) as connection:
            rows = [dict(row) for row in connection.execute(select(request_summaries).where(request_summaries.c.created_at >= since, request_summaries.c.created_at < until)).mappings()]
            activity = self._activity(connection, since, until)
            # Every call ever made for the period's requests: the calls' times are unbounded, the
            # requests' creation is the period.
            spend = (
                connection.execute(
                    text(f"SELECT coalesce(sum(cost), 0) AS cost, count(*) FILTER (WHERE cost IS NULL) AS unpriced FROM ({COSTED_CALLS}) costed WHERE request_id IN (SELECT request_id FROM request_summaries WHERE created_at >= :from AND created_at < :to)"),
                    {"since": ALL_TIME, "until": FOREVER, "from": since, "to": until},
                )
                .mappings()
                .one()
            )
        decided = [row for row in rows if row["submitted_at"] is not None]
        hours = [(row["submitted_at"] - row["created_at"]).total_seconds() / 3600 for row in decided]
        overrides = sum(row["overridden"] for row in decided)
        return Overview(
            days=days,
            created=len(rows),
            submitted=len(decided),
            open=len(rows) - len(decided),
            failed=sum(row["failed_step"] is not None for row in rows),
            median_hours=round(statistics.median(hours), 1) if hours else None,
            mean_hours=round(statistics.fmean(hours), 1) if hours else None,
            overrides=overrides,
            override_rate=round(overrides / len(decided), 3) if decided else None,
            by_status=_counted(row["status"] for row in rows),
            by_outcome=_counted(row["outcome"] for row in decided),
            by_risk=_risks(rows),
            by_week=_weeks(rows, since, until),
            analysts=_analysts(rows, activity),
            reviewers=_reviewers(decided, activity),
            spend_usd=round(float(spend["cost"]), 6),
            spend_per_request_usd=round(float(spend["cost"]) / len(rows), 6) if rows else None,
            unpriced_calls=int(spend["unpriced"]),
        )

    def _period(self, days: int) -> tuple[datetime, datetime]:
        now = self._now()
        today = datetime(now.year, now.month, now.day, tzinfo=UTC)
        return today - timedelta(days=days - 1), today + timedelta(days=1)

    def _activity(self, connection: Any, since: datetime, until: datetime) -> dict[str, dict[str, int]]:
        """How many times each person did each thing in the period, from the audit log."""
        query = text("SELECT action, (event::jsonb)->>'user_id' AS person, count(*) AS n FROM audit_events WHERE at >= :since AND at < :until AND action IN ('answer_edited', 'flag_cleared', 'second_review_approved', 'second_review_returned') GROUP BY 1, 2")
        found: dict[str, dict[str, int]] = {}
        for action, person, n in connection.execute(query, {"since": since, "until": until}):
            found.setdefault(person, {})[action] = int(n)
        return found

    # Exports

    def requests_csv(self, days: int, *, by: str) -> str:
        """Every request created in the period, one row each, with what was spent on it. A value a
        spreadsheet would run as a formula (=, +, -, @ first) is kept as text."""
        since, until = self._period(days)
        query = text(f"""
            SELECT s.*, round(extract(epoch FROM s.submitted_at - s.created_at) / 3600, 1) AS hours_to_decision, spent.cost_usd, spent.unpriced_calls
            FROM request_summaries s
            LEFT JOIN (SELECT request_id, sum(cost) AS cost_usd, count(*) FILTER (WHERE cost IS NULL) AS unpriced_calls FROM ({COSTED_CALLS}) costed GROUP BY request_id) spent ON spent.request_id = s.request_id
            WHERE s.created_at >= :from AND s.created_at < :to ORDER BY s.created_at
        """)
        with at_once(self._engine) as connection:
            rows = connection.execute(query, {"since": ALL_TIME, "until": FOREVER, "from": since, "to": until}).mappings().all()
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(CSV_COLUMNS)
        for row in rows:
            writer.writerow([_cell(row[name]) for name in CSV_COLUMNS])
        self._record(by, "requests_exported", {"days": days, "rows": len(rows)})
        return out.getvalue()

    def chat_jsonl(self, days: int, *, by: str) -> Iterator[str]:
        """Every question asked in the period, one JSON object a line, with its answer (or null if
        it has none yet) and what kind of answer it was."""
        since, until = self._period(days)
        query = text("""
            SELECT q.message_id, q.request_id, q.workspace, q.tab, q.user_id, q.created_at AS asked_at, q.content AS question,
                   a.content AS answer, a.created_at AS answered_at, a.evidence_ids
            FROM chat_messages q LEFT JOIN chat_messages a ON a.reply_to = q.message_id
            WHERE q.role = 'user' AND q.created_at >= :since AND q.created_at < :until ORDER BY q.seq
        """)
        with at_once(self._engine) as connection:
            rows = connection.execute(query, {"since": since, "until": until}).mappings().all()
        self._record(by, "chat_exported", {"days": days, "questions": len(rows)})
        for row in rows:
            yield (
                json.dumps(
                    {
                        "question_id": row["message_id"],
                        "request_id": row["request_id"],
                        "workspace": row["workspace"],
                        "tab": row["tab"],
                        "asked_by": row["user_id"],
                        "asked_at": row["asked_at"].isoformat(),
                        "question": row["question"],
                        "answer": row["answer"],
                        "answered_at": row["answered_at"].isoformat() if row["answered_at"] else None,
                        "evidence_ids": row["evidence_ids"] or [],
                        "answer_kind": _kind(row["answer"]),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

    def _record(self, actor: str, action: str, details: dict[str, Any]) -> None:
        with at_once(self._engine) as connection:
            connection.execute(insert(admin_events).values(at=self._now(), actor=actor, action=action, details=details))


def _kind(answer: str | None) -> str:
    if answer is None:
        return "unanswered"
    return {REFUSAL: "refused: no evidence", INSTRUCTION: "refused: an instruction", DECISION: "refused: asks for a decision", UNANSWERED: "not answered, no model"}.get(answer, "closest evidence, no model" if answer.startswith(NO_MODEL) else "answered")


def _cell(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    if isinstance(value, datetime):
        return value.isoformat()
    return "" if value is None else value


def _counted(values: Iterator[Any]) -> list[Count]:
    counts: dict[str, int] = {}
    for value in values:
        if value is not None:
            counts[str(value)] = counts.get(str(value), 0) + 1
    return [Count(key=key, count=n) for key, n in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


def _risks(rows: list[dict[str, Any]]) -> list[RiskRow]:
    tiers = ("low", "medium", "high")
    return [RiskRow(tier=tier, suggested=sum(row["suggested_risk"] == tier for row in rows), decided=sum(row["decided_risk"] == tier for row in rows)) for tier in tiers]


def _weeks(rows: list[dict[str, Any]], since: datetime, until: datetime) -> list[WeekRow]:
    def monday(moment: datetime) -> str:
        day = moment.astimezone(UTC).date()
        return (day - timedelta(days=day.weekday())).isoformat()

    weeks: dict[str, list[int]] = {}
    day = since
    while day < until:
        weeks.setdefault(monday(day), [0, 0])
        day += timedelta(days=1)
    for row in rows:
        weeks.setdefault(monday(row["created_at"]), [0, 0])[0] += 1
        if row["submitted_at"] is not None and since <= row["submitted_at"] < until:
            weeks.setdefault(monday(row["submitted_at"]), [0, 0])[1] += 1
    return [WeekRow(week=week, created=counts[0], submitted=counts[1]) for week, counts in sorted(weeks.items())]


def _analysts(rows: list[dict[str, Any]], activity: dict[str, dict[str, int]]) -> list[PersonRow]:
    people: dict[str, PersonRow] = {}
    for row in rows:
        person = people.setdefault(row["created_by"], PersonRow(user=row["created_by"]))
        person.created += 1
        person.submitted += row["submitted_at"] is not None
    for user, done in activity.items():
        if "answer_edited" in done:
            people.setdefault(user, PersonRow(user=user)).answers_corrected = done["answer_edited"]
    for person in people.values():
        hours = [(row["submitted_at"] - row["created_at"]).total_seconds() / 3600 for row in rows if row["created_by"] == person.user and row["submitted_at"] is not None]
        person.median_hours = round(statistics.median(hours), 1) if hours else None
    return sorted(people.values(), key=lambda p: (-p.created, p.user))


def _reviewers(decided: list[dict[str, Any]], activity: dict[str, dict[str, int]]) -> list[PersonRow]:
    people: dict[str, PersonRow] = {}
    for row in decided:
        if row["decided_by"]:
            person = people.setdefault(row["decided_by"], PersonRow(user=row["decided_by"]))
            person.decisions += 1
            person.overrides += row["overridden"]
    for user, done in activity.items():
        if done.keys() & {"flag_cleared", "second_review_approved", "second_review_returned"}:
            person = people.setdefault(user, PersonRow(user=user))
            person.flags_cleared = done.get("flag_cleared", 0)
            person.second_reviews = done.get("second_review_approved", 0) + done.get("second_review_returned", 0)
            person.sent_back = done.get("second_review_returned", 0)
    return sorted(people.values(), key=lambda p: (-p.decisions, p.user))
