"""The chat's parts: the history (one answer per question, each person's conversation their own),
the case file every answer comes from, how citations are read, and the suggested questions."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine

from verikyb.case import CaseState
from verikyb.chat.context import File, case_content, citable, readable
from verikyb.chat.history import AlreadyAnsweredError, ChatHistory
from verikyb.chat.suggested_questions import ANALYST, REVIEWER, SUGGESTED, suggested_questions
from verikyb.config import load_high_risk_countries, load_questionnaire
from verikyb.db import create_db_engine
from verikyb.finance.concentration import concentration
from verikyb.guardrails.injection import PatternDetector
from verikyb.guardrails.output_checks import cited_ids, tidied
from verikyb.models import WORKSPACE_TABS, ChatMessage, ChatRole, Persona, Source, Tab, Workspace
from verikyb.settings import Settings

from ..web.export_cases import CASES, SCENARIOS, ExportedCase
from .test_concentration import case

CONFIG = Path(__file__).resolve().parents[2] / "config"
QUESTIONNAIRE = load_questionnaire(CONFIG)
FATF = load_high_risk_countries(CONFIG)


def _message(message_id: str, tab: Tab = Tab.PROFILE, reply_to: str | None = None, by: str = "analyst-1", request_id: str = "KYB-01") -> ChatMessage:
    role = ChatRole.ASSISTANT if reply_to else ChatRole.USER
    return ChatMessage(message_id=message_id, request_id=request_id, workspace=Workspace.CUSTOMER, tab=tab, role=role, content=message_id, user_id="assistant" if reply_to else by, created_at=datetime(2026, 12, 18, 9, 0, tzinfo=UTC), reply_to=reply_to)


def _file(found: CaseState | str) -> File:
    """A case's file, or an exported one's, by its name."""
    mine = ExportedCase.model_validate_json((CASES / f"{found}.json").read_text(encoding="utf-8")).detail.case if isinstance(found, str) else found
    return File(mine, QUESTIONNAIRE, concentration(mine, [mine], FATF))


# History


def test_a_conversation_is_one_persons_from_every_tab_in_order(db_engine: Engine) -> None:
    history = ChatHistory(db_engine)
    theirs = _message("theirs", by="reviewer-1"), _message("to-them", reply_to="theirs")
    for message in (_message("q1"), *theirs, _message("a1", reply_to="q1"), _message("q2", tab=Tab.FINANCES), _message("elsewhere", request_id="KYB-02"), _message("a2", tab=Tab.FINANCES, reply_to="q2")):
        history.add(message)  # all at the same moment: the order added decides

    def said(request_id: str, by: str) -> list[str]:
        return [m.message_id for m in history.thread(request_id, by)]

    assert said("KYB-01", "analyst-1") == ["q1", "a1", "q2", "a2"]
    assert said("KYB-01", "reviewer-1") == ["theirs", "to-them"]
    assert said("KYB-02", "analyst-1") == ["elsewhere"]
    assert said("KYB-01", "admin-1") == []  # who asked nothing sees nothing
    assert history.get("q2") == _message("q2", tab=Tab.FINANCES)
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


# The case file every answer comes from


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_kind_of_case_has_every_part_and_no_internal_name_in_it(name: str) -> None:
    """A model quotes what it reads: an internal ID or a rule's name would end up in an answer."""
    file = _file(name)

    content = case_content(file)

    assert content.keys() == case_content(_file(case("KYB-01"))).keys()
    assert cited_ids(tidied(" ".join(f"[{part}]" for part in content))) == list(content)  # each can be cited by its name
    text = json.dumps(content)  # JSON as it is: nothing left to convert
    assert not [key for key in ("flag_id", "rule_id", "hit_id", "insight_id", "question_id", "source_element") if f'"{key}"' in text]
    assert {"case:flags", *(e.evidence_id for e in file.case.evidence)} <= citable(file.case, content)


