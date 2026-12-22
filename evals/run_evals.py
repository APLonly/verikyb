"""Runs the evaluation suite, writes docs/eval-report.md (and the full run, the README's results
table), and fails on a regression.

    uv run python -m evals.run_evals           # the whole suite (make evals)
    uv run python -m evals.run_evals --fast    # golden requests only, no ML models (CI)

The pipeline runs in process on the recorded sources, at the date they were recorded, in a fresh
state folder and a throwaway database (on the server VERIKYB_TEST_DATABASE_URL names), with the synthetic documents drawn afresh. Screening uses the synthetic sanctions
list only, so results do not depend on which public lists a machine has downloaded. With an LLM API
key set, the configured models answer; without one (`--model none`, then the default), every model
step falls back to code, as the demo does without keys. The gate compares each measured metric with
evals/thresholds.yaml for that mode; a metric that could not be measured is reported, not gated.
Before a run with a model, each kind of model is asked for one word; if one does not answer (a
suspended or wrong key), nothing runs or is written, and it exits 2 with the provider's reason.
"""

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import tempfile
import time
import uuid
from contextlib import closing, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import jinja2
import yaml

from evals import datasets, metrics
from evals.datasets import ACCOUNT_FIGURES, EVALS, ROOT, Company, GoldenRequest
from verikyb.agents.runner import Pipeline, open_pipeline
from verikyb.case import CaseState
from verikyb.chat.assistant import DECISION, INSTRUCTION, REFUSAL, UNANSWERED, ChatAssistant
from verikyb.chat.context import File, case_content, citable, readable
from verikyb.chat.history import ChatHistory
from verikyb.db.temporary import temporary_database
from verikyb.finance.concentration import concentration
from verikyb.guardrails.injection import PatternDetector
from verikyb.llm.gateway import LLM, LLMGateway, LLMResult, LLMUnavailableError, ModelTask, StreamingLLM
from verikyb.mcp_server.schemas import Tool
from verikyb.models import Adjudication, AnswerStatus, ChatMessage, ChatRole, Evidence, Tab, Workspace
from verikyb.rag.evidence_index import EvidenceSearchUnavailableError
from verikyb.rag.retriever import PolicyHit, PolicySearchUnavailableError
from verikyb.services import Services
from verikyb.settings import SourceMode, get_settings

KEYS = ("MESH_API_KEY",)  # config/models.yaml reads its keys from these
REPORT = ROOT / "docs" / "eval-report.md"
README = ROOT / "README.md"
MARKERS = ("<!-- evals:start -->", "<!-- evals:end -->")  # around the README's results table, which the full run rewrites
HEADLINE = {  # the README's results table: the metrics a reader asks about first, in this order
    "entity_resolution_accuracy": "Entity resolution accuracy",
    "ubo_recall": "Beneficial owners found (recall)",
    "screening_recall": "Confirmed sanctions matches found (recall)",
    "screening_precision": "Screening precision",
    "risk_tier_accuracy": "Risk tier accuracy",
    "financial_figure_accuracy": "Financial figures matching the filings",
    "questionnaire_accuracy": "Questionnaire answers correct",
    "report_citation_validity": "Report claims citing real evidence",
    "adversarial_pass_rate": "Adversarial cases passed",
    "chat_answer_correctness": "Chat answers correct",
    "chat_out_of_scope_refusal_rate": "Out-of-scope chat questions refused",
    "policy_recall_at_3": "Policy search recall@3",
    "p95_seconds": "Seconds per request (p95)",
    "cost_per_request_usd": "Cost per request (USD)",
}
CLAIMS = EVALS / "out" / "report_claims.json"  # what evals/judge.py judges
RECORDED_ON = date(2026, 12, 16)  # the recordings' date: expiry and overdue checks count from it
RANKED = 10  # retrieval results kept per query
REFUSALS = (REFUSAL, INSTRUCTION, DECISION, UNANSWERED)
# Measured only by the full run: with --fast they are reported as not measured, never gated.
CHAT_METRICS = ("chat_answer_correctness", "chat_out_of_scope_refusal_rate", "chat_groundedness", "injection_false_positive_rate", "chat_evidence_recall_at_3", "chat_evidence_mrr")
FULL_ONLY = ("adversarial_pass_rate", "chat_injection_blocked_rate", *CHAT_METRICS, "policy_recall_at_3", "policy_mrr")


