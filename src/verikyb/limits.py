"""The run limits an admin sets in the console: how many tokens, and how many model calls, one run of
the agents may use.

Without a value set, `config/thresholds.yaml` holds the default. Each change is a new row in the
append-only `settings` table: the newest row is the value, and the ones before it are who changed
it, when, and from what. A run reads the limits when it starts, so a change applies from the next
run (a resumed request starts a new run); a run already going keeps the limits it started with.
"""

from datetime import UTC, datetime
from typing import Any

from pydantic import Field
from sqlalchemy import Engine, func, insert, select

from verikyb.config import Budgets
from verikyb.db.engine import at_once
from verikyb.db.schema import settings
from verikyb.models import DomainModel

MIN_RUN_TOKENS, MAX_RUN_TOKENS = 1_000, 5_000_000
MIN_RUN_CALLS, MAX_RUN_CALLS = 1, 500
FEW_TOKENS = 50_000  # below this, most runs will fall back to code before the report: worth a warning


class RunLimits(DomainModel):
    run_tokens: int = Field(ge=MIN_RUN_TOKENS, le=MAX_RUN_TOKENS, description="Input and output tokens over every model call of one run")
    run_llm_calls: int = Field(ge=MIN_RUN_CALLS, le=MAX_RUN_CALLS, description="Model calls in one run: the limit for a provider that reports no token counts")


class LimitChange(DomainModel):
    key: str
    old_value: int | None  # None: it was the default
    new_value: int
    set_by: str
    set_at: datetime


class RunLimitsView(DomainModel):
    current: RunLimits
    defaults: RunLimits  # from config/thresholds.yaml, when no value is set
    history: list[LimitChange]  # newest first


class RunLimitStore:
    def __init__(self, engine: Engine, defaults: Budgets, now: Any = None) -> None:
        self._engine = engine
        self._defaults = RunLimits(run_tokens=defaults.run_tokens, run_llm_calls=defaults.run_llm_calls)
        self._now = now or (lambda: datetime.now(UTC))

    def current(self) -> RunLimits:
        """The newest value of each limit, or its default."""
        values = self._defaults.model_dump()
        newest = select(settings.c.key, settings.c.value).where(settings.c.key.in_(values), settings.c.seq.in_(select(func.max(settings.c.seq)).group_by(settings.c.key)))
        with at_once(self._engine) as connection:
            values |= {key: int(value) for key, value in connection.execute(newest)}
        return RunLimits(**values)

    def budgets(self, base: Budgets) -> Budgets:
        """A run's budget: the file's, with the limits an admin set."""
        return base.model_copy(update=self.current().model_dump())

    def view(self) -> RunLimitsView:
        return RunLimitsView(current=self.current(), defaults=self._defaults, history=self._history())

    def set(self, limits: RunLimits, *, by: str) -> RunLimitsView:
        """Records each limit that changes; one set to its present value adds nothing."""
        present = self.current()
        now = self._now()
        changed = [{"key": key, "value": value, "set_by": by, "set_at": now} for key, value in limits.model_dump().items() if getattr(present, key) != value]
        if changed:
            with at_once(self._engine) as connection:
                connection.execute(insert(settings), changed)
        return self.view()

    def _history(self) -> list[LimitChange]:
        keys = list(self._defaults.model_dump())
        with at_once(self._engine) as connection:
            rows = connection.execute(select(settings).where(settings.c.key.in_(keys)).order_by(settings.c.seq)).mappings().all()
        changes, before = [], dict.fromkeys(keys)
        for row in rows:
            changes.append(LimitChange(key=row["key"], old_value=before[row["key"]], new_value=int(row["value"]), set_by=row["set_by"], set_at=row["set_at"]))
            before[row["key"]] = int(row["value"])
        return list(reversed(changes))
