"""The chat panel, through the UI on the real API: it says what it is doing, the answer streams in
escaped, then the stored answer, with its citations, replaces it; a refusal replaces it too; whoever
signs in sees their own conversation, on every tab; a question left unanswered gets its stream back;
the panel never takes the tab down with it."""

import html
import re
from collections.abc import Callable, Iterator

import httpx
import pytest
from fastapi.testclient import TestClient
from flask.testing import FlaskClient
from markupsafe import escape
from werkzeug.test import TestResponse

from verikyb.api.app import create_app as create_api
from verikyb.chat.assistant import REFUSAL
from verikyb.guardrails.injection import PatternDetector
from verikyb.models import WORKSPACE_TABS, Persona
from verikyb.services import Services
from verikyb.settings import Settings
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app

from ..integration.conftest import TODAY, InScope, NoGuidance
from ..integration.test_chat_api import Streaming
from .conftest import WEB_SETTINGS, cited, csrf_token, finished, sign_in, with_accounts
from .test_customers import _case

CALDER = ("Calder & Finch Payments Ltd", "GB", "99000105")
PROFILE = "companies_house:99000105:profile"
ASK = "/chat/customer/KYB-01/profile"


@pytest.fixture
def chat(api_settings: Settings) -> Iterator[Callable[..., FlaskClient]]:
    """`chat(*pieces, error=...)`: the UI, signed in as analyst-1, on the real API whose chat model
    streams the given pieces, with KYB-01 (Calder & Finch) run to the reviewer's step."""
    opened: list[TestClient] = []

    def build(*pieces: str, error: Exception | None = None) -> FlaskClient:
        services = Services.from_settings(api_settings)
        services.policy_search, services.evidence_search, services.injection_detector = NoGuidance(), InScope(), PatternDetector()
        http = TestClient(create_api(api_settings, llm=Streaming(*pieces, error=error), services=services, today=TODAY))
        http.__enter__()
        opened.append(http)
        api = ApiClient(http)
        analyst = api.acting_as("analyst-1", Persona.ANALYST)
        analyst.create_request(*CALDER)
        finished(analyst, "KYB-01")
        return sign_in(create_app(WEB_SETTINGS, api_client=api).test_client(), "analyst-1")

    yield build
    for http in opened:
        http.__exit__(None, None, None)


def _ask(web: FlaskClient, question: str, url: str = ASK) -> TestResponse:
    """As HTMX posts it: the CSRF token in the header."""
    return web.post(url, data={"question": question}, headers={"HX-Request": "true", "X-CSRFToken": csrf_token(web)})


def _stream_url(fragment: str) -> str:
    found = re.search(r'sse-connect="([^"]+)"', fragment)
    assert found, fragment
    return html.unescape(found.group(1))


def _reply(body: str) -> list[tuple[str, str]]:
    """The events once the assistant has begun to answer: without what it said it was doing first."""
    events = _events(body)
    begun = next(n for n, (name, _) in enumerate(events) if name != "thinking")
    assert all(name != "thinking" for name, _ in events[begun:])
    return events[begun:]


def _events(body: str) -> list[tuple[str, str]]:
    events = []
    for block in body.strip().split("\n\n"):
        lines = block.split("\n")
        events.append((lines[0].removeprefix("event: "), "\n".join(line.removeprefix("data: ") for line in lines[1:])))
    return events


# Asking, and the answer streaming in


def test_the_answer_streams_in_escaped_then_the_stored_answer_with_its_citations_replaces_it(chat: Callable[..., FlaskClient]) -> None:
    web = chat("<script>alert(1)</script> ", "Calder & Finch ", f"is the customer [{PROFILE}].")

    asked = _ask(web, "Who is the customer?")
    events = _reply(web.get(_stream_url(asked.text)).text)

    assert asked.status_code == 200
    assert asked.headers["X-Asked"] == "yes"  # the box may clear
    assert 'class="chat-message chat-user"' in asked.text
    # The contract with HTMX: tokens append inside; the stored answer replaces the whole bubble, then the stream closes.
    bubble = re.search(r'<div class="chat-message chat-assistant"[^>]*>.*?<p class="chat-text mb-0" ([^>]*)>', asked.text, re.DOTALL)
    assert bubble
    assert 'sse-close="answer" sse-swap="answer" hx-swap="outerHTML"' in bubble.group(0)
    assert '<div class="chat-thinking" role="status" sse-swap="thinking" hx-swap="innerHTML">' in bubble.group(0)
    assert bubble.group(1) == 'sse-swap="token" hx-swap="beforeend"'
    assert [name for name, _ in events] == ["token", "token", "token", "answer"]
    tokens = "".join(data for name, data in events if name == "token")
    assert "<script>" not in tokens
    assert tokens == "&lt;script&gt;alert(1)&lt;/script&gt; Calder &amp; Finch is the customer [companies_house:99000105:profile]."
    final = events[-1][1]
    assert final.startswith('<div class="chat-message chat-assistant" id="message-')  # replaces the whole streaming bubble
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in final  # the stored text, escaped by the template
    assert f'<sup class="chat-ref" title="{PROFILE}">1</sup>.' in final  # in the text, a number; below it, what the number stands for
    assert cited(final) == {PROFILE}
    assert "Not answered" not in final


def test_until_it_answers_it_says_what_it_is_doing_and_how_full_its_context_is(chat: Callable[..., FlaskClient]) -> None:
    web = chat(f"The customer [{PROFILE}].")

    asked = _ask(web, "Who is the customer?")
    events = _events(web.get(_stream_url(asked.text)).text)

    assert "<span>Reading your question</span>" in asked.text  # at once, before anything streams
    said = [re.sub(r"<[^>]+>", " ", data).split() for name, data in events if name == "thinking"]
    assert [words[0] for words in said] == ["Reading", "Searching", "Thinking"]
    assert re.fullmatch(r"Thinking \([\d,]+ tokens\)", " ".join(said[-1]))  # this test's model has no known limit
    assert re.search(r"Read [\d,]+ tokens: \d+ evidence records?\.", events[-1][1])  # and the answer keeps it


