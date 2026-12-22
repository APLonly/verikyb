"""What the models cost: every call recorded, and the totals an admin reads.

Each call the LLM gateway makes is recorded in `llm_calls`, for the request and the person it was
made for: a pipeline run is charged to the request's analyst, a chat answer to whoever asked. Who
and what come from `SPEND`, a context variable the run and the chat set around their calls; a
call made outside both is charged to "system".

A call no model answered is kept too, with the reason, apart from the totals: when nothing was spent
because nothing worked, the spend page says so.

Dollars are worked out when the spend is read, not when the call is made: the provider's own cost
if it reported one, otherwise the call's tokens at the price an admin set for that model, in force
at the time of the call. So a price added later covers the calls made since its date, and a call
with no price (or no token counts) is shown as unpriced, never as free.
"""

import logging
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine, func, insert, select, text

from verikyb.db.engine import at_once
from verikyb.db.schema import llm_calls, model_prices
from verikyb.models import DomainModel

logger = logging.getLogger(__name__)
SYSTEM = "system"


@dataclass(frozen=True)
class SpendContext:
    """Whom the calls made now are for."""

    user_id: str
    purpose: str  # "pipeline", "chat", "evaluation"
    request_id: str | None = None


SPEND: ContextVar[SpendContext | None] = ContextVar("spend", default=None)


@dataclass(frozen=True)
class Call:
    task: str
    model: str
    input_tokens: int | None
    output_tokens: int | None
    provider_cost_usd: float | None
    streamed: bool
    seconds: float
    error: str | None = None  # why no model answered; such a call cost nothing


class Totals(DomainModel):
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float  # the priced calls' cost: a floor when some are unpriced
    unpriced_calls: int  # no provider cost, and no price or no token counts


class Row(Totals):
    key: str  # the day, model, user or request


class Price(DomainModel):
    model: str
    input_usd_per_million: float
    output_usd_per_million: float
    effective_from: datetime
    set_by: str
    set_at: datetime


class Failure(DomainModel):
    at: datetime
    task: str
    error: str
    answered_since: bool = False  # a model has answered a later call: it is over


class SpendReport(DomainModel):
    today: Totals
    this_month: Totals
    period: Totals  # the last `days` days, today included
    days: int
    by_day: list[Row]  # every day of the period, oldest first, empty days included
    by_model: list[Row]
    by_user: list[Row]
    by_request: list[Row]  # the costliest first
    by_purpose: list[Row]
    unpriced_models: list[str]  # models with calls that have no price: an admin should set one
    prices: list[Price]  # in force now, one per model
    failed_calls: int = 0  # calls no model answered, over the period: they cost nothing
    last_failure: Failure | None = None


class NewPrice(DomainModel):
    model: str
    input_usd_per_million: float
    output_usd_per_million: float
    effective_from: date | None = None  # from the start of that day (UTC); none: from now


# One row per call with its cost: the provider's, or tokens at the price in force at the call's time.
# Shared with the admin's reports (overview.py); `:since` and `:until` bound the calls' times.
COSTED_CALLS = """
    SELECT c.*, CASE
        WHEN c.provider_cost_usd IS NOT NULL THEN c.provider_cost_usd
        WHEN c.input_tokens IS NULL OR c.output_tokens IS NULL OR p.input_usd_per_million IS NULL THEN NULL
        ELSE (c.input_tokens * p.input_usd_per_million + c.output_tokens * p.output_usd_per_million) / 1000000
    END AS cost
    FROM llm_calls c
    LEFT JOIN LATERAL (
        SELECT input_usd_per_million, output_usd_per_million FROM model_prices
        WHERE model = c.model AND effective_from <= c.at ORDER BY effective_from DESC LIMIT 1
    ) p ON true
    WHERE c.at >= :since AND c.at < :until AND c.error IS NULL
"""
_TOTALS = "count(*) AS calls, coalesce(sum(input_tokens), 0) AS input_tokens, coalesce(sum(output_tokens), 0) AS output_tokens, coalesce(sum(cost), 0) AS cost_usd, count(*) FILTER (WHERE cost IS NULL) AS unpriced_calls"

_CUTS = {"day": "to_char(at AT TIME ZONE 'UTC', 'YYYY-MM-DD')", "model": "model", "user": "user_id", "request": "coalesce(request_id, '(none)')", "purpose": "purpose"}
_REPORT = f"WITH costed AS MATERIALIZED ({COSTED_CALLS}), period AS (SELECT * FROM costed WHERE at >= :start) " + " UNION ALL ".join(
    [f"SELECT '{part}' AS part, '' AS key, {_TOTALS} FROM costed WHERE at >= :{since}" for part, since in (("today", "today"), ("month", "month"), ("period", "start"))]
    + [f"SELECT '{part}', {key}, {_TOTALS} FROM period GROUP BY 2" for part, key in _CUTS.items()]
    + [f"SELECT 'unpriced', model, {_TOTALS} FROM period WHERE cost IS NULL AND input_tokens IS NOT NULL GROUP BY 2"]
)
COSTLIEST = 20  # requests listed


