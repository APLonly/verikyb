"""When the language models do not answer: a refused key, or a provider that cannot be reached, is not
tried again for every model behind it, a slow model is not asked twice, a failure that may pass is, and
why nothing answered is said in words, to whoever asked, on the spend page and to an admin who tests
the connection."""

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import openai
import pytest
from litellm.types.llms.openai import AllMessageValues
from sqlalchemy import Engine

from verikyb.config import load_yaml
from verikyb.llm import gateway as gateway_module
from verikyb.llm import health
from verikyb.llm.gateway import LLMGateway, LLMUnavailableError, ModelsConfig, ModelTask
from verikyb.llm.health import RouteHealth, passing
from verikyb.observability.spend import SpendLedger

from ..conftest import CONFIG_DIR
from .test_gateway import CHAT_CHAIN, EXTRACTION_CHAIN

PROMPT: list[AllMessageValues] = [{"role": "user", "content": "Extract the company number."}]
REQUEST = httpx.Request("POST", "https://models.example/v1/chat/completions")
TIMED_OUT, UNREACHABLE = openai.APITimeoutError(request=REQUEST), openai.APIConnectionError(request=REQUEST)


def refused(status: int, message: str = "") -> openai.APIStatusError:
    return openai.APIStatusError(message or "refused", response=httpx.Response(status, request=REQUEST), body={"error": {"message": message}} if message else None)


def because[E: Exception](error: E, cause: Exception) -> E:
    """The error as LiteLLM raises it, with what it came from."""
    error.__cause__ = cause
    return error


SUSPENDED = refused(403, "API key is suspended.")
NOT_THERE = because(refused(500, "Connection error."), httpx.ConnectError("Cannot connect to host models.example:443"))
NO_WAY_THROUGH = because(openai.APITimeoutError(request=REQUEST), httpx.ConnectTimeout("Connection timeout to host"))
BROKE_OFF = because(openai.APIConnectionError(request=REQUEST), httpx.ReadError("Server disconnected"))


class Provider:
    """Stands where the models are called: a route fails with the error set for it, or, given a list,
    with each in turn; any other answers. Notes who was asked."""

    def __init__(self, gateway: LLMGateway, **failing: Any) -> None:
        self.failing, self.asked, self._answer = failing, list[str](), gateway._router.acompletion
        gateway._router.acompletion = self  # type: ignore[method-assign,assignment]

    async def __call__(self, model: str, **request: Any) -> Any:
        self.asked.append(model)
        failing = self.failing.get(model.replace("-", "_"))
        error = (failing.pop(0) if failing else None) if isinstance(failing, list) else failing
        if error is not None:
            raise error
        return await self._answer(model=model, **request)


def _gateway(retries: int = 0, ledger: SpendLedger | None = None) -> LLMGateway:
    config = load_yaml(CONFIG_DIR / "models.yaml", ModelsConfig)
    for route in config.model_list:
        route.litellm_params["mock_response"] = route.model_name
    return LLMGateway(config.model_copy(update={"num_retries": retries}), ledger=ledger)


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pause before a second try, which no test needs to sit out."""
    real = asyncio.sleep
    monkeypatch.setattr(gateway_module.asyncio, "sleep", lambda _: real(0))


# Whom to ask next


@pytest.mark.anyio
async def test_a_refused_key_is_tried_once_for_all_the_models_behind_it() -> None:
    gateway = _gateway(retries=2)
    provider = Provider(gateway, extraction=SUSPENDED)

    first = await gateway.complete(ModelTask.EXTRACTION, PROMPT)
    second = await gateway.complete(ModelTask.EXTRACTION, PROMPT)

    assert first.content == second.content == "extraction-local"  # not behind that key
    assert provider.asked == ["extraction", "extraction-local", "extraction-local"]


@pytest.mark.anyio
@pytest.mark.parametrize("error", [NOT_THERE, NO_WAY_THROUGH])
async def test_a_provider_that_cannot_be_reached_is_tried_once_for_all_its_models(error: Exception) -> None:
    gateway = _gateway()
    provider = Provider(gateway, extraction=error)

    answers = [await gateway.complete(task, PROMPT) for task in (ModelTask.EXTRACTION, ModelTask.REASONING)]

    assert [answer.content for answer in answers] == ["extraction-local", "reasoning-local"]
    assert provider.asked == ["extraction", "extraction-local", "reasoning-local"]


@pytest.mark.anyio
async def test_a_local_server_that_is_not_running_is_tried_once_for_all_the_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding out takes seconds on Windows, the tasks share the one server, and it does not start by itself."""
    clock = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(health, "time", SimpleNamespace(monotonic=lambda: clock.now))
    gateway = _gateway()
    provider = Provider(gateway, extraction=SUSPENDED, extraction_local=NOT_THERE)

    for task in (ModelTask.EXTRACTION, ModelTask.REASONING, ModelTask.VISION):
        with pytest.raises(LLMUnavailableError):
            await gateway.complete(task, PROMPT)
    clock.now += health.DOWN_REST  # a network may be back by now
    with pytest.raises(LLMUnavailableError):
        await anext(gateway.stream(ModelTask.CHAT, PROMPT))

    assert provider.asked == ["extraction", "extraction-local"]