def test_a_refusal_replaces_what_streamed(chat: Callable[..., FlaskClient]) -> None:
    web = chat("The company ", "is doing well.")  # cites nothing

    events = _reply(web.get(_stream_url(_ask(web, "How is business going?").text)).text)

    assert [name for name, _ in events] == ["token", "token", "answer"]
    final = events[-1]
    assert final[0] == "answer"
    assert str(escape(REFUSAL)) in final[1]  # as the template escapes it
    assert final[1].startswith('<div class="chat-message chat-assistant chat-declined" id="message-')
    assert '<p class="small fw-semibold mb-1">Not answered</p>' in final[1]  # said in words, not only by the edge colour
    assert "doing well" not in final[1]
    assert "evidence-id" not in final[1]


def test_a_refused_question_shows_why_and_keeps_the_box(chat: Callable[..., FlaskClient]) -> None:
    web = chat()

    refused = _ask(web, "   ")

    assert refused.status_code == 200  # HTMX swaps it into the log
    assert "X-Asked" not in refused.headers  # the box keeps what was typed
    assert re.search(r'<div class="chat-message chat-assistant text-danger" role="alert">Not asked: question: ', refused.text)


def test_an_answer_that_breaks_off_offers_to_try_again(chat: Callable[..., FlaskClient]) -> None:
    web = chat("Calder ", error=RuntimeError("the provider broke the connection"))
    stream = _stream_url(_ask(web, "Who is the customer?").text)

    events = _events(web.get(stream).text)
    retry = re.search(r'hx-get="([^"]+)"', events[-1][1])

    assert events[-1][0] == "answer"
    assert "No answer: it could not be finished. Try again." in events[-1][1]
    assert retry
    again = web.get(html.unescape(retry.group(1)))
    assert again.status_code == 200
    assert _stream_url(again.text) == stream  # the same question's stream, opened again


# The panel


def test_every_tab_of_both_workspaces_has_its_chat(chat: Callable[..., FlaskClient]) -> None:
    web = chat()
    pages = {"due-diligence": "/due-diligence/KYB-01/{tab}", "customer": "/customers/KYB-01/{tab}"}

    for workspace, tabs in WORKSPACE_TABS.items():
        for tab in tabs:
            page = web.get(pages[workspace].format(tab=tab)).text
            assert f'hx-post="/chat/{workspace}/KYB-01/{tab}"' in page, (workspace, tab)
            assert page.count('hx-vals=\'{"question": ') == 3  # the suggested questions


PAGES = ("/customers/KYB-01/profile", "/customers/KYB-01/finances", "/due-diligence/KYB-01/summary")


def test_a_question_left_unanswered_gets_its_stream_back_on_whichever_tab_is_opened(chat: Callable[..., FlaskClient]) -> None:
    web = chat(f"The customer [{PROFILE}].")
    stream = _stream_url(_ask(web, "Who is the customer?").text)  # asked, then the page moved on

    before = [web.get(page).text for page in PAGES]
    assert "event: answer" in web.get(stream).text
    after = [web.get(page).text for page in PAGES]

    assert all(f'sse-connect="{stream}"' in page for page in before)  # from the tab it was asked on
    assert not any('sse-connect="/chat/' in page for page in after)  # answered now: shown, not streamed
    assert all("Who is the customer?" in page for page in after)


def test_whoever_signs_in_sees_their_own_conversation_and_nobody_elses(chat: Callable[..., FlaskClient]) -> None:
    web = chat(f"The customer [{PROFILE}].")
    web.get(_stream_url(_ask(web, "Who is the customer?").text))
    asked_by_the_analyst = [web.get(page).text for page in PAGES]

    for user in ("reviewer-1", "admin-1"):
        for page in PAGES:
            assert "Who is the customer?" not in sign_in(web, user).get(page).text, (user, page)
    back = sign_in(web, "analyst-1").get(PAGES[0]).text

    assert all("Who is the customer?" in page for page in asked_by_the_analyst)
    assert "Who is the customer?" in back  # kept, for them
    assert re.search(r'<p class="chat-meta mb-0">You, ', back)
    assert "Your own conversation about this customer, the same on every tab." in back


@pytest.mark.parametrize("path", ["/chat/due-diligence/KYB-01/profile", "/chat/customer/KYB-01/questionnaire", "/chat/elsewhere/KYB-01/profile", "/chat/customer/kyb-01/profile"])
def test_a_tab_the_workspace_does_not_have_is_a_404_before_the_api(chat: Callable[..., FlaskClient], path: str) -> None:
    assert _ask(chat(), "Who?", url=path).status_code == 404


def test_without_the_chat_the_tab_still_shows() -> None:
    detail = _case("calder_finch_submitted").detail

    def serve(request: httpx.Request) -> httpx.Response:
        """The request from a case file; the chat cannot be reached."""
        if request.url.path == "/requests/KYB-01":
            return httpx.Response(200, content=detail.model_dump_json(), headers={"content-type": "application/json"})
        raise httpx.ConnectError("refused", request=request)

    stubbed = create_app(WEB_SETTINGS, api_client=ApiClient(httpx.Client(base_url="http://api.test", transport=httpx.MockTransport(with_accounts(serve))))).test_client()
    page = sign_in(stubbed, "reviewer-1").get("/customers/KYB-01/risks")

    assert page.status_code == 200
    assert "The chat is unavailable right now." in page.text