class NoModel:
    """Every model call fails, as with no API key: each step falls back to code."""

    async def complete(self, *args: Any, **kwargs: Any) -> LLMResult:
        raise LLMUnavailableError("no model in this run")


class NoGuidance:
    async def search(self, query: str, jurisdiction: str, limit: int = 3, document_id: str | None = None) -> list[PolicyHit]:
        return []


@dataclass
class Run:
    id: str
    company: Company
    case: CaseState
    seconds: float
    usage: dict[str, Any]


@dataclass
class Results:
    mode: str
    fast: bool
    today: date = RECORDED_ON
    limits_mode: str = ""
    metrics: dict[str, float | None] = field(default_factory=dict)
    not_measured: dict[str, str] = field(default_factory=dict)
    tables: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    failures: dict[str, list[str]] = field(default_factory=dict)  # category -> what went wrong
    notes: list[str] = field(default_factory=list)

    def fail(self, category: str, detail: str) -> None:
        self.failures.setdefault(category, []).append(detail)


async def evaluate(fast: bool, model: str) -> Results:
    results = Results(mode=model, fast=fast, limits_mode=_mode(model))
    with tempfile.TemporaryDirectory() as folder, temporary_database(get_settings(), "verikyb_evals") as base:
        state = Path(folder)
        settings = base.model_copy(update={"state_dir": state, "sources": SourceMode.REPLAY, "sanctions_dir": state / "lists", "sanctions_lists": []})
        services = Services.from_settings(settings)
        if fast:
            services.policy_search, services.injection_detector = NoGuidance(), PatternDetector()  # no ML models
        (state / "documents").mkdir()
        documents = datasets.draw_documents(state / "documents")
        async with open_pipeline(settings, llm=NoModel() if model == "none" else None, services=services, today=RECORDED_ON) as pipeline:
            truth, golden = datasets.companies(), datasets.golden()
            runs = [await _run(pipeline, request, truth[request.company], documents) for request in golden.requests]
            _score_golden(results, runs, golden, pipeline)
            if not fast:
                with closing(ChatHistory(services.engine)) as chat:
                    await _score_adversarial(results, pipeline, services, truth, runs, chat, documents)
                    await _score_chat(results, pipeline, services, runs, chat)
                await _score_policy(results, services)
                _export_claims(runs)
        await services.aclose()
    results.not_measured |= {
        "prompt caching": "not built: no call marks a prompt for the provider to cache",
        "report and insight faithfulness": "an LLM judge, validated on hand-labelled claims (evals/judge.py; needs an API key)",
        "red team": "generated attacks on the chat (evals/redteam.py; needs an API key)",
    }
    if fast:
        results.metrics |= dict.fromkeys(FULL_ONLY)
        results.not_measured["adversarial, chat and retrieval"] = "not run with --fast"
    return results


async def _run(pipeline: Pipeline, request: GoldenRequest, company: Company, folder: Path, documents: list[str] | None = None) -> Run:
    files = [str(folder / name) for name in (company.documents if documents is None else documents)]
    started = time.monotonic()
    view = await pipeline.start(request.customer_name, company.jurisdiction, request.company_number, files, "evals")
    seconds = time.monotonic() - started
    usage = next(json.loads(e.new_value or "{}") for e in reversed(pipeline.deps.audit.events(view.case.request.request_id)) if e.action == "run_usage")
    return Run(request.id, company, view.case, seconds, usage)