class SpendLedger:
    def __init__(self, engine: Engine, now: Any = None) -> None:
        self._engine = engine
        self._now = now or (lambda: datetime.now(UTC))

    def record(self, call: Call) -> None:
        """Records a call for whoever SPEND names. Never raises: a ledger that cannot be written
        must not cost anyone their answer; the failure is logged instead."""
        context = SPEND.get() or SpendContext(SYSTEM, "other")
        try:
            with at_once(self._engine) as connection:
                connection.execute(
                    insert(llm_calls).values(
                        at=self._now(),
                        request_id=context.request_id,
                        user_id=context.user_id,
                        purpose=context.purpose,
                        task=call.task,
                        model=call.model[:200],
                        input_tokens=call.input_tokens,
                        output_tokens=call.output_tokens,
                        provider_cost_usd=call.provider_cost_usd,
                        streamed=call.streamed,
                        seconds=round(call.seconds, 3),
                        error=call.error,
                    )
                )
        except Exception:
            logger.exception("a model call could not be recorded in the spend ledger")

    # Reading

    def report(self, days: int = 30) -> SpendReport:
        """The period's totals, however they are cut, from one query: the database may be far away."""
        now = self._now()
        today = datetime(now.year, now.month, now.day, tzinfo=UTC)
        start, month = today - timedelta(days=days - 1), datetime(now.year, now.month, 1, tzinfo=UTC)
        until = today + timedelta(days=1)
        parts: dict[str, list[Row]] = {}
        with at_once(self._engine) as connection:
            for row in connection.execute(text(_REPORT), {"since": min(start, month), "start": start, "month": month, "today": today, "until": until}).mappings():
                parts.setdefault(row["part"], []).append(Row(key=row["key"], **_numbers(row)))
            answered = select(func.max(llm_calls.c.at)).where(llm_calls.c.error.is_(None)).scalar_subquery()
            failures = connection.execute(select(llm_calls.c.at, llm_calls.c.task, llm_calls.c.error, (answered > llm_calls.c.at).label("over"), func.count().over().label("total")).where(llm_calls.c.error.is_not(None), llm_calls.c.at >= start).order_by(llm_calls.c.at.desc()).limit(1)).first()
            prices = self._prices(connection, now)

        def cut(part: str) -> list[Row]:
            return sorted(parts.get(part, []), key=lambda row: row.key)

        def total(part: str) -> Totals:
            return Totals(**parts[part][0].model_dump(exclude={"key"}))

        by_day = {row.key: row for row in cut("day")}
        return SpendReport(
            today=total("today"),
            this_month=total("month"),
            period=total("period"),
            days=days,
            by_day=[by_day.get(day, _empty(day)) for day in ((start + timedelta(days=n)).date().isoformat() for n in range(days))],
            by_model=cut("model"),
            by_user=cut("user"),
            by_request=sorted(cut("request"), key=lambda row: (-row.cost_usd, -row.calls))[:COSTLIEST],
            by_purpose=cut("purpose"),
            unpriced_models=[row.key for row in cut("unpriced")],
            prices=prices,
            failed_calls=failures.total if failures else 0,
            last_failure=Failure(at=failures.at, task=failures.task, error=failures.error, answered_since=bool(failures.over)) if failures else None,
        )

    def request_cost(self, request_id: str) -> Totals:
        """Everything spent on one request, ever."""
        with at_once(self._engine) as connection:
            row = connection.execute(text(f"SELECT {_TOTALS} FROM ({COSTED_CALLS} AND c.request_id = :request) costed"), {"since": datetime(2000, 1, 1, tzinfo=UTC), "until": self._now() + timedelta(days=1), "request": request_id}).mappings().one()
        return Totals(**_numbers(row))

    # Prices

    def set_price(self, price: NewPrice, *, by: str) -> Price:
        """A price from a moment on (the start of a day, or now). Past calls keep the price they
        were made at, unless the new one starts before them."""
        if price.input_usd_per_million < 0 or price.output_usd_per_million < 0:
            raise ValueError("a price cannot be negative")
        now = self._now()
        effective = datetime(price.effective_from.year, price.effective_from.month, price.effective_from.day, tzinfo=UTC) if price.effective_from else now
        saved = Price(model=price.model.strip(), input_usd_per_million=price.input_usd_per_million, output_usd_per_million=price.output_usd_per_million, effective_from=effective, set_by=by, set_at=now)
        if not saved.model:
            raise ValueError("name the model, as the calls show it")
        with self._engine.begin() as connection:
            connection.execute(model_prices.delete().where(model_prices.c.model == saved.model, model_prices.c.effective_from == effective))  # the same moment: replaced
            connection.execute(insert(model_prices).values(**saved.model_dump()))
        return saved

    def prices(self) -> list[Price]:
        with at_once(self._engine) as connection:
            return self._prices(connection, self._now())

    # Helpers

    def _prices(self, connection: Any, now: datetime) -> list[Price]:
        query = select(model_prices).where(model_prices.c.effective_from <= now).order_by(model_prices.c.model, model_prices.c.effective_from.desc()).distinct(model_prices.c.model)
        rows = connection.execute(query).mappings()
        return [Price(model=row["model"], input_usd_per_million=float(row["input_usd_per_million"]), output_usd_per_million=float(row["output_usd_per_million"]), effective_from=row["effective_from"], set_by=row["set_by"], set_at=row["set_at"]) for row in rows]


def _numbers(row: Any) -> dict[str, Any]:
    return {"calls": int(row["calls"]), "input_tokens": int(row["input_tokens"]), "output_tokens": int(row["output_tokens"]), "cost_usd": float(row["cost_usd"] or Decimal(0)), "unpriced_calls": int(row["unpriced_calls"])}


def _empty(key: str) -> Row:
    return Row(key=key, calls=0, input_tokens=0, output_tokens=0, cost_usd=0.0, unpriced_calls=0)