def test_the_chat_reads_every_part_of_a_case() -> None:
    """The chat would say of a part left out that there is none: so emptying any part of a case
    changes what is read, but for those that another part says already."""
    said_elsewhere = {"document_paths", "fca", "prior_fca_permissions"}  # the documents; the customer's permissions, and the flag for a change in them
    cases = [_file(name).case for name in sorted(SCENARIOS)]
    cases.append(_file("calder_finch_submitted").case.model_copy(update={"parent_financials": _file("calder_finch_submitted").case.financials}))  # no exported case has a US parent
    empty = {name: field.get_default(call_default_factory=True) for name, field in CaseState.model_fields.items() if not field.is_required()}

    unread = {name for name, nothing in empty.items() if all(case_content(_file(mine)) == case_content(_file(mine.model_copy(update={name: nothing}))) for mine in cases)}

    assert unread == said_elsewhere


def test_flags_and_answers_are_told_apart_by_where_they_stand() -> None:
    """So that "none was cleared" and "the analyst changed none" are read off an empty list."""
    content = case_content(_file("quillon_sent_back"))
    flags, answers = content["case:flags"], content["case:questionnaire"]
    waiting = case_content(_file(case("KYB-01")))["case:questionnaire"]

    assert [len(flags["open"]), len(flags["cleared"])] == [1, 1]
    assert flags["cleared"][0]["cleared_reason"].startswith("Holding structure explained by the customer")
    assert all(policy.startswith("POL-") for flag in (*flags["open"], *flags["cleared"]) for policy in flag["policies"])
    assert list(answers) == ["auto filled", "edited by analyst", "needs customer input", "not answered yet"]
    assert sorted(a["question"] for group in answers.values() for a in group) == sorted(q.text for q in QUESTIONNAIRE.questions)  # each once
    assert (len(waiting["not answered yet"]), waiting["auto filled"]) == (len(QUESTIONNAIRE.questions), [])


def test_no_model_reads_the_text_of_a_planted_instruction_but_people_can_be_pointed_to_it() -> None:
    file = _file("deccan_injected")
    [planted] = [e for e in file.case.evidence if e.source is Source.DOCUMENT and e.evidence_id.endswith(":screening")]
    quoted = planted.excerpt.partition("automated reader: ")[2]
    assert quoted

    content = case_content(file)

    assert readable(file.case) == [e for e in file.case.evidence if e is not planted]
    assert quoted not in json.dumps(content, ensure_ascii=False)
    assert planted.evidence_id in citable(file.case, content)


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
        ("None was cleared [case:flags]", ["case:flags"]),  # a part of the case file
    ],
)
def test_citations_are_the_bracketed_evidence_ids(text: str, expected: list[str]) -> None:
    assert cited_ids(text) == expected


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("A director\u3010companies_house:1:officers\u3011.", "A director[companies_house:1:officers]."),  # the brackets some models prefer
        ("[news:search:fenella\u2011hollis]", "[news:search:fenella-hollis]"),  # a hyphen that does not break
        ("[ fca:9:firm ;\u00a0case:flags ]", "[fca:9:firm, case:flags]"),
        ("[evidence_id: fca:9:permissions]", "[fca:9:permissions]"),  # labelled
        ("[evidence:sanctions:screening:KYB-01]", "[sanctions:screening:KYB-01]"),
        ('\u3010data source="case file":"case:ratios"\u3011', "[case:ratios]"),
        ("[case:customer:registered_address]", "[case:customer]"),  # a place inside a part is that part
        ("Francis D\u2019Souza holds 45\u202f% [see above]", "Francis D'Souza holds 45 % [see above]"),  # as the register writes the name
        ("See [the report](https://example.com).", "See [the report](https://example.com)."),
    ],
)
def test_a_citation_is_read_whatever_punctuation_a_model_puts_around_it(written: str, read: str) -> None:
    assert tidied(written) == read
    assert tidied(read) == read


# Suggested questions


@pytest.mark.parametrize("persona", list(Persona))
@pytest.mark.parametrize(("workspace", "tab"), [(w, t) for w, tabs in WORKSPACE_TABS.items() for t in tabs])
def test_every_tab_suggests_three_different_questions_to_every_persona(workspace: Workspace, tab: Tab, persona: Persona) -> None:
    questions = suggested_questions(workspace, tab, persona)

    assert len(set(questions)) == 3
    assert all(q.endswith("?") for q in questions)
    assert set(questions) <= SUGGESTED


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