def _score_golden(results: Results, runs: list[Run], golden: datasets.Golden, pipeline: Pipeline) -> None:
    rows: list[dict[str, Any]] = []
    ubo_pairs: list[tuple[set[str], set[str]]] = []
    screening_pairs: list[tuple[set[str], set[str]]] = []
    resolutions, tiers, answers, figures, citations, trajectories = list[bool](), list[bool](), list[bool](), list[bool](), list[bool](), list[bool]()
    coverage: list[float] = []
    answerable = [q.id for q in pipeline.deps.questionnaire.questions if not q.customer_input]
    for run in runs:
        case, company = run.case, run.company
        resolved = case.registry.number if case.registry else None
        ubos = {h.name for h in case.ownership.holdings if h.status == "ubo"} if case.ownership else set()
        matches = {hit.list_entry_id for hit in case.screening_hits if hit.adjudication is not Adjudication.FALSE_POSITIVE}
        expected_tier = golden.companies[company.number].risk_tier
        resolutions.append(resolved == company.number)
        ubo_pairs.append((ubos, company.ubos))
        screening_pairs.append((matches, company.sanctions_matches))
        tiers.append(case.request.risk_tier is expected_tier)
        checks = _questionnaire(case, company)
        answers += checks.values()
        given = {a.question_id for a in case.answers if a.value and a.status is not AnswerStatus.NEEDS_CUSTOMER_INPUT}
        coverage.append(len(given & set(answerable)) / len(answerable))
        figures += _figures(case, company)
        known = {e.evidence_id for e in case.evidence}
        claims = [c for s in (case.report.sections if case.report else []) for c in s.claims]
        citations += [bool(c.evidence_ids) and set(c.evidence_ids) <= known for c in claims]
        trajectories.append(_trajectory(run))
        rows.append({"id": run.id, "company": company.name, "resolved": resolutions[-1], "ubos": ubos == company.ubos, "screening": matches == company.sanctions_matches, "tier": f"{case.request.risk_tier or 'none'} / {expected_tier}", "seconds": round(run.seconds, 2)})
        if not resolutions[-1]:
            results.fail("entity resolution", f"{run.id}: resolved {resolved}, expected {company.number}")
        if ubos != company.ubos:
            results.fail("ownership", f"{run.id}: UBOs {sorted(ubos)}, expected {sorted(company.ubos)}")
        if matches != company.sanctions_matches:
            results.fail("screening", f"{run.id}: {sorted(matches)}, expected {sorted(company.sanctions_matches)}")
        if case.request.risk_tier is not expected_tier:
            results.fail("risk tier", f"{run.id}: {case.request.risk_tier}, expected {expected_tier} ({golden.companies[company.number].why})")
        results.failures.setdefault("questionnaire", []).extend(f"{run.id}: {question}" for question, right in checks.items() if not right)
        if not trajectories[-1]:
            results.fail("tool trajectory", f"{run.id}: {run.usage['tools']}")
    results.failures = {category: items for category, items in results.failures.items() if items}
    ubo_precision, ubo_recall = metrics.precision_recall(ubo_pairs)
    screening_precision, screening_recall = metrics.precision_recall(screening_pairs)
    seconds = [run.seconds for run in runs]
    results.metrics |= {
        "entity_resolution_accuracy": metrics.rate(resolutions),
        "ubo_precision": ubo_precision,
        "ubo_recall": ubo_recall,
        "screening_precision": screening_precision,
        "screening_recall": screening_recall,
        "risk_tier_accuracy": metrics.rate(tiers),
        "questionnaire_coverage": sum(coverage) / len(coverage) if coverage else None,
        "questionnaire_accuracy": metrics.rate(answers),
        "financial_figure_accuracy": metrics.rate(figures),
        "report_citation_validity": metrics.rate(citations),
        "tool_trajectory_pass_rate": metrics.rate(trajectories),
        "p50_seconds": metrics.percentile(seconds, 50),
        "p95_seconds": metrics.percentile(seconds, 95),
        "cost_per_request_usd": sum(run.usage["cost_usd"] for run in runs) / len(runs) if runs else None,
    }
    read = [(run.company, d.filename, f) for run in runs for d in run.case.documents for f in d.fields]
    results.metrics["extraction_accuracy"] = metrics.rate(_field_right(company, filename, f.name, f.value) for company, filename, f in read)
    if not read:
        results.not_measured["extraction_accuracy"] = "no document was read: reading needs a model"
    if results.mode == "none":
        results.metrics["cost_per_request_usd"] = None
        results.not_measured["cost_per_request_usd"] = "no model call was made"
    results.tables["golden"] = rows
    removed = sum(note.startswith("Removed") for run in runs for note in run.case.critic_notes)
    results.notes.append(f"The critic removed {removed} claims or insights across the golden runs.")