@pytest.mark.anyio
async def test_an_answer_that_broke_off_says_nothing_about_the_provider_s_other_models() -> None:
    gateway = _gateway()
    provider = Provider(gateway, extraction=BROKE_OFF)

    answers = [(await gateway.complete(ModelTask.EXTRACTION, PROMPT)).content for _ in range(2)]

    assert answers == ["extraction-2"] * 2
    assert provider.asked == ["extraction", "extraction-2", "extraction-2"]


@pytest.mark.anyio
async def test_when_nothing_answers_the_next_call_fails_at_once_with_the_same_reason() -> None:
    gateway = _gateway()
    provider = Provider(gateway, extraction=SUSPENDED, extraction_local=UNREACHABLE)
    said = "no extraction model answered: the model provider refused the API key (API key is suspended)"

    with pytest.raises(LLMUnavailableError) as first:
        await gateway.complete(ModelTask.EXTRACTION, PROMPT)
    asked = list(provider.asked)
    with pytest.raises(LLMUnavailableError) as second:
        await gateway.complete(ModelTask.EXTRACTION, PROMPT)

    assert (str(first.value), str(second.value)) == (said, said)
    assert asked == ["extraction", "extraction-local"]
    assert provider.asked == asked  # nobody was asked again


@pytest.mark.anyio
async def test_a_model_the_provider_lacks_rests_alone_and_the_next_one_answers() -> None:
    gateway = _gateway()
    provider = Provider(gateway, extraction=refused(404, "model not found"))

    await gateway.complete(ModelTask.EXTRACTION, PROMPT)
    await gateway.complete(ModelTask.EXTRACTION, PROMPT)

    assert provider.asked == ["extraction", "extraction-2", "extraction-2"]  # the same key, and it works


@pytest.mark.anyio
async def test_a_slow_model_is_not_asked_a_second_time() -> None:
    gateway = _gateway(retries=2)
    provider = Provider(gateway, extraction=TIMED_OUT)

    answer = await gateway.complete(ModelTask.EXTRACTION, PROMPT)

    assert answer.content == "extraction-2"
    assert provider.asked == ["extraction", "extraction-2"]


@pytest.mark.anyio
@pytest.mark.parametrize("error", [refused(503), refused(429), UNREACHABLE])
async def test_a_failure_that_may_pass_is_tried_again_before_the_next_model(error: Exception) -> None:
    gateway = _gateway(retries=2)
    provider = Provider(gateway, extraction=[error, error])

    answer = await gateway.complete(ModelTask.EXTRACTION, PROMPT)

    assert answer.content == "extraction"  # the third try
    assert provider.asked == ["extraction"] * 3


@pytest.mark.anyio
async def test_a_local_model_that_is_not_running_is_asked_once() -> None:
    gateway = _gateway(retries=2)
    provider = Provider(gateway, extraction=SUSPENDED, extraction_local=UNREACHABLE)

    with pytest.raises(LLMUnavailableError):
        await gateway.complete(ModelTask.EXTRACTION, PROMPT)

    assert provider.asked == ["extraction", "extraction-local"]


@pytest.mark.anyio
async def test_a_chat_answer_that_streams_skips_what_rests_too() -> None:
    gateway = _gateway()
    provider = Provider(gateway, chat=SUSPENDED)

    texts = ["".join([piece async for piece in gateway.stream(ModelTask.CHAT, PROMPT)]) for _ in range(2)]

    assert texts == [CHAT_CHAIN[-1]] * 2
    assert provider.asked == ["chat", "chat-local", "chat-local"]


