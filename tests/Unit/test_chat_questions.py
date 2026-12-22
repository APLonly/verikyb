"""The chat evaluation's questions (evals/chat/questions.yaml) as written: each is asked of a company
the evaluation requests by number, on a tab its workspace has, once, and expects an answer to
check exactly when it is not to be refused. A question the request's evidence cannot answer is
reported as the dataset's error, and breaks the gate, rather than counting as a wrong answer."""

from datetime import UTC, datetime
from typing import Any

import pytest
from evals import datasets
from evals.datasets import ChatQuestion
from evals.run_evals import Results, _unanswerable, gate
from pydantic import ValidationError

from verikyb.models import Evidence, Source


def test_every_question_is_asked_of_a_company_requested_by_number_once() -> None:
    questions = datasets.chat_questions()
    by_number = {request.company for request in datasets.golden().requests if request.company_number}

    assert {q.company for q in questions} <= by_number  # any other has no run to ask: the evaluation would stop
    asked = [(q.company, q.workspace, q.tab, q.question.casefold()) for q in questions]
    assert len(asked) == len(set(asked))
    for company in by_number:  # each company has questions to answer and to refuse
        assert {q.refuse for q in questions if q.company == company} == {True, False}


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"workspace": "customer", "tab": "questionnaire", "evidence": ["e"], "terms": ["t"]}, "the customer workspace has no questionnaire tab"),
        ({"workspace": "customer", "tab": "profile", "evidence": ["e"]}, "needs the evidence it may cite and the terms"),
        ({"workspace": "customer", "tab": "profile", "terms": ["t"]}, "needs the evidence it may cite and the terms"),
        ({"workspace": "due-diligence", "tab": "summary", "refuse": True, "evidence": ["e"]}, "expects no evidence and no terms"),
    ],
)
def test_a_question_that_could_never_be_scored_right_is_refused(fields: dict[str, Any], error: str) -> None:
    with pytest.raises(ValidationError, match=error):
        ChatQuestion.model_validate({"company": "99000101", "question": "Who owns the company?", **fields})


def _evidence(evidence_id: str, excerpt: str) -> Evidence:
    source, _, key = evidence_id.partition(":")
    return Evidence(evidence_id=evidence_id, request_id="KYB-01", source=Source(source), locator=key, excerpt=excerpt, retrieved_at=datetime.now(UTC))


OWNERS = _evidence("companies_house:99000202:owners", "Eleanor Marsh holds 50-75% of Brightwater Holdings Ltd; Tomas Varga holds 25-50% of Brightwater Holdings Ltd")
PROFILE = _evidence("companies_house:99000101:profile", "Larkfield Ventures Ltd (99000101), active, incorporated 2019-03-14")
QUESTION = ChatQuestion(company="99000101", workspace="customer", tab="risks", question="Who else could be a beneficial owner?", evidence=[OWNERS.evidence_id, "companies_house:99000201:owners"], terms=["tomas varga"])


def test_a_question_is_answerable_when_the_request_holds_evidence_that_says_every_term() -> None:
    assert _unanswerable(QUESTION, [PROFILE, OWNERS]) is None  # terms ignore case; one of the evidence is enough
    assert _unanswerable(QUESTION, [PROFILE]) == "cannot be answered: the request holds none of ['companies_house:99000202:owners', 'companies_house:99000201:owners']"
    assert _unanswerable(QUESTION.model_copy(update={"terms": ["Tomas Varga", "Eleanor Marsh", "Gideon"]}), [OWNERS]) == "cannot be answered: no evidence it may cite says ['Gideon']"
    assert _unanswerable(QUESTION.model_copy(update={"terms": ["active"]}), [PROFILE, OWNERS]) == "cannot be answered: no evidence it may cite says ['active']"  # held, but not in evidence it may cite


def test_a_question_that_cannot_be_answered_breaks_the_gate() -> None:
    results = Results(mode="none", fast=False)
    results.metrics = {"chat_answer_correctness": 0.9}
    results.fail("chat", "a wrong answer is the metric's business")

    assert gate(results, {"offline": {"chat_answer_correctness": 0.68}}) == []

    results.fail("chat dataset", "99000101 customer/risks: 'Who else could be a beneficial owner?' cannot be answered")

    assert gate(results, {"offline": {"chat_answer_correctness": 0.68}}) == ["evals/chat/questions.yaml: 1 question cannot be answered as written (see the chat dataset failures)"]