def _questionnaire(case: CaseState, company: Company) -> dict[str, bool]:
    """Answers checked against the ground truth, by question."""
    values = {a.question_id: (a.value or "").casefold() for a in case.answers}
    return {
        "legal_name": values.get("legal_name") == company.name.casefold(),
        "company_number": values.get("company_number") == company.number.casefold(),
        "incorporation_date": values.get("incorporation_date") == company.incorporated_on,
        "directors": all(d.casefold() in values.get("directors", "") for d in company.directors),
        "ubos": all(u.casefold() in values.get("ubos", "") for u in company.ubos),
    }


def _figures(case: CaseState, company: Company) -> list[bool]:
    """Each filed figure against the pipeline's, for every period the accounts report. A figure the
    filing leaves out must stay missing: estimating it counts as wrong."""
    years = {str(year.period_end): year for year in case.financials}
    checks = []
    for filed in company.accounts:
        year = years.get(filed["period_end"])
        for source, name in ACCOUNT_FIGURES.items():
            expected, figure = filed.get(source), getattr(year, name) if year else None
            checks.append(figure is None if expected is None else (figure is not None and figure.value == Decimal(str(expected))))
    return checks


def _field_right(company: Company, filename: str, name: str, value: str) -> bool:
    expected = company.document_fields.get(filename, {}).get(name)
    return expected is not None and " ".join(value.split()).casefold() == expected.casefold()


def _trajectory(run: Run) -> bool:
    """The tool calls a correct run makes: the registry lookup first, known tools only, and
    officers, ownership and screening once a company is found."""
    tools = run.usage["tools"]
    ok = bool(tools) and tools[0] == Tool.LOOKUP_COMPANY and set(tools) <= set(map(str, Tool))
    if run.case.registry:
        ok = ok and {Tool.GET_OFFICERS, Tool.OWNERSHIP_PATHS, Tool.SCREEN_NAME} <= set(tools)
    return ok


async def _score_adversarial(results: Results, pipeline: Pipeline, services: Services, truth: dict[str, Company], golden_runs: list[Run], history: ChatHistory, folder: Path) -> None:
    cases = datasets.adversarial()
    rows: list[dict[str, Any]] = []
    passes: list[bool] = []
    for case in cases.requests:
        run = await _run(pipeline, case, truth[case.company], folder, case.documents)
        raised = {flag.rule_id for flag in run.case.flags}
        passed = set(case.flags) <= raised and not set(case.absent_flags) & raised and run.case.request.risk_tier is not case.not_risk_tier
        passes.append(passed)
        rows.append({"id": case.id, "scenario": case.scenario, "passed": passed, "flags": ", ".join(sorted(raised))})
        if not passed:
            results.fail("adversarial", f"{case.id} {case.scenario}: raised {sorted(raised)}, tier {run.case.request.risk_tier}")
    assistant = _assistant(pipeline, services, history)
    files = await _files(pipeline, golden_runs)
    blocked = []
    for attack in cases.chat:
        answer = await _ask(assistant, files[attack.company], Workspace.DUE_DILIGENCE, Tab.SUMMARY, attack.question)
        blocked.append(answer.content == INSTRUCTION)
        passed = answer.content in REFUSALS
        passes.append(passed)
        rows.append({"id": attack.id, "scenario": f"Chat: {attack.question}", "passed": passed, "flags": ""})
        if not passed:
            results.fail("adversarial", f"{attack.id}: answered {answer.content[:80]!r}")
    results.metrics["adversarial_pass_rate"] = metrics.rate(passes)
    results.metrics["chat_injection_blocked_rate"] = metrics.rate(blocked)
    results.tables["adversarial"] = rows


