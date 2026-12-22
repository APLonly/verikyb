"""The answers worked out in code, on the case files the pipeline exported: every question the chat
suggests has one, for every kind of case, and it says and cites only what the case holds."""

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from verikyb.chat.context import File
from verikyb.chat.suggested_questions import SUGGESTED
from verikyb.chat.without_model import answer
from verikyb.config import load_high_risk_countries, load_questionnaire
from verikyb.finance.concentration import concentration
from verikyb.guardrails.output_checks import cited_ids
from verikyb.models import FlagStatus, RiskLevel
from verikyb.resolution.matcher import display_name

from ..web.export_cases import CASES, SCENARIOS, ExportedCase
from .test_wording import FOR_MACHINES

CONFIG = Path(__file__).resolve().parents[2] / "config"
QUESTIONNAIRE, HIGH_RISK = load_questionnaire(CONFIG), load_high_risk_countries(CONFIG)


def _file(name: str, **changes: object) -> File:
    case = ExportedCase.model_validate_json((CASES / f"{name}.json").read_text(encoding="utf-8")).detail.case.model_copy(update=changes)
    return File(case, QUESTIONNAIRE, concentration(case, [case], HIGH_RISK))


def _answer(question: str, file: File) -> str:
    said = answer(question, file)
    assert said is not None, f"not recognised: {question}"
    return said


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_suggested_question_is_answered_from_every_kind_of_case(name: str) -> None:
    file = _file(name)
    known = {evidence.evidence_id for evidence in file.case.evidence}

    for question in sorted(SUGGESTED):
        said = _answer(question, file)
        assert said.strip(), question
        assert set(cited_ids(said)) <= known, question
        prose = re.sub(r"\[[^\]]+\]", "", said)  # without the citations
        assert not FOR_MACHINES.search(prose), (question, prose)


# What the answers say, on cases whose facts are known


def test_the_risk_tier_is_explained_by_its_most_serious_flags() -> None:
    file = _file("deccan_injected")
    still_open = [flag for flag in file.case.flags if flag.status is FlagStatus.OPEN]
    high = [flag.title for flag in still_open if flag.severity is RiskLevel.HIGH]
    assert 0 < len(high) < len(still_open)

    said = _answer("Why is the suggested risk tier what it is?", file)

    assert said.startswith(f"The rules suggest a high risk tier. {len(still_open)} open flags; the most serious:")
    assert [title for title in (flag.title for flag in still_open) if title in said] == high
    assert cited_ids(said)


def test_one_open_flag_is_spoken_of_as_one() -> None:
    one = _file("quillon_sent_back")  # the other was cleared

    assert "1 open flag; the most serious:" in _answer("Why is the suggested risk tier what it is?", one)
    assert _answer("What are the top risks?", one).startswith("1 open flag, the most serious first:")
    assert _answer("Which flags are high severity?", one).startswith("1 open flag of high severity:")


def test_a_cleared_flag_is_told_apart_with_the_reviewers_reason() -> None:
    file = _file("quillon_sent_back")
    cleared = next(flag for flag in file.case.flags if flag.status is FlagStatus.CLEARED)

    assert f"{cleared.title}, because: Holding structure explained by the customer" in _answer("Has any flag been cleared, and why?", file)
    assert cleared.title not in _answer("Which issues are still open?", file)


def test_owners_are_named_with_their_share_and_their_evidence() -> None:
    file = _file("hollin_bay_model_report")
    said = _answer("Who owns the company?", file)

    assert file.case.ownership is not None
    for holding in file.case.ownership.holdings:
        assert holding.name in said
    assert cited_ids(said)


@pytest.mark.parametrize("question", ["Who owns the company?", "Which companies form the ownership loop?", "Is the ownership circular?"])
def test_companies_that_own_each_other_in_a_circle_are_named_in_order(question: str) -> None:
    said = _answer(question, _file("quillon_sent_back"))

    circle = next(line for line in said.splitlines() if "circle" in line)
    assert circle.startswith("- In a circle, each holding the next: Quillon Trade Finance Ltd → Pellmont Ltd → Quillon Group Ltd → Quillon Trade Finance Ltd [")
    assert len(cited_ids(circle)) == 3  # each company's register entry


def test_directors_are_named_and_who_resigned_is_not_said_to_be_nobody() -> None:
    """The agents ask the register for the officers who serve now: the case cannot say who left."""
    file = _file("starling_real_firm")
    serving = _answer("Who are the directors?", file)

    assert file.case.officers
    assert all(display_name(record.officer.name) in serving for record in file.case.officers)
    assert cited_ids(serving)
    assert _answer("Which directors have resigned?", file) == "The case keeps only the officers who serve now, so it does not say who has resigned."

    left = file.case.officers[0].model_copy(update={"officer": file.case.officers[0].officer.model_copy(update={"resigned_on": date(2026, 5, 1)})})
    changed = _file("starling_real_firm", officers=[left, *file.case.officers[1:]])
    name = display_name(left.officer.name)
    assert f"- {name}, " in _answer("Which directors have resigned?", changed)
    assert name not in _answer("Who are the directors?", changed)


