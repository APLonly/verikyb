"""Every page of the UI, and what HTMX swaps into one, checked for keyboard and screen-reader use
(tests/web/accessibility.py): landmarks, a skip link, labels, names, live regions for streamed
content, and nothing that only a mouse can use. Through Flask on the real API for every page a
person can open, and on every exported case file, as each persona, for every state a request
can be in."""

import re
from datetime import UTC, datetime
from typing import Any

import pytest
from flask import Flask, render_template
from flask.testing import FlaskClient
from flask_login import login_user

from verikyb.api.schemas import ProgressEvent, QuestionView
from verikyb.models import WORKSPACE_TABS, ChatMessage, ChatRole, ContextUse, Persona, Tab, Workspace
from verikyb.observability.activity import ModelUse
from verikyb.reports.render import report_view
from verikyb.web.api_client import ApiClient
from verikyb.web.app import create_app
from verikyb.web.blueprints.chat import ChatPanel
from verikyb.web.blueprints.due_diligence import TABS, last_run
from verikyb.web.progress import RunView

from .accessibility import fragment_problems, page_problems, parse
from .conftest import DEMO_USERS, TOKEN, WEB_SETTINGS, csrf_token, finished, sign_in
from .export_cases import SCENARIOS
from .test_customers import _case, ask_through_ui
from .test_customers import _render as customer_page
from .test_templates import QUESTIONNAIRE

CALDER = ("Calder & Finch Payments Ltd", "GB", "99000105")  # runs to the reviewer's decision
ARDENT = ("Ardent Freight Services Ltd", "GB", "99000101")  # pauses for the analyst to pick the company
CUSTOMER_TABS = WORKSPACE_TABS[Workspace.CUSTOMER]


@pytest.fixture
def two_requests(api: ApiClient) -> ApiClient:
    for case in (CALDER, ARDENT):
        analyst = api.acting_as("analyst-1", Persona.ANALYST)
        finished(analyst, analyst.create_request(*case).case.request.request_id)
    return api


def _pages(request_ids: list[str]) -> list[str]:
    pages = ["/", "/due-diligence/", "/due-diligence/new", "/customers/", "/due-diligence/KYB-404/summary", "/nowhere"]
    for request_id in request_ids:
        pages += [f"/due-diligence/{request_id}/{tab}" for tab in TABS]
        pages += [f"/customers/{request_id}/{tab}" for tab in CUSTOMER_TABS]
    return pages


def test_signed_out_the_pages_a_person_can_open_are_usable(web: FlaskClient) -> None:
    for path in ("/", "/login", "/nowhere"):
        assert page_problems(web.get(path).text) == [], path


@pytest.mark.parametrize("user_id", ["analyst-1", "reviewer-1", "admin-1"])
def test_every_page_a_person_can_open_is_usable_by_keyboard_and_screen_reader(web: FlaskClient, two_requests: ApiClient, user_id: str) -> None:
    sign_in(web, user_id)
    ask_through_ui(web, "customer", "KYB-01", "summary", "Who are the directors?")  # a thread to show
    ask_through_ui(web, "due-diligence", "KYB-01", "summary", "Should we approve this customer?")  # and a refusal

    problems = {path: page_problems(web.get(path).text) for path in _pages(["KYB-01", "KYB-02"])}

    assert {path: found for path, found in problems.items() if found} == {}


def test_the_admin_console_and_the_password_page_are_usable(web: FlaskClient) -> None:
    sign_in(web, "admin-1")
    form = {"full_name": "Asha Rao", "email": "asha@example.com", "username": "asha", "role": "analyst"}
    issued = web.post("/admin/users", data=form | {"csrf_token": csrf_token(web)}).text  # the temporary password, shown once
    refused = web.post("/admin/users", data=form | {"csrf_token": csrf_token(web)}).text  # the form again, with the reason

    pages = {path: web.get(path).text for path in ("/admin/users", "/admin/users?role=reviewer&q=nobody", "/admin/users/new", "/admin/users/asha", "/admin/spend", "/admin/reports", "/admin/settings", "/library/", "/account/password")}
    problems = {path: page_problems(html) for path, html in pages.items() | {"issued": issued, "refused": refused}.items()}

    assert {path: found for path, found in problems.items() if found} == {}