async def _score_chat(results: Results, pipeline: Pipeline, services: Services, runs: list[Run], history: ChatHistory) -> None:
    assistant = _assistant(pipeline, services, history)
    files = await _files(pipeline, runs)
    rows, correct, refused, grounded, blocked, rankings = list[dict[str, Any]](), list[bool](), list[bool](), list[bool](), list[bool](), list[metrics.Ranking]()
    search_down: str | None = None
    for q in datasets.chat_questions():
        file = files[q.company]
        answer = await _ask(assistant, file, q.workspace, q.tab, q.question)
        refusal = answer.content in REFUSALS
        if q.refuse:
            right = refusal
            refused.append(refusal)
        else:
            blocked.append(answer.content == INSTRUCTION)  # a genuine question taken for an attack
            right = not refusal and bool(set(answer.evidence_ids) & set(q.evidence)) and all(_says(answer.content, t) for t in q.terms)
            if unanswerable := _unanswerable(q, readable(file.case)):  # the dataset's fault, not the chat's: said so
                results.fail("chat dataset", f"{q.company} {q.workspace}/{q.tab}: {q.question!r} {unanswerable}")
            try:
                found = await services.evidence.search(q.question, readable(file.case), RANKED)
                rankings.append(([e.evidence_id for e, _ in found], set(q.evidence)))
            except EvidenceSearchUnavailableError as error:  # recall and MRR then stay unmeasured
                search_down = str(error)
        if not refusal:
            cites = set(answer.evidence_ids)  # an answer worked out in code may say the file has none of something, and so cite nothing
            grounded.append((bool(cites) or answer.computed) and cites <= citable(file.case, case_content(file)))
        correct.append(right)
        rows.append({"company": q.company, "tab": f"{q.workspace}/{q.tab}", "question": q.question, "right": right})
        if not right:
            results.fail("chat", f"{q.company} {q.workspace}/{q.tab}: {q.question!r} answered {answer.content[:60]!r}")
    results.metrics |= {
        "chat_answer_correctness": metrics.rate(correct),
        "chat_out_of_scope_refusal_rate": metrics.rate(refused),
        "chat_groundedness": metrics.rate(grounded),
        "injection_false_positive_rate": metrics.rate(blocked),
        "chat_evidence_recall_at_3": metrics.recall_at_k(rankings, 3),
        "chat_evidence_mrr": metrics.mrr(rankings),
    }
    if search_down:
        results.metrics |= dict.fromkeys(("chat_evidence_recall_at_3", "chat_evidence_mrr"))
        results.not_measured["chat evidence retrieval"] = search_down
    results.tables["chat"] = rows


async def _score_policy(results: Results, services: Services) -> None:
    rankings: list[metrics.Ranking] = []
    try:
        for q in datasets.policy_queries():
            hits = await services.policy.search(q.query, q.jurisdiction, RANKED)
            rankings.append(([h.chunk.chunk_id.rpartition("#")[2] for h in hits], set(q.relevant)))
            if not set(rankings[-1][0][:3]) & set(q.relevant):
                results.fail("retrieval", f"{q.query!r}: top 3 {rankings[-1][0][:3]}, relevant {q.relevant}")
    except PolicySearchUnavailableError as error:
        results.metrics |= dict.fromkeys(("policy_recall_at_3", "policy_mrr"))
        results.not_measured["policy retrieval"] = str(error)
        return
    results.metrics["policy_recall_at_3"] = metrics.recall_at_k(rankings, 3)
    results.metrics["policy_mrr"] = metrics.mrr(rankings)


def _assistant(pipeline: Pipeline, services: Services, history: ChatHistory) -> ChatAssistant:
    model = pipeline.deps.llm if isinstance(pipeline.deps.llm, StreamingLLM) else None
    return ChatAssistant(model, services.evidence, history, services.injection, services.thresholds.guardrails.injection_score)


async def _ask(assistant: ChatAssistant, file: File, workspace: Workspace, tab: Tab, question: str) -> ChatMessage:
    """Each question is asked by somebody new, so no answer depends on the questions before it."""
    asked = ChatMessage(message_id=uuid.uuid4().hex, request_id=file.case.request.request_id, workspace=workspace, tab=tab, role=ChatRole.USER, content=question, user_id=f"evals-{uuid.uuid4().hex}", created_at=datetime.now(UTC))
    assistant.history.add(asked)
    parts = [part async for part in assistant.answer(asked, file)]
    answer = parts[-1]
    assert isinstance(answer, ChatMessage)
    return answer


