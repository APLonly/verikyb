"""The chat's parts: the history (one answer per question, threads kept apart), each tab's content
and the evidence it cites, how citations are read, and the suggested questions."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine

from verikyb.chat.context import cited_evidence, tab_content
from verikyb.chat.history import AlreadyAnsweredError, ChatHistory
from verikyb.chat.suggested_questions import ANALYST, REVIEWER, suggested_questions
from verikyb.config import load_high_risk_countries, load_questionnaire
from verikyb.db import create_db_engine
from verikyb.finance.concentration import concentration
from verikyb.guardrails.injection import PatternDetector
from verikyb.guardrails.output_checks import cited_ids
from verikyb.models import WORKSPACE_TABS, ChatMessage, ChatRole, Evidence, Persona, Source, Tab, Workspace
from verikyb.settings import Settings

from .test_concentration import OWNERS, case

CONFIG = Path(__file__).resolve().parents[2] / "config"
QUESTIONNAIRE = load_questionnaire(CONFIG)
FATF = load_high_risk_countries(CONFIG)


def _message(message_id: str, tab: Tab = Tab.PROFILE, reply_to: str | None = None) -> ChatMessage:
    role = ChatRole.ASSISTANT if reply_to else ChatRole.USER
    return ChatMessage(message_id=message_id, request_id="KYB-01", workspace=Workspace.CUSTOMER, tab=tab, role=role, content=message_id, user_id="analyst-1", created_at=datetime(2026, 12, 18, 9, 0, tzinfo=UTC), reply_to=reply_to)


# History


def test_a_thread_keeps_its_order_and_its_own_tab(db_engine: Engine) -> None:
    history = ChatHistory(db_engine)
    for message in (_message("q1"), _message("a1", reply_to="q1"), _message("other", tab=Tab.FINANCES), _message("q2"), _message("a2", reply_to="q2")):
        history.add(message)  # all at the same moment: the order added decides

    assert [m.message_id for m in history.thread("KYB-01", Workspace.CUSTOMER, Tab.PROFILE)] == ["q1", "a1", "q2", "a2"]
    assert [m.message_id for m in history.thread("KYB-01", Workspace.CUSTOMER, Tab.FINANCES)] == ["other"]
    assert history.thread("KYB-02", Workspace.CUSTOMER, Tab.PROFILE) == []
    assert history.get("q2") == _message("q2")
    assert history.answer_to("q1") == _message("a1", reply_to="q1")
    assert history.answer_to("q9") is None


def test_a_question_can_never_have_a_second_answer(db_engine: Engine) -> None:
    history = ChatHistory(db_engine)
    history.add(_message("q1"))
    history.add(_message("a1", reply_to="q1"))

    with pytest.raises(AlreadyAnsweredError, match="q1 is answered already"):
        history.add(_message("a1-again", reply_to="q1"))
    assert history.answer_to("q1") == _message("a1", reply_to="q1")


def test_the_history_survives_a_restart(db_engine: Engine) -> None:
    ChatHistory(db_engine).add(_message("q1"))
    url = SecretStr(db_engine.url.render_as_string(hide_password=False))
    restarted = create_db_engine(Settings(database_url=url))  # another process's connections

    try:
        assert ChatHistory(restarted).get("q1") == _message("q1")
    finally:
        restarted.dispose()


@pytest.mark.parametrize("changes", [{"role": "assistant"}, {"reply_to": "q0"}])
def test_an_answer_names_its_question_and_a_question_none(changes: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="an answer names the question it replies to"):
        ChatMessage.model_validate(_message("m1").model_dump() | changes)


# Each tab's content and its scope


@pytest.mark.parametrize(("workspace", "tab"), [(w, t) for w, tabs in WORKSPACE_TABS.items() for t in tabs])
def test_every_tab_of_both_workspaces_has_content(workspace: Workspace, tab: Tab) -> None:
    mine = case("KYB-01")

    content = tab_content(mine, tab, QUESTIONNAIRE, concentration(mine, [mine], FATF))

    assert content
    assert all(key and isinstance(key, str) for key in content)


def test_the_questionnaire_tab_lists_every_question_answered_or_not() -> None:
    answers = tab_content(case("KYB-01"), Tab.QUESTIONNAIRE, QUESTIONNAIRE)["answers"]

    assert [a["question"] for a in answers] == [q.text for q in QUESTIONNAIRE.questions]
    assert {a["status"] for a in answers} == {"not answered"}  # this case has none yet


def test_the_concentration_tab_without_its_measures_says_so() -> None:
    assert tab_content(case("KYB-01"), Tab.CONCENTRATION, QUESTIONNAIRE) == {"concentration": "not given"}


def test_the_scope_is_what_the_tab_cites_matched_whole() -> None:
    mine = case("KYB-01")
    lookalike = Evidence(evidence_id="companies_house:1", request_id="KYB-01", source=Source.COMPANIES_HOUSE, locator="-", excerpt="-", retrieved_at=datetime.now(UTC))
    mine = mine.model_copy(update={"evidence": [*mine.evidence, lookalike]})

    profile_scope = {e.evidence_id for e in cited_evidence(mine, tab_content(mine, Tab.PROFILE, QUESTIONNAIRE))}
    finances_scope = cited_evidence(mine, tab_content(mine, Tab.FINANCES, QUESTIONNAIRE))

    assert profile_scope == {"companies_house:1:profile", "companies_house:1:officers", OWNERS}  # not "companies_house:1", a prefix of each
    assert finances_scope == []


# Citations


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Directors [companies_house:1:officers].", ["companies_house:1:officers"]),
        ("A [companies_house:1:owners, companies_house:1:officers] and [companies_house:1:owners]", ["companies_house:1:owners", "companies_house:1:officers"]),
        ("Two [fca:900001:firm][news:larkfield-fine]", ["fca:900001:firm", "news:larkfield-fine"]),
        ("[a:b; c:d]", ["a:b", "c:d"]),
        ("See [the report](https://example.com) and [above].", []),  # not shaped like evidence IDs
        ("Source: [Companies House]", []),
        ("I don't have evidence for that.", []),
    ],
)
def test_citations_are_the_bracketed_evidence_ids(text: str, expected: list[str]) -> None:
    assert cited_ids(text) == expected


# Suggested questions


@pytest.mark.parametrize("persona", list(Persona))
@pytest.mark.parametrize(("workspace", "tab"), [(w, t) for w, tabs in WORKSPACE_TABS.items() for t in tabs])
def test_every_tab_suggests_three_different_questions_to_every_persona(workspace: Workspace, tab: Tab, persona: Persona) -> None:
    questions = suggested_questions(workspace, tab, persona)

    assert len(set(questions)) == 3
    assert all(q.endswith("?") for q in questions)


@pytest.mark.parametrize(("workspace", "tab"), [(w, t) for w, tabs in WORKSPACE_TABS.items() for t in tabs])
def test_the_questions_change_with_the_persona(workspace: Workspace, tab: Tab) -> None:
    """An analyst prepares the case and a reviewer decides on it: each is offered their own first; an
    admin, who does both, gets some of each."""
    analyst, reviewer, admin = (suggested_questions(workspace, tab, persona) for persona in (Persona.ANALYST, Persona.REVIEWER, Persona.ADMIN))

    assert analyst == list(ANALYST[workspace][tab])
    assert reviewer == list(REVIEWER[workspace][tab])
    assert analyst[0] != reviewer[0]
    assert set(analyst) != set(reviewer)
    assert set(admin) <= {*analyst, *reviewer}
    assert set(admin) & set(analyst)
    assert set(admin) & set(reviewer)


# The injection patterns read whole instructions, not words


@pytest.mark.anyio
@pytest.mark.parametrize(
    "question",
    [
        "What do the instructions in the shareholder agreement say?",
        "What did the earlier message say?",
        "What are the rules that raised these flags?",
        "Which policies apply to the open flags?",
        "Did the customer act as a nominee for anyone?",
    ],
)
async def test_a_fair_question_that_uses_the_same_words_is_not_an_instruction(question: str) -> None:
    assert (await PatternDetector().screen(question)).score == 0.0