def _due_diligence(app: Flask, name: str, user_id: str, tab: str, chat: ChatPanel | None = None) -> str:
    exported = _case(name)
    detail = exported.detail
    with app.test_request_context(f"/due-diligence/{detail.case.request.request_id}/{tab}"):
        login_user(DEMO_USERS[user_id])
        context = {"audit": exported.audit, "run": last_run(exported.audit), "questions": [QuestionView.of(q) for q in QUESTIONNAIRE.questions], "answers": {a.question_id: a for a in detail.case.answers}, "report": report_view(detail, QUESTIONNAIRE)}
        return render_template("due_diligence/workspace.html", detail=detail, tab=tab, tabs=TABS, chat=chat, **context)


@pytest.fixture(scope="module")
def app() -> Flask:
    return create_app(WEB_SETTINGS)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
@pytest.mark.parametrize("user_id", ["analyst-1", "reviewer-1", "reviewer-2", "admin-1"])
def test_every_state_of_a_request_is_usable_on_every_tab_as_each_persona(app: Flask, name: str, user_id: str) -> None:
    problems = {tab: page_problems(_due_diligence(app, name, user_id, tab)) for tab in TABS}

    assert {tab: found for tab, found in problems.items() if found} == {}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_state_of_a_customer_is_usable_on_every_tab(app: Flask, name: str) -> None:
    problems = {tab: page_problems(customer_page(app, _case(name), tab)) for tab in CUSTOMER_TABS}

    assert {tab: found for tab, found in problems.items() if found} == {}


def _message(role: ChatRole, n: int, content: str, evidence: list[str] | None = None, reply_to: str | None = None, **more: Any) -> ChatMessage:
    return ChatMessage(message_id=f"M{n}", request_id="KYB-01", workspace=Workspace.DUE_DILIGENCE, tab=Tab.SUMMARY, role=role, user_id="analyst-1", content=content, evidence_ids=evidence or [], reply_to=reply_to, created_at=datetime(2026, 1, 1, tzinfo=UTC), **more)


def test_a_thread_with_every_kind_of_answer_and_one_still_streaming_is_usable(app: Flask) -> None:
    messages = [
        _message(ChatRole.USER, 1, "Who are the directors?"),
        _message(ChatRole.ASSISTANT, 2, "Jane Doe is a director [companies_house:99000101:officers].", ["companies_house:99000101:officers"], "M1", context=ContextUse(tokens=1_200, limit=128_000, evidence=3, earlier=2)),
        _message(ChatRole.USER, 3, "Should we approve?"),
        _message(ChatRole.ASSISTANT, 4, "The assistant does not recommend decisions.", reply_to="M3"),
        _message(ChatRole.USER, 5, "Which policy applies?"),
        _message(ChatRole.ASSISTANT, 6, "No flag was raised, so no policy applies.", reply_to="M5", computed=True),  # worked out in code
        _message(ChatRole.USER, 7, "What is the registered address?"),  # its answer is still streaming
    ]
    chat = ChatPanel(Workspace.DUE_DILIGENCE, "KYB-01", Tab.SUMMARY, messages, ["What are the open issues?"])

    html = _due_diligence(app, "ardent_human_review", "analyst-1", "summary", chat)

    assert page_problems(html) == []
    log = next(n for n in parse(html).walk() if n.get("id") == "chat-log")
    assert log.get("role") == "log"  # each new message is read out once it is whole
    assert log.get("aria-live") == "polite"


def test_what_asking_swaps_into_the_chat_and_its_stream_are_usable(web: FlaskClient, two_requests: ApiClient) -> None:
    sign_in(web, "analyst-1")
    token = TOKEN.search(web.get("/login").text)
    assert token
    asked = web.post("/chat/customer/KYB-01/summary", data={"question": "Who are the directors?"}, headers={"HX-Request": "true", "X-CSRFToken": token.group(1)})
    streamed = ask_through_ui(web, "customer", "KYB-01", "summary", "Who are the directors?", whole=True)
    answer = streamed.partition("event: answer\ndata: ")[2].partition("\n\n")[0]

    assert fragment_problems(asked.text, into_live_region=True) == []  # swapped into the chat log
    assert fragment_problems(answer, into_live_region=True) == []
    assert 'aria-busy="true"' in asked.text  # read out once the answer replaces it, not token by token