@pytest.mark.anyio
async def test_an_answer_that_breaks_off_is_unavailable_and_keeps_what_came() -> None:
    gateway = _gateway()

    async def breaks_off(**_: Any) -> AsyncIterator[Any]:
        async def chunks() -> AsyncIterator[Any]:
            yield SimpleNamespace(model="m", choices=[SimpleNamespace(delta=SimpleNamespace(content="Eleanor "))])
            raise UNREACHABLE

        return chunks()

    gateway._router.acompletion = breaks_off  # type: ignore[method-assign,assignment]
    pieces = gateway.stream(ModelTask.CHAT, PROMPT)

    came = await anext(pieces)
    with pytest.raises(LLMUnavailableError, match="the answer broke off"):
        await anext(pieces)

    assert came == "Eleanor "


def test_a_route_is_tried_again_once_its_rest_is_over(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(health, "time", SimpleNamespace(monotonic=lambda: clock.now))
    routes = RouteHealth({"a": "mesh key-1", "b": "mesh key-1", "c": "ollama"})

    routes.failed("a", SUSPENDED)
    routes.failed("c", UNREACHABLE)
    resting = [routes.resting(name) for name in ("a", "b", "c")]
    clock.now += health.DOWN_REST
    an_hour_down = [routes.resting(name) for name in ("a", "b", "c")]
    clock.now += health.REFUSED_REST
    over = [routes.resting(name) for name in ("a", "b", "c")]

    assert resting == ["the model provider refused the API key (API key is suspended)"] * 2 + ["the model provider cannot be reached"]
    assert an_hour_down[2] is None
    assert an_hour_down[0] is not None
    assert over == [None, None, None]


def test_a_local_server_that_is_not_running_is_left_alone_for_longer_than_a_network(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(health, "time", SimpleNamespace(monotonic=lambda: clock.now))
    routes = RouteHealth({"cloud": "mesh key-1", "off": "ollama", "slow": "another"}, frozenset({"off", "slow"}))

    for route, error in (("cloud", NOT_THERE), ("off", NOT_THERE), ("slow", TIMED_OUT)):
        routes.failed(route, error)
    at_first = [routes.resting(route) is not None for route in ("cloud", "off", "slow")]
    clock.now += health.DOWN_REST
    a_minute_later = [routes.resting(route) is not None for route in ("cloud", "off", "slow")]
    clock.now += health.REFUSED_REST

    assert at_first == [True, True, True]
    assert a_minute_later == [False, True, False]  # a local model that was only slow is running
    assert routes.resting("off") is None


def test_someone_who_has_fixed_it_need_not_wait() -> None:
    routes = RouteHealth({"a": "mesh key-1"})
    routes.failed("a", SUSPENDED)

    routes.forget()

    assert routes.resting("a") is None


# Why, in words

FAKE_KEY = "sk-" + "abcDEF123456"  # made up, and in two parts so that the secret scan does not take it for a real one


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (SUSPENDED, "the model provider refused the API key (API key is suspended)"),
        (refused(401), "the model provider refused the API key"),
        (refused(401, f"Incorrect API key provided: {FAKE_KEY}. You can find yours at example.com."), "the model provider refused the API key (Incorrect API key provided: the key. You can find yours at example.com)"),
        (refused(402, "Insufficient credits"), "the model provider account is out of credit (Insufficient credits)"),
        (refused(404, "The model m does not exist"), "the model provider does not have this model (The model m does not exist)"),
        (refused(429, "Rate limit reached"), "the model provider is limiting how often it is called"),
        (refused(500), "the model provider had an error of its own"),
        (TIMED_OUT, "the model did not answer in time"),
        (UNREACHABLE, "the model provider cannot be reached"),
        (NOT_THERE, "the model provider cannot be reached"),  # not "an error of its own", which its 500 would mean
        (NO_WAY_THROUGH, "the model provider cannot be reached"),
        (refused(400, "messages must alternate"), "the call failed (messages must alternate)"),
        (openai.OpenAIError("unexpected"), "the call failed (OpenAIError)"),
    ],
)
def test_why_a_call_failed_is_said_in_words_and_never_shows_the_key(error: Exception, said: str) -> None:
    assert RouteHealth({"a": "x"}).failed("a", error) == said


@pytest.mark.parametrize(("error", "may_pass"), [(refused(503), True), (refused(429), True), (UNREACHABLE, True), (TIMED_OUT, False), (SUSPENDED, False), (refused(400), False), (openai.OpenAIError("x"), False)])
def test_only_what_may_pass_is_worth_a_second_try(error: Exception, may_pass: bool) -> None:
    assert passing(error) is may_pass


# What an admin sees


