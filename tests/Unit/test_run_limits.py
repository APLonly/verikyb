"""The run limits an admin sets: the defaults from the file until a value is set, each change kept
in order with who made it and the value before, and a run that reads them when it starts. The
gateway holds a run to its token limit before each call, by an estimate of the prompt."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from verikyb.agents.runner import open_pipeline
from verikyb.config import Budgets, load_thresholds
from verikyb.limits import MAX_RUN_TOKENS, MIN_RUN_TOKENS, RunLimits, RunLimitStore
from verikyb.llm.gateway import LLMGateway, LLMUnavailableError, ModelTask, estimate_tokens
from verikyb.observability.costs import RUN_USAGE, RunUsage
from verikyb.settings import Settings, SourceMode

CONFIG = Path(__file__).resolve().parents[2] / "config"
DEFAULTS = load_thresholds(CONFIG).budgets


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        self.now += timedelta(minutes=1)
        return self.now


@pytest.fixture
def store(db_engine: Engine) -> RunLimitStore:
    return RunLimitStore(db_engine, DEFAULTS, now=Clock())


# The store


def test_until_an_admin_sets_one_the_files_limits_apply(store: RunLimitStore) -> None:
    view = store.view()

    assert view.current == view.defaults == RunLimits(run_tokens=DEFAULTS.run_tokens, run_llm_calls=DEFAULTS.run_llm_calls)
    assert view.history == []


def test_a_change_applies_and_is_kept_with_who_made_it_and_the_value_before(store: RunLimitStore) -> None:
    store.set(RunLimits(run_tokens=120_000, run_llm_calls=DEFAULTS.run_llm_calls), by="admin-1")
    view = store.set(RunLimits(run_tokens=90_000, run_llm_calls=40), by="boss")

    assert view.current == RunLimits(run_tokens=90_000, run_llm_calls=40)
    assert [(c.key, c.old_value, c.new_value, c.set_by) for c in view.history] == [
        ("run_llm_calls", None, 40, "boss"),  # newest first; it was the default before
        ("run_tokens", 120_000, 90_000, "boss"),
        ("run_tokens", None, 120_000, "admin-1"),
    ]


def test_setting_a_limit_to_its_present_value_records_nothing(store: RunLimitStore) -> None:
    store.set(RunLimits(run_tokens=DEFAULTS.run_tokens, run_llm_calls=DEFAULTS.run_llm_calls), by="admin-1")

    assert store.view().history == []


def test_a_runs_budget_takes_the_limits_and_keeps_the_files_other_values(store: RunLimitStore) -> None:
    store.set(RunLimits(run_tokens=60_000, run_llm_calls=12), by="admin-1")

    budget = store.budgets(DEFAULTS)

    assert (budget.run_tokens, budget.run_llm_calls) == (60_000, 12)
    assert (budget.run_tool_calls, budget.run_seconds, budget.screening_tool_calls) == (DEFAULTS.run_tool_calls, DEFAULTS.run_seconds, DEFAULTS.screening_tool_calls)


@pytest.mark.parametrize("tokens", [MIN_RUN_TOKENS - 1, MAX_RUN_TOKENS + 1, 0, -5])
def test_a_limit_out_of_bounds_is_refused_when_read(tokens: int) -> None:
    with pytest.raises(ValidationError):
        RunLimits(run_tokens=tokens, run_llm_calls=10)


def test_the_history_cannot_be_rewritten(store: RunLimitStore, db_engine: Engine) -> None:
    store.set(RunLimits(run_tokens=70_000, run_llm_calls=10), by="admin-1")

    with pytest.raises(DBAPIError, match="append-only"), db_engine.begin() as connection:
        connection.execute(text("UPDATE settings SET set_by = 'nobody'"))


# The run reads them when it starts


@pytest.mark.anyio
async def test_a_run_starts_with_the_limits_set_then(tmp_path: Path, db_engine: Engine) -> None:
    RunLimitStore(db_engine, DEFAULTS).set(RunLimits(run_tokens=33_000, run_llm_calls=7), by="admin-1")
    seen: list[Budgets] = []

    class Noting:
        async def complete(self, *args: Any, **kwargs: Any) -> Any:
            usage = RUN_USAGE.get()
            assert usage is not None
            seen.append(usage.budget)
            raise LLMUnavailableError("this model only looks")

    settings = Settings(sources=SourceMode.REPLAY, config_dir=CONFIG, fixtures_dir=CONFIG.parent / "data" / "fixtures", sanctions_dir=tmp_path / "lists", sanctions_lists=[], state_dir=tmp_path / "state")
    async with open_pipeline(settings, llm=Noting()) as pipeline:  # type: ignore[arg-type]
        await pipeline.start("Ardent Freight Services Ltd", "GB", "99000103", [], "analyst-1")

    assert seen
    assert {(budget.run_tokens, budget.run_llm_calls) for budget in seen} == {(33_000, 7)}


# The gateway holds a run to its token limit


PROMPT = [{"role": "user", "content": "Extract the company name from this certificate. " * 50}]


def _in_run(tokens: int, spent: int = 0) -> Any:
    usage = RunUsage(DEFAULTS.model_copy(update={"run_tokens": tokens}))
    usage.input_tokens = spent
    return RUN_USAGE.set(usage)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch, fake_gateway: Callable[..., LLMGateway]) -> tuple[LLMGateway, list[dict[str, Any]]]:
    """A gateway whose provider calls are noted, options and all."""
    gateway = fake_gateway()
    calls: list[dict[str, Any]] = []
    real = gateway._router.acompletion

    async def noted(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return await real(**kwargs)

    monkeypatch.setattr(gateway._router, "acompletion", noted)
    return gateway, calls


def test_a_prompt_is_estimated_from_its_text_images_and_tools() -> None:
    plain = estimate_tokens(PROMPT)  # type: ignore[arg-type]
    with_image = estimate_tokens([{"role": "user", "content": [{"type": "text", "text": PROMPT[0]["content"]}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}])
    with_tools = estimate_tokens(PROMPT, {"tools": [{"type": "function", "function": {"name": "lookup_company", "description": "Look a company up by its number " * 20}}]})  # type: ignore[arg-type]

    assert 400 <= plain <= 600  # 50 sentences of 9 or so tokens
    assert with_image - plain >= 1_000
    assert with_tools > plain + 100


@pytest.mark.anyio
async def test_a_prompt_is_counted_off_the_event_loop(sent: tuple[LLMGateway, list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch) -> None:
    """A long prompt takes a while to count, and the first count loads the word list: nobody else waits for it."""
    counted_in: list[threading.Thread] = []

    def noted(messages: Any, options: Any = None) -> int:
        counted_in.append(threading.current_thread())
        return 100

    monkeypatch.setattr("verikyb.llm.gateway.estimate_tokens", noted)
    token = _in_run(tokens=10_000)
    try:
        await sent[0].complete(ModelTask.EXTRACTION, PROMPT)  # type: ignore[arg-type]
    finally:
        RUN_USAGE.reset(token)

    assert len(counted_in) == 1
    assert counted_in != [threading.current_thread()]


@pytest.mark.anyio
async def test_a_call_that_would_pass_the_runs_token_limit_is_refused_before_it_is_sent(sent: tuple[LLMGateway, list[dict[str, Any]]]) -> None:
    gateway, calls = sent
    token = _in_run(tokens=10_000, spent=9_800)
    try:
        with pytest.raises(LLMUnavailableError, match=r"would pass the run's budget of 10,000 tokens \(200 left\)"):
            await gateway.complete(ModelTask.EXTRACTION, PROMPT)  # type: ignore[arg-type]
    finally:
        RUN_USAGE.reset(token)

    assert calls == []  # nothing reached the provider


@pytest.mark.anyio
async def test_near_the_limit_the_answer_is_capped_to_what_is_left(sent: tuple[LLMGateway, list[dict[str, Any]]]) -> None:
    gateway, calls = sent
    estimate = estimate_tokens(PROMPT)  # type: ignore[arg-type]
    token = _in_run(tokens=10_000, spent=10_000 - estimate - 1_000)
    try:
        await gateway.complete(ModelTask.EXTRACTION, PROMPT)  # type: ignore[arg-type]
    finally:
        RUN_USAGE.reset(token)

    assert calls[0]["max_tokens"] == 1_000


@pytest.mark.anyio
@pytest.mark.parametrize("in_run", [True, False], ids=["far from the limit", "outside a run"])
async def test_with_room_or_outside_a_run_the_answer_is_not_capped(sent: tuple[LLMGateway, list[dict[str, Any]]], in_run: bool) -> None:
    gateway, calls = sent
    token = _in_run(tokens=400_000) if in_run else None
    try:
        await gateway.complete(ModelTask.EXTRACTION, PROMPT)  # type: ignore[arg-type]
    finally:
        if token is not None:
            RUN_USAGE.reset(token)

    assert "max_tokens" not in calls[0]  # a model's own output limit is never exceeded by asking for more