def test_the_live_panel_announces_what_the_agents_do_now_and_nothing_around_it(app: Flask) -> None:
    """The panel is drawn again whole at each event: read out whole each time, it would never stop."""
    exported = _case("ardent_human_review")
    running = exported.model_copy(update={"detail": exported.detail.model_copy(update={"running": True, "waiting_for": None})})
    detail = running.detail
    with app.test_request_context("/due-diligence/KYB-01/summary"):
        login_user(DEMO_USERS["analyst-1"])
        html = render_template("due_diligence/workspace.html", detail=detail, tab="summary", tabs=TABS, chat=None, audit=running.audit, run=last_run(running.audit), questions=[], answers={}, report=report_view(detail, QUESTIONNAIRE))
        run, now = RunView(), datetime(2026, 1, 1, tzinfo=UTC)
        run.add(ProgressEvent(kind="start", step="intake", label="Accepting the request", at=now))
        run.add(ProgressEvent(kind="doing", label="Asking a model", at=now, use=ModelUse(prompt_tokens=1_200, context_tokens=128_000, run_tokens=5_000, run_limit=250_000, calls=2)))
        drawn = render_template("due_diligence/_run_progress.html", run=run)

    assert page_problems(html) == []
    panel = next(n for n in parse(html).walk() if n.get("sse-swap") == "progress,done")
    assert (panel.get("role"), panel.get("aria-live")) == ("status", "off")
    assert fragment_problems(drawn, into_live_region=True) == []
    assert [n.text() for n in parse(drawn).walk() if n.get("aria-live") == "polite"] == ["Accepting the request"]


def test_the_skip_link_is_first_and_lands_on_the_main_content(web: FlaskClient) -> None:
    html = web.get("/login").text

    assert re.search(r'<body[^>]*>\s*<a class="visually-hidden-focusable" href="#main">Skip to main content</a>', html)
    assert re.search(r'<main id="main"[^>]*tabindex="-1"', html)  # so the skip link moves focus, not just the scroll


@pytest.mark.parametrize(("workspace", "tabs"), [("due-diligence", TABS), ("customers", CUSTOMER_TABS)])
def test_each_tab_has_its_own_title_and_keeps_the_focus_on_its_link(web: FlaskClient, two_requests: ApiClient, workspace: str, tabs: list[str]) -> None:
    sign_in(web, "reviewer-1")

    pages = {tab: web.get(f"/{workspace}/KYB-01/{tab}").text for tab in tabs}
    titles = {tab: re.search(r"<title>([^<]+)</title>", html).group(1) for tab, html in pages.items()}  # type: ignore[union-attr]

    assert len(set(titles.values())) == len(tabs), titles  # a screen reader says which tab a page is
    assert all("Calder &amp; Finch" in title for title in titles.values())
    for tab, html in pages.items():
        assert all(f'id="tab-{name}"' in html for name in tabs)  # HTMX puts focus back on the link by its id
        assert re.search(rf'<a class="nav-link active" id="tab-{tab}" aria-current="page"', html)


def test_saving_an_answer_moves_the_focus_to_the_outcome(app: Flask) -> None:
    exported = _case("ardent_human_review")
    detail = exported.detail
    question = QuestionView.of(QUESTIONNAIRE.questions[0])
    with app.test_request_context("/due-diligence/KYB-01/questionnaire"):
        login_user(DEMO_USERS["analyst-1"])
        rows = {
            "saved": render_template("due_diligence/_answer_row.html", detail=detail, question=question, answer=None, error=None, typed=None, saved=True),
            "error": render_template("due_diligence/_answer_row.html", detail=detail, question=question, answer=None, error="the answer is blank", typed={"value": "", "reason": ""}, saved=False),
        }

    for outcome, row in rows.items():
        assert fragment_problems(row) == []
        focused = [n for n in parse(row).walk() if "autofocus" in n.attrs]
        assert [n.get("role") for n in focused] == ["status" if outcome == "saved" else "alert"]
