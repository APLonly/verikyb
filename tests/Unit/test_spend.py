"""The spend ledger: every model call recorded for whom it was made, and dollars worked out when the
spend is read: the provider's own cost first, otherwise the tokens at the price in force on the
call's day, or at the model's first price if the call is older; a call with neither is unpriced,
never free."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import Engine, create_engine, insert, text

from verikyb.db.schema import model_prices
from verikyb.observability.spend import SPEND, Call, NewPrice, Price, SpendContext, SpendLedger

MODEL = "openai/gpt-oss-20b"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ledger(db_engine: Engine, clock: Clock) -> SpendLedger:
    return SpendLedger(db_engine, now=clock)


def _call(model: str = MODEL, tokens: tuple[int | None, int | None] = (1_000, 500), cost: float | None = None, streamed: bool = False) -> Call:
    return Call("chat", model, tokens[0], tokens[1], cost, streamed, 0.5)


def _record(ledger: SpendLedger, call: Call, user: str = "analyst-1", request: str | None = "KYB-01", purpose: str = "pipeline") -> None:
    token = SPEND.set(SpendContext(user, purpose, request))
    try:
        ledger.record(call)
    finally:
        SPEND.reset(token)


def _price(ledger: SpendLedger, usd: float, model: str = MODEL, day: date | None = None) -> Price:
    """A price for a million tokens in; tokens out are free."""
    return ledger.set_price(NewPrice(model=model, input_usd_per_million=usd, output_usd_per_million=0, effective_from=day), by="admin-1")


def test_a_call_is_charged_to_whom_the_context_names_and_to_system_otherwise(ledger: SpendLedger) -> None:
    _record(ledger, _call(), user="asha", request="KYB-07", purpose="chat")
    ledger.record(_call())  # outside any run or chat

    report = ledger.report(7)

    assert {row.key for row in report.by_user} == {"asha", "system"}
    assert {row.key for row in report.by_request} == {"KYB-07", "(none)"}
    assert {row.key for row in report.by_purpose} == {"chat", "other"}


def test_without_a_price_the_tokens_count_but_the_cost_is_unpriced_never_zero(ledger: SpendLedger) -> None:
    _record(ledger, _call())

    totals = ledger.report(7).today

    assert (totals.calls, totals.input_tokens, totals.output_tokens) == (1, 1_000, 500)
    assert (totals.cost_usd, totals.unpriced_calls) == (0.0, 1)
    assert ledger.report(7).unpriced_models == [MODEL]


def test_a_price_turns_tokens_into_dollars(ledger: SpendLedger) -> None:
    ledger.set_price(NewPrice(model=MODEL, input_usd_per_million=0.20, output_usd_per_million=0.80, effective_from=date(2026, 12, 1)), by="admin-1")
    _record(ledger, _call(tokens=(1_000_000, 500_000)))

    totals = ledger.report(7).today

    assert totals.cost_usd == pytest.approx(0.20 + 0.40)
    assert totals.unpriced_calls == 0
    assert ledger.report(7).unpriced_models == []


def test_the_providers_own_cost_wins_over_the_price(ledger: SpendLedger) -> None:
    ledger.set_price(NewPrice(model=MODEL, input_usd_per_million=100, output_usd_per_million=100, effective_from=date(2026, 12, 1)), by="admin-1")
    _record(ledger, _call(cost=0.0123))

    assert ledger.report(7).today.cost_usd == pytest.approx(0.0123)


def test_each_call_keeps_the_price_in_force_on_its_day(ledger: SpendLedger, clock: Clock) -> None:
    ledger.set_price(NewPrice(model=MODEL, input_usd_per_million=1, output_usd_per_million=0, effective_from=date(2026, 12, 1)), by="admin-1")
    clock.now = datetime(2026, 12, 10, tzinfo=UTC)
    _record(ledger, _call(tokens=(1_000_000, 0)))  # at $1
    clock.now = datetime(2026, 12, 15, tzinfo=UTC)
    ledger.set_price(NewPrice(model=MODEL, input_usd_per_million=3, output_usd_per_million=0), by="admin-1")  # from now
    _price(ledger, 9, day=date(2027, 1, 1))  # announced, not in force yet
    clock.now = datetime(2026, 12, 20, tzinfo=UTC)
    _record(ledger, _call(tokens=(1_000_000, 0)))  # at $3

    report = ledger.report(30)

    assert report.period.cost_usd == pytest.approx(4.0)
    assert [p.input_usd_per_million for p in report.prices] == [3.0]  # the one in force now


def test_a_models_first_price_covers_the_calls_already_made_and_a_later_one_leaves_them(ledger: SpendLedger, clock: Clock) -> None:
    clock.now = datetime(2026, 12, 10, 9, tzinfo=UTC)
    _record(ledger, _call(tokens=(2_000_000, 0)))
    clock.now = datetime(2026, 12, 15, 9, tzinfo=UTC)
    _record(ledger, _call(tokens=(2_000_000, 0)))
    assert ledger.report(30).unpriced_models == [MODEL]

    clock.now = datetime(2026, 12, 15, 14, tzinfo=UTC)
    _price(ledger, 0.5)
    first = ledger.report(30)
    clock.now = datetime(2026, 12, 16, 9, tzinfo=UTC)
    _price(ledger, 5)
    _record(ledger, _call(tokens=(2_000_000, 0)))
    later = ledger.report(30)

    assert (first.period.cost_usd, first.period.unpriced_calls, first.unpriced_models) == (pytest.approx(2.0), 0, [])
    assert later.period.cost_usd == pytest.approx(2.0 + 10.0)


def test_a_price_saved_without_a_day_counts_for_the_whole_day(ledger: SpendLedger, clock: Clock) -> None:
    _price(ledger, 1, day=date(2026, 12, 1))
    _record(ledger, _call(tokens=(1_000_000, 0)))  # at noon
    clock.now += timedelta(hours=2)
    saved = _price(ledger, 3)

    assert saved.effective_from == datetime(2026, 12, 21, tzinfo=UTC)
    assert ledger.report(7).today.cost_usd == pytest.approx(3.0)


@pytest.mark.parametrize("name", [MODEL, "OpenAI/GPT-OSS-20B"])
@pytest.mark.parametrize("saved_at", [datetime(2026, 12, 21, tzinfo=UTC), datetime(2026, 12, 21, 11, 40, tzinfo=UTC)])  # prices once counted from the minute they were saved
def test_a_price_saved_again_for_its_day_corrects_it_everywhere(ledger: SpendLedger, clock: Clock, db_engine: Engine, name: str, saved_at: datetime) -> None:
    _record(ledger, _call(tokens=(1_000_000, 0)))
    with db_engine.begin() as connection:
        connection.execute(insert(model_prices).values(model=name, input_usd_per_million=70, output_usd_per_million=0, effective_from=saved_at, set_by="admin-1", set_at=saved_at))  # meant as 0.07
    assert ledger.report(7).today.cost_usd == pytest.approx(70)

    clock.now += timedelta(days=1)
    _record(ledger, _call(tokens=(1_000_000, 0)))
    _price(ledger, 0.07, day=date(2026, 12, 21))

    assert ledger.report(7).period.cost_usd == pytest.approx(0.14)
    assert [(price.model, price.input_usd_per_million) for price in ledger.prices()] == [(MODEL, 0.07)]


def test_a_model_is_one_model_with_or_without_capitals(ledger: SpendLedger) -> None:
    for name in ("deepseek-ai/DeepSeek-V3", "deepseek-ai/deepseek-v3", "deepseek-ai/DeepSeek-V3"):  # one provider answers with both
        _record(ledger, _call(name, tokens=(1_000_000, 0)))
    before = ledger.report(7)

    _price(ledger, 0.32, model="deepseek-ai/DeepSeek-V3", day=date(2026, 12, 1))
    after = ledger.report(7)
    _price(ledger, 0.50, model="deepseek-ai/deepseek-v3")  # its next price, under the other name
    repriced = ledger.report(7)

    assert before.unpriced_models == ["deepseek-ai/deepseek-v3"]
    assert [(row.key, row.calls, row.unpriced_calls) for row in after.by_model] == [("deepseek-ai/deepseek-v3", 3, 0)]
    assert after.today.cost_usd == pytest.approx(0.96)
    assert after.unpriced_models == []
    assert (repriced.today.calls, repriced.today.cost_usd) == (3, pytest.approx(1.50))  # each call once, at one price
    assert [price.input_usd_per_million for price in repriced.prices] == [0.50]


@pytest.mark.parametrize("day", [None, date(2026, 12, 1), date(2026, 12, 21), date(2027, 1, 15)])
def test_a_model_with_a_price_in_the_list_is_never_said_to_have_none(ledger: SpendLedger, day: date | None) -> None:
    _record(ledger, _call())
    _record(ledger, _call("meta-llama/llama-4-scout"))

    _price(ledger, 1, day=day)
    report = ledger.report(7)

    assert [price.model for price in report.prices] == [MODEL]
    assert report.unpriced_models == ["meta-llama/llama-4-scout"]
    assert report.today.unpriced_calls == 1


def test_a_price_sent_again_while_the_first_is_being_saved_is_not_an_error(ledger: SpendLedger, db_engine: Engine) -> None:
    day = datetime(2026, 12, 21, tzinfo=UTC)
    with ThreadPoolExecutor(1) as pool, db_engine.connect() as first, db_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as watcher:
        first.execute(insert(model_prices).values(model=MODEL, input_usd_per_million=7, output_usd_per_million=0, effective_from=day, set_by="admin-1", set_at=day))
        second = pool.submit(_price, ledger, 0.07)
        while not second.done() and not watcher.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'")).scalar_one():
            time.sleep(0.01)  # until it waits for the first
        first.commit()
        second.result(timeout=10)

    assert [price.input_usd_per_million for price in ledger.prices()] == [0.07]


def test_a_call_whose_provider_reported_no_tokens_stays_unpriced_even_with_a_price(ledger: SpendLedger) -> None:
    ledger.set_price(NewPrice(model=MODEL, input_usd_per_million=1, output_usd_per_million=1, effective_from=date(2026, 12, 1)), by="admin-1")
    _record(ledger, _call(tokens=(None, None), streamed=True))

    report = ledger.report(7)

    assert (report.today.unpriced_calls, report.today.cost_usd) == (1, 0.0)
    assert report.unpriced_models == []  # a price would not help: nothing to multiply


def test_every_day_of_the_period_is_listed_empty_days_included(ledger: SpendLedger, clock: Clock) -> None:
    clock.now = datetime(2026, 12, 19, 23, 59, tzinfo=UTC)
    _record(ledger, _call())
    clock.now = datetime(2026, 12, 21, 0, 1, tzinfo=UTC)
    _record(ledger, _call())

    by_day = ledger.report(3).by_day

    assert [(row.key, row.calls) for row in by_day] == [("2026-12-19", 1), ("2026-12-20", 0), ("2026-12-21", 1)]


def test_today_this_month_and_the_period_count_their_own_calls(ledger: SpendLedger, clock: Clock) -> None:
    for when in (datetime(2026, 11, 30, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC), datetime(2026, 12, 21, 8, tzinfo=UTC)):
        clock.now = when
        _record(ledger, _call())
    clock.now = datetime(2026, 12, 21, 12, tzinfo=UTC)

    report = ledger.report(30)

    assert (report.today.calls, report.this_month.calls, report.period.calls) == (1, 2, 3)


def test_the_costliest_requests_come_first(ledger: SpendLedger) -> None:
    ledger.set_price(NewPrice(model=MODEL, input_usd_per_million=1, output_usd_per_million=0, effective_from=date(2026, 12, 1)), by="admin-1")
    for request, tokens in (("KYB-01", 1_000), ("KYB-02", 9_000), ("KYB-03", 5_000)):
        _record(ledger, _call(tokens=(tokens, 0)), request=request)

    assert [row.key for row in ledger.report(7).by_request] == ["KYB-02", "KYB-03", "KYB-01"]


@pytest.mark.parametrize(("model", "price", "message"), [(MODEL, -1.0, "cannot be negative"), ("  ", 1.0, "name the model")])
def test_a_price_that_makes_no_sense_is_refused(ledger: SpendLedger, model: str, price: float, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ledger.set_price(NewPrice(model=model, input_usd_per_million=price, output_usd_per_million=1), by="admin-1")


def test_a_ledger_that_cannot_be_written_never_costs_anyone_their_answer(caplog: pytest.LogCaptureFixture) -> None:
    broken = SpendLedger(create_engine("postgresql+psycopg://nobody:nothing@127.0.0.1:1/none", connect_args={"connect_timeout": 1}))

    broken.record(_call())  # does not raise

    assert "could not be recorded in the spend ledger" in caplog.text


def test_a_failure_is_over_once_a_later_call_was_answered(ledger: SpendLedger, clock: Clock) -> None:
    refused = Call("chat", "", None, None, None, True, 0.5, error="the model provider refused the API key")
    reports = []
    for call in (refused, _call(), refused):
        ledger.record(call)
        reports.append(ledger.report(7))
        clock.now += timedelta(hours=1)

    failures = [report.last_failure for report in reports]
    assert [failure.answered_since for failure in failures if failure] == [False, True, False]
    assert [report.failed_calls for report in reports] == [1, 1, 2]
    assert [report.today.calls for report in reports] == [0, 1, 1]  # a call nobody answered is not one of the calls paid for


def test_one_requests_whole_spend(ledger: SpendLedger, clock: Clock) -> None:
    _record(ledger, _call(cost=0.5), request="KYB-01")
    clock.now += timedelta(days=200)  # long ago, still counted
    _record(ledger, _call(cost=0.25), request="KYB-01")
    _record(ledger, _call(cost=9.0), request="KYB-02")

    assert ledger.request_cost("KYB-01").cost_usd == pytest.approx(0.75)