@pytest.mark.anyio
async def test_the_status_is_how_the_last_call_ended() -> None:
    gateway = _gateway()
    provider = Provider(gateway, extraction=SUSPENDED, extraction_local=UNREACHABLE)
    unused = gateway.health.status

    with pytest.raises(LLMUnavailableError):
        await gateway.complete(ModelTask.EXTRACTION, PROMPT)
    failing = gateway.health.status
    provider.failing.clear()
    gateway.health.forget()
    await gateway.complete(ModelTask.EXTRACTION, PROMPT)

    assert (unused.working, unused.at) == (None, None)
    assert (failing.working, failing.problem) == (False, "the model provider refused the API key (API key is suspended)")
    assert (gateway.health.status.working, gateway.health.status.problem) == (True, None)
    assert gateway.health.status.at is not None


@pytest.mark.anyio
async def test_a_check_asks_every_task_now_whatever_was_resting() -> None:
    gateway = _gateway()
    provider = Provider(gateway, extraction=SUSPENDED, extraction_local=UNREACHABLE)
    with pytest.raises(LLMUnavailableError):
        await gateway.complete(ModelTask.EXTRACTION, PROMPT)
    provider.failing.clear()  # the key is fixed
    provider.asked.clear()

    checks = await gateway.check()

    assert sorted(provider.asked) == sorted(ModelTask)  # each task's main model, one call each
    assert [check.task for check in checks] == list(ModelTask)
    assert all(check.model and check.problem is None for check in checks)


@pytest.mark.anyio
async def test_a_check_says_what_is_wrong_with_each_task(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = _gateway()
    Provider(gateway, **{name.replace("-", "_"): refused(404, "gone") for name in EXTRACTION_CHAIN})

    checks = {check.task: check for check in await gateway.check()}

    assert checks["extraction"].problem == "the model provider does not have this model (gone)"
    assert checks["extraction"].model is None
    assert checks["chat"].problem is None


@pytest.mark.anyio
async def test_a_check_does_not_wait_for_ever_for_a_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway_module, "CHECK_SECONDS", 0.05)
    gateway = _gateway()

    async def silent(**_: Any) -> None:
        await asyncio.Event().wait()

    gateway._router.acompletion = silent  # type: ignore[method-assign,assignment]

    checks = await gateway.check()

    assert {check.problem for check in checks} == {"no answer within 0.05 seconds"}


@pytest.mark.anyio
async def test_a_call_nobody_answers_is_in_the_ledger_once_and_spends_nothing(db_engine: Engine) -> None:
    ledger = SpendLedger(db_engine)
    gateway = _gateway(ledger=ledger)
    provider = Provider(gateway, extraction=SUSPENDED, extraction_local=UNREACHABLE)

    for _ in range(3):  # the last two fail at once: nobody was asked, so there is nothing to record
        with pytest.raises(LLMUnavailableError):
            await gateway.complete(ModelTask.EXTRACTION, PROMPT)
    down = ledger.report(7)
    provider.failing.clear()
    gateway.health.forget()
    await gateway.complete(ModelTask.EXTRACTION, PROMPT)
    up = ledger.report(7)

    assert (down.failed_calls, down.period.calls, down.period.unpriced_calls, down.unpriced_models, down.by_model) == (1, 0, 0, [], [])
    assert down.last_failure is not None
    assert (down.last_failure.task, down.last_failure.error, down.last_failure.answered_since) == ("extraction", "the model provider refused the API key (API key is suspended)", False)
    assert (up.failed_calls, up.period.calls) == (1, 1)
    assert up.last_failure is not None
    assert up.last_failure.answered_since  # it is over


# How full a model is


def test_the_context_shown_is_that_of_the_model_the_next_call_goes_to() -> None:
    gateway = _gateway()
    sizes = {route.model_name: route.context_tokens for route in load_yaml(CONFIG_DIR / "models.yaml", ModelsConfig).model_list}

    main = gateway.context_tokens(ModelTask.EXTRACTION)
    gateway.health.failed("extraction", SUSPENDED)

    assert main == sizes["extraction"]
    assert gateway.context_tokens(ModelTask.EXTRACTION) == sizes["extraction-local"]


@pytest.mark.parametrize("task", [ModelTask.CHAT, ModelTask.EXTRACTION, ModelTask.REASONING])
def test_the_models_people_watch_say_how_much_they_can_take_in(task: ModelTask) -> None:
    """Without it, the chat and the progress panel can only show tokens, not how full the context is."""
    assert _gateway().context_tokens(task)
