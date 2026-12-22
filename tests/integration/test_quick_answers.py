"""A person waits for what they asked for and no more: an edit answers once it is saved, and the graph
goes back to the review step behind it; a request just read is not read again; a list is one query.
None of that may ever show anything but the case as it is, or lose what someone saved."""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, text

from verikyb.agents import runner
from verikyb.agents.runner import Pipeline
from verikyb.audit.log import AuditLog
from verikyb.finance.concentration import portfolio_entry
from verikyb.llm.gateway import LLMUnavailableError

from .test_api_actions import ANALYST, CALDER, REVIEWER, BrokenNews, _detail, _finished

NATURE = {"value": "Payment services for small firms", "reason": "Per the FCA register"}
ADDRESS = {"value": "1 High Street, Leeds", "reason": "From the customer's letterhead"}


class Counted:
    """Counts the calls of an async method, which still do their work."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> None:
        self.calls, real = 0, getattr(owner, name)

        async def counted(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            return await real(*args, **kwargs)

        monkeypatch.setattr(owner, name, counted)


@contextmanager
def _held(monkeypatch: pytest.MonkeyPatch, graph: Any) -> Iterator[asyncio.Event]:
    """The graph runs on only once the event is set, as when the database is far away; at the latest
    at the end, since the app waits for it when it closes."""
    gate, real = asyncio.Event(), graph.astream

    async def held(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        await gate.wait()
        async for update in real(*args, **kwargs):
            yield update

    monkeypatch.setattr(graph, "astream", held)
    try:
        yield gate
    finally:
        gate.set()


def _values(detail: dict[str, Any]) -> dict[str, str]:
    return {answer["question_id"]: answer["value"] for answer in detail["case"]["answers"]}


async def _save(http: httpx.AsyncClient, question: str, form: dict[str, str]) -> httpx.Response:
    return await http.put(f"/requests/KYB-01/answers/{question}", json=form, headers=ANALYST)


# Edits


@pytest.mark.anyio
async def test_an_edit_answers_once_it_is_saved_and_the_next_one_waits_its_turn(open_api: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        with _held(monkeypatch, client.app.state.pipeline.graph) as gate:
            saved = await asyncio.wait_for(_save(http, "nature_of_business", NATURE), 10)  # the graph has not moved
            page = await asyncio.wait_for(http.get("/requests/KYB-01", headers=ANALYST), 10)  # what the browser asks for next
            second = asyncio.create_task(_save(http, "registered_address", ADDRESS))
            await asyncio.sleep(0.2)
            waited = not second.done()
            gate.set()
            both = await second

    assert saved.status_code == page.status_code == both.status_code == 200
    assert saved.json()["waiting_for"] == page.json()["waiting_for"]
    assert page.json()["waiting_for"]["kind"] == "human_review"
    assert _values(page.json())["nature_of_business"] == NATURE["value"]
    assert waited
    assert (_values(both.json())["nature_of_business"], _values(both.json())["registered_address"]) == (NATURE["value"], ADDRESS["value"])


@pytest.mark.anyio
async def test_what_an_edit_answers_is_what_is_saved(open_api: Callable[..., Any]) -> None:
    """The answer is worked out before the graph is back at the review step: it must be the same."""
    client = open_api()
    async with client:
        pipeline: Pipeline = client.app.state.pipeline
        await pipeline.start(*CALDER)

        edited = await pipeline.edit_answer("KYB-01", "nature_of_business", NATURE["value"], NATURE["reason"], "analyst-1")
        await pipeline.settled()
        after_edit = await pipeline.load("KYB-01", fresh=True)
        cleared = await pipeline.clear_flag("KYB-01", edited.case.flags[0].flag_id, "Explained by the customer", "reviewer-1")
        await pipeline.settled()
        after_clearing = await pipeline.load("KYB-01", fresh=True)

    assert after_edit == edited
    assert after_clearing == cleared


@pytest.mark.anyio
async def test_two_answers_saved_at_the_same_moment_are_both_kept(open_api: Callable[..., Any], db_engine: Engine) -> None:
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)

        saves = await asyncio.gather(_save(http, "nature_of_business", NATURE), _save(http, "registered_address", ADDRESS))
        after = await _detail(http)

    assert [saved.status_code for saved in saves] == [200, 200]
    assert (_values(after)["nature_of_business"], _values(after)["registered_address"]) == (NATURE["value"], ADDRESS["value"])
    assert after["waiting_for"]["kind"] == "human_review"
    log = AuditLog(db_engine)
    assert {event.target for event in log.events("KYB-01") if event.action == "answer_edited"} == {"nature_of_business", "registered_address"}
    assert log.verify() is None


@pytest.mark.anyio
async def test_someone_who_stops_waiting_for_an_edit_does_not_stop_it(open_api: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """A decision waits for the edit before it. Were the edit stopped along with someone who gave up
    waiting (a page closed), the request would wait for nobody: nothing could be done to it."""
    client = open_api()
    async with client:
        pipeline: Pipeline = client.app.state.pipeline
        await pipeline.start(*CALDER)
        with _held(monkeypatch, pipeline.graph) as gate:
            await pipeline.edit_answer("KYB-01", "nature_of_business", NATURE["value"], NATURE["reason"], "analyst-1")
            waiting = asyncio.create_task(pipeline.load("KYB-01", fresh=True))
            await asyncio.sleep(0)
            waiting.cancel()
            await asyncio.sleep(0)
            gate.set()
            after = await pipeline.load("KYB-01", fresh=True)

    assert waiting.cancelled()
    assert after.waiting_for is not None
    assert after.waiting_for.kind == "human_review"
    assert after.failed is None


# Reads


@pytest.mark.anyio
async def test_a_request_just_read_is_not_read_again_until_it_changes(open_api: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client = open_api()
    async with client as http:
        pipeline: Pipeline = client.app.state.pipeline
        await pipeline.start(*CALDER)
        await pipeline.settled()
        reads = Counted(monkeypatch, pipeline.graph, "aget_state")

        for _ in range(3):
            await _detail(http)
        await http.get("/requests/KYB-01/report", headers=ANALYST)
        reading_only = reads.calls
        await _save(http, "nature_of_business", NATURE)
        await pipeline.settled()
        changed = await _detail(http)

    assert reading_only == 0  # the run read it when it ended
    assert _values(changed)["nature_of_business"] == NATURE["value"]


@pytest.mark.anyio
async def test_pages_that_ask_at_the_same_time_share_one_read(open_api: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client = open_api()
    async with client as http:
        pipeline: Pipeline = client.app.state.pipeline
        await pipeline.start(*CALDER)
        await pipeline.settled()
        pipeline._views.clear()  # as after VIEW_SECONDS
        reads = Counted(monkeypatch, pipeline.graph, "aget_state")

        answers = await asyncio.gather(*(http.get("/requests/KYB-01", headers=ANALYST) for _ in range(5)))

    assert [answer.status_code for answer in answers] == [200] * 5
    assert reads.calls == 1


@pytest.mark.anyio
async def test_a_change_made_by_another_process_is_seen_once_the_read_is_old(open_api: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client = open_api()
    other = open_api()
    async with client as http, other:
        mine: Pipeline = client.app.state.pipeline
        theirs: Pipeline = other.app.state.pipeline
        await mine.start(*CALDER)
        await _detail(http)
        await theirs.edit_answer("KYB-01", "nature_of_business", NATURE["value"], NATURE["reason"], "analyst-2")
        await theirs.settled()

        kept = _values(await _detail(http))
        with monkeypatch.context() as later:
            later.setattr(runner, "VIEW_SECONDS", 0.0)  # time passes
            seen = _values(await _detail(http))
        await theirs.edit_answer("KYB-01", "registered_address", ADDRESS["value"], ADDRESS["reason"], "analyst-2")
        await theirs.settled()
        acting = await mine.expect("KYB-01", "human_review")  # whoever acts on it reads it again, however recent

    assert kept["nature_of_business"] != NATURE["value"]
    assert seen["nature_of_business"] == NATURE["value"]
    assert next(a.value for a in acting.case.answers if a.question_id == "registered_address") == ADDRESS["value"]


@pytest.mark.anyio
async def test_a_read_overtaken_by_a_change_is_not_what_the_next_page_shows(open_api: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client = open_api()
    async with client as http:
        pipeline: Pipeline = client.app.state.pipeline
        await pipeline.start(*CALDER)
        await pipeline.settled()
        pipeline._views.clear()
        has_read, answer_now, real = asyncio.Event(), asyncio.Event(), pipeline.graph.aget_state

        async def slow_once(*args: Any, **kwargs: Any) -> Any:
            snapshot = await real(*args, **kwargs)
            if not has_read.is_set():
                has_read.set()
                await answer_now.wait()
            return snapshot

        monkeypatch.setattr(pipeline.graph, "aget_state", slow_once)
        overtaken = asyncio.create_task(_detail(http))
        await has_read.wait()  # the case as it was, on its way to a page
        saved = await _save(http, "nature_of_business", NATURE)
        await pipeline.settled()
        answer_now.set()
        before, after = _values(await overtaken), _values(await _detail(http))

    assert saved.status_code == 200
    assert before["nature_of_business"] != NATURE["value"]
    assert after["nature_of_business"] == NATURE["value"]


# Lists


@pytest.mark.anyio
async def test_lists_and_the_portfolio_read_no_case_and_say_what_the_cases_say(open_api: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
    client = open_api()
    async with client as http:
        pipeline: Pipeline = client.app.state.pipeline
        await pipeline.start(*CALDER)
        await pipeline.start("Ardent Freight Services Ltd", "GB", "99000103", [], "analyst-2")
        await pipeline.start("Unknown Holdings Ltd", "GB", None, [], "analyst-1")  # not in the registry
        await pipeline.settled()
        cases = await pipeline.cases()
        reads = Counted(monkeypatch, pipeline.graph, "aget_state")
        pipeline._views.clear()

        listed = await pipeline.requests()
        portfolio = await pipeline.portfolio()
        page = (await http.get("/requests", headers=ANALYST)).json()["requests"]

    assert reads.calls == 0
    assert [request.request_id for request in listed] == ["KYB-03", "KYB-02", "KYB-01"]  # newest first
    assert listed == [case.request for case in cases]
    assert sorted(portfolio, key=lambda entry: entry.request_id) == sorted(map(portfolio_entry, cases), key=lambda entry: entry.request_id)
    assert [request["risk_tier"] for request in page] == [case.request.risk_tier for case in cases]


@pytest.mark.anyio
async def test_a_request_summarised_before_the_lists_used_it_is_read_from_its_case_once(open_api: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, db_engine: Engine) -> None:
    client = open_api()
    async with client:
        pipeline: Pipeline = client.app.state.pipeline
        await pipeline.start(*CALDER)
        await pipeline.settled()
        with db_engine.begin() as connection:
            connection.execute(text("UPDATE request_summaries SET request = NULL, portfolio = NULL"))  # as migration 0008 leaves the rows before it
        pipeline._views.clear()
        reads = Counted(monkeypatch, pipeline.graph, "aget_state")

        first = await pipeline.requests()
        await pipeline.settled()
        read_once = reads.calls
        pipeline._views.clear()
        second = await pipeline.requests()

    assert first == second
    assert first[0].risk_tier is not None  # from the case, not from how the request was created
    assert (read_once, reads.calls) == (1, 1)


@pytest.mark.anyio
async def test_a_list_during_a_run_says_how_the_request_stands_now(open_api: Callable[..., Any]) -> None:
    class Held:
        """A model that answers once released, as one that takes its time."""

        def __init__(self) -> None:
            self.release = asyncio.Event()

        async def complete(self, *args: Any, **kwargs: Any) -> Any:
            await self.release.wait()
            raise LLMUnavailableError("no model answered")

    news, model = BrokenNews(), Held()
    model.release.set()
    client = open_api(llm=model, news=news)
    async with client as http:
        pipeline: Pipeline = client.app.state.pipeline
        await pipeline.start(*CALDER)  # stops at the news
        await pipeline.settled()
        news.broken = False
        model.release.clear()
        await http.post("/requests/KYB-01/retry", headers=ANALYST)
        for _ in range(100):  # until the run has said that it began
            _, behind = await asyncio.to_thread(pipeline.summaries.requests)  # type: ignore[union-attr]
            if behind:
                break
            await asyncio.sleep(0.05)
        during = (await http.get("/requests", headers=REVIEWER)).json()["requests"][0]["status"]
        model.release.set()
        await _finished(client.app)
        await pipeline.settled()
        after = (await http.get("/requests", headers=REVIEWER)).json()["requests"][0]["status"]

    assert behind == ["KYB-01"]
    assert (during, after) == ("agents_running", "ready_for_review")


@pytest.mark.anyio
async def test_the_audit_trail_of_a_quick_save_is_there_before_the_answer(open_api: Callable[..., Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """An edit without its audit event is what the whole log exists to prevent."""
    client = open_api()
    async with client as http:
        await client.app.state.pipeline.start(*CALDER)
        with _held(monkeypatch, client.app.state.pipeline.graph):
            await asyncio.wait_for(_save(http, "nature_of_business", NATURE), 10)
            trail = (await http.get("/requests/KYB-01/audit", headers=REVIEWER)).json()

    assert [(event["action"], event["target"], event["reason"]) for event in trail][-1] == ("answer_edited", "nature_of_business", NATURE["reason"])