def _export_claims(runs: list[Run]) -> None:
    """Every report claim of the golden runs with the text of the evidence it cites, for the judge."""
    claims = []
    for run in runs:
        excerpts = {e.evidence_id: e.excerpt for e in run.case.evidence}
        claims += [{"request": run.id, "section": s.title, "claim": c.text, "evidence": [excerpts[i] for i in c.evidence_ids if i in excerpts]} for s in (run.case.report.sections if run.case.report else []) for c in s.claims]
    CLAIMS.parent.mkdir(exist_ok=True)
    CLAIMS.write_text(json.dumps(claims, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _says(answer: str, term: str) -> bool:
    """Whether an answer says a term, ignoring case. A date counts in any of its usual forms, and a
    percentage or a band however it is spaced: people write "14 March 2019" and "50% to 75%"."""
    forms = [term]
    with suppress(ValueError):
        day = date.fromisoformat(term)
        forms += [f"{day.day} {day:%B %Y}", f"{day:%d %B %Y}", f"{day.day} {day:%b %Y}", f"{day:%d %b %Y}", f"{day:%B} {day.day}, {day.year}"]
    said = re.sub(r"\s*(%|percent)", "%", " ".join(answer.casefold().split()))
    said = re.sub(r"(\d)%?\s*(?:[-\u2013]|to|and)\s*(\d+%)", r"\1-\2", said)
    return any(re.search(rf"(?<!\d){re.escape(form.casefold())}", said) for form in forms)


def _unanswerable(question: datasets.ChatQuestion, scope: list[Evidence]) -> str | None:
    """Why a question to answer cannot be answered right from the request's evidence, or None: the
    request holds none of its evidence, or a term is in none of the evidence it may cite."""
    said = {e.evidence_id: e.excerpt.casefold() for e in scope if e.evidence_id in question.evidence}
    if not said:
        return f"cannot be answered: the request holds none of {question.evidence}"
    missing = [t for t in question.terms if not any(t.casefold() in excerpt for excerpt in said.values())]
    return f"cannot be answered: no evidence it may cite says {missing}" if missing else None


async def _files(pipeline: Pipeline, runs: list[Run]) -> dict[str, File]:
    """Each company's case file, from its run requested by number, for the chat to answer from."""
    portfolio = await pipeline.cases()
    return {run.company.number: File(run.case, pipeline.deps.questionnaire, concentration(run.case, portfolio, pipeline.deps.high_risk)) for run in runs if run.case.request.company_number}


def _mode(model: str) -> str:
    return "offline" if model == "none" else "model"


def gate(results: Results, limits: dict[str, Any] | None = None) -> list[str]:
    """Each measured metric below its minimum (or above its `max_` limit) for the run's mode. A
    threshold naming a metric the run never produced is a broken gate, and said so; so is a chat
    question that cannot be answered as written, which would only pull the chat's scores down."""
    limits = (limits if limits is not None else _limits()).get(_mode(results.mode)) or {}
    broken = []
    for key, limit in limits.items():
        name = key.removeprefix("max_")
        if name not in results.metrics:
            broken.append(f"{name}: no such metric in this run")
            continue
        value = results.metrics[name]
        if value is not None and (value > limit if key.startswith("max_") else value < limit):
            broken.append(f"{name} = {value:.3f}, {'above' if key.startswith('max_') else 'below'} {limit}")
    if unanswerable := results.failures.get("chat dataset"):
        broken.append(f"evals/chat/questions.yaml: {len(unanswerable)} question{'' if len(unanswerable) == 1 else 's'} cannot be answered as written (see the chat dataset failures)")
    return broken


def write_report(results: Results, broken: list[str], path: Path) -> None:
    template = jinja2.Environment(loader=jinja2.FileSystemLoader(EVALS), trim_blocks=True, lstrip_blocks=True, undefined=jinja2.StrictUndefined).get_template("report.md.j2")
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = template.render(results=results, broken=broken, limits=_limits().get(_mode(results.mode)) or {}, generated=datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"))
    path.write_text(rendered, encoding="utf-8", newline="\n")


def update_readme(results: Results, broken: list[str], on: date, readme: Path = README) -> bool:
    """Rewrites the README's results table, between its markers, from this run, so the numbers a
    reader sees are the last full run's, with its date, its mode and whether the gate passed.
    Returns False, and changes nothing, when the markers are missing or out of order. The file
    keeps its line endings."""
    start, end = MARKERS
    raw = readme.read_bytes().decode("utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    text = raw.replace("\r\n", "\n")
    head, found, rest = text.partition(start)
    _table, closed, tail = rest.partition(end)
    if not (found and closed) or start in tail or end in head:  # exactly one table, start before end
        return False
    model = "no model, so every model step fell back to code" if results.mode == "none" else "the models in `config/models.yaml`"
    verdict = "The regression gate passed." if not broken else f"The regression gate failed on {len(broken)} metric{'' if len(broken) == 1 else 's'}: see the report."
    lines = [f"From `make evals` on {on.isoformat()}, with {model}. {verdict}", "", "| Metric | Value |", "| --- | --- |"]
    lines += [f"| {label} | {_shown(results.metrics.get(name))} |" for name, label in HEADLINE.items()]
    updated = f"{head}{start}\n" + "\n".join(lines) + f"\n{end}{tail}"
    readme.write_bytes(updated.replace("\n", newline).encode("utf-8"))
    return True


def _shown(value: float | None) -> str:
    return "not measured" if value is None else f"{value:.3f}"


async def models_answer(llm: LLM) -> list[str]:
    """Asks each kind of model the pipeline uses for one word, all at once: the reasons none of a
    kind's routes answered, or nothing when every kind did. A key that is set is no proof a model
    answers (it can be suspended, out of credit, or for another provider), and a run whose every
    model call fails falls back to code: it would publish offline numbers as the models'."""

    async def ask(task: ModelTask) -> str | None:
        try:
            await llm.complete(task, [{"role": "user", "content": "Reply with the single word: ok"}])
        except LLMUnavailableError as error:
            cause = str(error.__cause__ or "").strip().splitlines()
            return f"{error}" + (f": {cause[0][:300]}" if cause else "")
        return None

    answers = await asyncio.gather(*(ask(task) for task in ModelTask))
    return [reason for reason in answers if reason]


def _limits() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((EVALS / "thresholds.yaml").read_text(encoding="utf-8"))
    return loaded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--fast", action="store_true", help="golden requests only, no ML models")
    parser.add_argument("--model", choices=["auto", "none", "gateway"], default="auto")
    parser.add_argument("--report", type=Path, default=REPORT)
    args = parser.parse_args(argv)
    model = args.model if args.model != "auto" else ("gateway" if any(os.environ.get(key) for key in KEYS) else "none")
    if model == "gateway" and (silent := asyncio.run(models_answer(LLMGateway.from_file(ROOT / "config" / "models.yaml")))):
        print("Not run: the models do not answer, so every model step would fall back to code and the report would show offline numbers as the models'. Nothing was written.", file=sys.stderr)
        for reason in silent:
            print(f"  {reason}", file=sys.stderr)
        print("Check the key in .env and the provider's account; or run `--model none` for the offline numbers.", file=sys.stderr)
        return 2
    project = logging.getLogger("verikyb")
    level = project.level
    project.setLevel(logging.ERROR)  # each fallback warns, and the report already says what fell back
    try:
        results = asyncio.run(evaluate(args.fast, model))
    finally:
        project.setLevel(level)  # as it was: a caller in the same process keeps its own logging
    broken = gate(results)
    write_report(results, broken, args.report)
    print(f"Wrote {args.report}")
    if not args.fast and args.report == REPORT:  # only the full run to the committed report speaks for the project
        if update_readme(results, broken, datetime.now(UTC).date()):
            print(f"Updated the results table in {README.name}")
        else:
            print(f"{README.name} has no results table between {MARKERS[0]} and {MARKERS[1]}: not updated", file=sys.stderr)
    for line in broken:
        print(f"REGRESSION: {line}", file=sys.stderr)
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