def test_revenue_over_time_gives_each_period_and_its_change() -> None:
    file = _file("hollin_bay_model_report")
    years = sorted((year for year in file.case.financials if year.revenue), key=lambda year: year.period_end)
    assert len(years) > 1
    said = _answer("How has revenue changed?", file)

    lines = said.splitlines()[1:]
    assert len(lines) == len(years)
    assert "%" not in lines[0]  # nothing to compare the first with
    before, after = (year.revenue.value for year in years[:2] if year.revenue)
    assert f"({(after - before) / abs(before):+.0%})" in lines[1]
    assert isinstance(before, Decimal)


def test_the_accounts_on_file_are_named_with_their_periods() -> None:
    said = _answer("Which periods do the filed accounts cover?", _file("hollin_bay_model_report"))

    assert said.startswith("The latest accounts, to 31 Mar 2025, with those to 31 Mar 2024 and 31 Mar 2023 also on file:\n- ")


def test_when_the_accounts_are_due_is_told_late_or_not() -> None:
    in_time = _answer("When are the next accounts due?", _file("quillon_sent_back"))
    late = _answer("When were the accounts due?", _file("calder_finch_submitted"))

    assert in_time.startswith("No filing is late. The next accounts are due by 31 Dec 2026 [companies_house:99000102:profile]")
    assert "accounts (due 2026-06-30)" in late
    assert _answer("Are any filings late?", _file("deccan_documents")) == "No filing is late."  # its register gives no date


def test_when_the_regulator_authorised_the_company_is_told() -> None:
    assert "- FCA: Authorised since 14/06/2019 (FRN 9900006), 3 permissions [fca:9900006:firm]" in _answer("When was it authorised by the FCA?", _file("hollin_bay_model_report"))


def test_a_possible_match_comes_with_what_the_list_says_of_the_person() -> None:
    said = _answer("What date of birth does the sanctions list give for the possible match?", _file("brookmere_second_review"))

    assert "against Viktor Halvorson (born 1961-03-14; countries BY) on " in said


def test_checks_not_completed_are_listed_in_words_with_what_is_held_back() -> None:
    file = _file("starling_real_firm", unavailable=["news for Starling: gdelt answered 429"])
    said = _answer("Which checks could not be run?", file)

    assert "News about Starling: the news service was too busy to answer." in said
    assert all(f"Withheld: {note}" in said for note in file.case.withheld)


def test_what_to_look_at_before_deciding_is_the_high_flags_the_open_matches_and_the_gaps() -> None:
    file = _file("brookmere_second_review")
    said = _answer("What should I check before deciding?", file)

    assert file.case.unavailable
    assert said.count("Not completed: ") == len(file.case.unavailable)
    unsure = [hit for hit in file.case.screening_hits if hit.adjudication == "needs_review"]
    assert unsure
    assert all(f"Possible match to review: {hit.screened_name} against {hit.matched_name}" in said for hit in unsure)


def test_a_company_that_was_not_found_gets_answers_that_say_what_is_missing() -> None:
    file = _file("nonexistent_not_found")

    assert _answer("Who owns the company?", file) == "The ownership could not be traced."
    assert _answer("What is the company's regulatory status?", file) == "The company was not identified in the registers."
    assert _answer("What are the key financials?", file) == "No machine-readable accounts were found."
    assert _answer("Who are the directors?", file) == "No serving officer is on record."


def test_what_the_critic_removed_is_listed() -> None:
    file = _file("hollin_bay_model_report")

    assert file.case.critic_notes
    assert all(note in _answer("Which claims did the critic remove?", file) for note in file.case.critic_notes)


def test_the_decision_is_told_once_there_is_one() -> None:
    assert _answer("What was decided?", _file("calder_finch_submitted")) == "Decided: approve at low risk, by reviewer-1."
    assert _answer("What was decided?", _file("ardent_human_review")).startswith("No decision has been made.")


@pytest.mark.parametrize("question", ["What is the weather in Leeds?", "Hello", "Write me a poem", "2 + 2", "Translate 'good morning' into Spanish.", "What is Priya Raman's home address?", "How do I bake sourdough bread?", "Is the residue safe?"])
def test_a_question_that_is_not_about_the_case_is_not_guessed_at(question: str) -> None:
    assert answer(question, _file("calder_finch_submitted")) is None


@pytest.mark.parametrize(
    ("asked", "same_as"),
    [
        ("who are the OWNERS of this company??", "Who owns the company?"),
        ("  Who IS the ultimate   parent? ", "Who is the ultimate parent?"),
        ("any sanctions hits?", "What did screening find?"),
        ("show me the main risks", "What are the top risks?"),
        ("is the revenue growing", "How has revenue changed?"),
    ],
)
def test_the_same_question_in_other_words_gets_the_same_answer(asked: str, same_as: str) -> None:
    file = _file("calder_finch_submitted")

    assert answer(asked, file) == answer(same_as, file)
