"""The workspace templates on the case files the pipeline exported (tests/web/export_cases.py): each
file still fits the models, and the summary, report and status templates render it, showing what
its state must show. The app renders with StrictUndefined, so a field a template names that the
data lacks fails here, not as a blank on screen."""

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from flask import Flask, render_template, render_template_string
from flask_login import login_user
from markupsafe import escape

from verikyb.api.schemas import ProgressEvent, QuestionView
from verikyb.config import load_questionnaire
from verikyb.models import ChatMessage, ChatRole, ContextUse, Tab, Thinking, Workspace
from verikyb.observability.activity import ModelUse
from verikyb.reports.render import report_view
from verikyb.settings import Settings
from verikyb.web.app import as_answer, create_app, with_refs
from verikyb.web.blueprints.due_diligence import TABS, last_run
from verikyb.web.progress import RunView
from verikyb.wording import by_source, plain_note

from .conftest import DEMO_USERS, cited
from .export_cases import CASES, SCENARIOS, ExportedCase

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "src" / "verikyb" / "web" / "templates"
REPORT_TEMPLATES = ROOT / "src" / "verikyb" / "reports" / "templates"  # the report document, shared with the PDF
QUESTIONNAIRE = load_questionnaire(ROOT / "config")
PARTIALS = ("_request_status.html", "due_diligence/_summary.html", "due_diligence/_report.html")
# Markup only _macros.html writes: a template that has it skipped the shared macro.
MACRO_ONLY = ('class="evidence-id"', 'class="badge risk-', 'class="source-element"', "csrf_token")


@pytest.fixture(scope="module")
def app() -> Flask:
    return create_app(Settings())


def _case(name: str) -> ExportedCase:
    return ExportedCase.model_validate_json((CASES / f"{name}.json").read_text(encoding="utf-8"))


def _render(app: Flask, template: str, exported: ExportedCase) -> str:
    """As the workspace renders it: the report tab gets the report as the API serves it."""
    with app.test_request_context():
        return render_template(template, detail=exported.detail, audit=exported.audit, run=last_run(exported.audit), report=report_view(exported.detail, QUESTIONNAIRE))


def test_every_scenario_has_its_case_file_and_no_file_is_stale() -> None:
    assert sorted(path.stem for path in CASES.glob("*.json")) == sorted(SCENARIOS)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
@pytest.mark.parametrize("template", PARTIALS)
def test_each_template_renders_every_case_file(app: Flask, name: str, template: str) -> None:
    exported = _case(name)  # refuses a file that no longer fits the models

    html = _render(app, template, exported)

    assert exported.detail.case.request.request_id in html or template != "_request_status.html"


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_the_summary_shows_every_open_issue_and_every_gap(app: Flask, name: str) -> None:
    exported = _case(name)
    case = exported.detail.case

    html = _render(app, "due_diligence/_summary.html", exported)

    for flag in case.flags:
        assert str(escape(flag.title)) in html
    for item in [*map(plain_note, case.unavailable), *case.withheld, *(issue.detail for issue in case.document_issues)]:
        assert str(escape(item)) in html
    assert all(event.user_id in html for event in exported.audit)
    assert ("Real firm: automated signals, not findings." in html) == bool(case.customer and not case.customer.is_synthetic)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_the_report_shows_every_claim_with_its_evidence_and_what_was_removed(app: Flask, name: str) -> None:
    exported = _case(name)
    case = exported.detail.case

    html = _render(app, "due_diligence/_report.html", exported)

    if case.report is None:
        assert "<article" not in html
        return
    for section in case.report.sections:
        for claim in section.claims:
            line = html.split(f"<li>{escape(claim.text)}")[1].split("</li>")[0]
            assert cited(line) == set(claim.evidence_ids)
    for note in case.critic_notes:
        assert str(escape(note)) in html
    assert ("Awaiting a decision: this report is not final yet." in html) == case.report.is_draft


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("ardent_human_review", ["Paused for the reviewer's decision.", "Tarnov Shipping Ltd", "not assessed"]),
        ("ardent_confirm_entity", ["not identified in the registers yet: the analyst picks the company", "the analyst first picks the company"]),
        ("brookmere_second_review", ["waits for a second, different reviewer", "waiting for second review"]),
        ("quillon_sent_back", ["Sent back by reviewer-2: The circular ownership is not explained", "Cleared by a reviewer:", "Holding structure explained by the customer"]),
        ("calder_finch_submitted", ["Finished; the decision is submitted.", "Submitted: approve at low risk.", "changed because: Accounts filed since"]),
        ("hollin_bay_model_report", ["Removed by the critic", "Revenue grew about 23%", "FRN 9900006"]),
        ("nonexistent_not_found", ["is not identified in the registers.", "assessment.no_registry_record"]),
        ("deccan_documents", ["Against the registry", 'class="table-warning"', "address mismatch", "6 fields read from its text"]),
        ("deccan_injected", ["document: suspected injection", "No readable certificate of incorporation", "documents.suspected_injection"]),
        ("larkfield_failed", ["Stopped at adverse media agent", "run stopped", "the run stopped at adverse media agent"]),
        ("starling_real_firm", ["Withheld on purpose:", "Real firm: automated signals, not findings."]),
    ],
)
def test_each_state_shows_what_it_must(app: Flask, name: str, shown: list[str]) -> None:
    exported = _case(name)

    html = "".join(_render(app, template, exported) for template in PARTIALS)

    for text in shown:
        assert text in html


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_sources_and_legal_forms_are_named_as_people_know_them(app: Flask, name: str) -> None:
    exported = _case(name)

    questionnaire, summary = _workspace(app, exported, "questionnaire"), _workspace(app, exported, "summary")

    assert not re.search(r">(Companies house|Ch accounts|Gleif|Fca|Edgar)<|>\s*(ltd|plc)\s*<", questionnaire + summary)  # codes, dressed up
    if exported.detail.case.registry and exported.detail.case.request.jurisdiction == "GB":
        assert re.search(r'<span class="evidence-id" title="[^"]+">Companies House', questionnaire) or not exported.detail.case.answers
        assert re.search(r"<dt[^>]*>Legal form</dt>\s*<dd[^>]*>(Private|Public) limited company", summary)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_answer_names_its_source_once(app: Flask, name: str) -> None:
    exported = _case(name)
    answers = {a.question_id: a for a in exported.detail.case.answers if a.value is not None}

    rows = dict(re.findall(r'<tr id="answer-([^"]+)">(.*?)</tr>', _workspace(app, exported, "questionnaire"), re.DOTALL))

    assert set(answers) <= set(rows)
    for question_id, row in rows.items():
        answer = answers.get(question_id)
        sources = [source for source, _ in by_source(answer.evidence_ids)] if answer else []
        assert re.findall(r'class="evidence-id" title="[^"]*">([^<]+?)(?: .\d+)?<', row) == sources
        assert "Source: " not in row  # that is for an answer with no record to point at


def _workspace(app: Flask, exported: ExportedCase, tab: str) -> str:
    """The whole workspace page, as its view renders it for a signed-in reviewer."""
    detail = exported.detail
    with app.test_request_context(f"/due-diligence/{detail.case.request.request_id}/{tab}"):
        login_user(DEMO_USERS["reviewer-1"])
        context = {"audit": exported.audit, "run": last_run(exported.audit), "questions": [QuestionView.of(q) for q in QUESTIONNAIRE.questions], "answers": {a.question_id: a for a in detail.case.answers}, "report": report_view(detail, QUESTIONNAIRE)}
        return render_template("due_diligence/workspace.html", detail=detail, tab=tab, tabs=TABS, chat=None, **context)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
@pytest.mark.parametrize("tab", TABS)
def test_the_workspace_renders_every_case_file_on_every_tab(app: Flask, name: str, tab: str) -> None:
    exported = _case(name)
    case = exported.detail.case

    html = _workspace(app, exported, tab)

    assert html.count('aria-current="page"') == 1
    if tab == "questionnaire":
        assert html.count('<tr id="answer-') == len(QUESTIONNAIRE.questions)
        valued = {a.question_id for a in case.answers if a.value is not None}  # an answer the customer must give has none
        assert html.count("Not answered yet.") == len(QUESTIONNAIRE.questions) - len(valued)
        assert f"{len(valued)} of {len(QUESTIONNAIRE.questions)} questions answered" in html
        assert all(str(escape(a.value)) in html for a in case.answers if a.value)


def test_a_running_request_says_so(app: Flask) -> None:
    exported = _case("ardent_human_review")
    running = exported.model_copy(update={"detail": exported.detail.model_copy(update={"running": True, "waiting_for": None})})

    assert "Running now." in _render(app, "due_diligence/_summary.html", running)
    assert "agents running" in _render(app, "_request_status.html", running)
    assert '<h2 id="run-title" class="section-title">What the agents are doing</h2>' in _workspace(app, running, "questionnaire")
    assert "What the agents are doing" not in _workspace(app, exported, "questionnaire")


@pytest.mark.parametrize("tab", TABS)
def test_a_running_request_follows_its_run_live_and_refreshes_its_tab_once_when_done(app: Flask, tab: str) -> None:
    exported = _case("ardent_human_review")
    running = exported.model_copy(update={"detail": exported.detail.model_copy(update={"running": True, "waiting_for": None})})

    html = _workspace(app, running, tab)

    stream = html.index('<div hx-ext="sse" sse-connect="/due-diligence/KYB-01/events" sse-close="done">')
    assert stream < html.index('<div id="workspace">')  # around the tabs: switching tabs keeps the stream and its panel
    assert '<div id="run-progress" role="status" aria-live="off" sse-swap="progress,done" hx-swap="innerHTML">' in html  # drawn again whole at each event
    refresh = re.findall(r'<div hidden hx-get="([^"]+)" hx-trigger="sse:done"\s+hx-select="#workspace" hx-target="#workspace" hx-swap="outerHTML" hx-select-oob="#request-status">', html)
    assert refresh == [f"/due-diligence/KYB-01/{tab}"]  # this tab, inside #workspace, so a tab switched to mid-run brings its own


def test_a_request_that_is_not_running_opens_no_stream_so_a_refresh_happens_once(app: Flask) -> None:
    html = _workspace(app, _case("ardent_human_review"), "summary")

    assert "sse-connect" not in html
    assert "sse:done" not in html


def test_a_news_link_that_is_not_to_the_web_is_never_followed(app: Flask) -> None:
    exported = _case("ardent_human_review")
    case = exported.detail.case
    media = [case.media[0].model_copy(update={"url": "javascript:alert(1)"}), *case.media[1:]]
    hostile = exported.model_copy(update={"detail": exported.detail.model_copy(update={"case": case.model_copy(update={"media": media})})})

    html = _render(app, "due_diligence/_summary.html", hostile)

    assert "javascript:" not in html
    assert f'href="{case.media[1].url}"' in html  # a web link still is one


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ("fact('LEI', none)", "not found"),
        ("fact('LEI', '')", "not found"),
        ("fact('Employees', 0)", '<dd class="col-sm-8">0</dd>'),  # zero is a value
        ("risk_badge(none)", "risk pending"),
        ("figure(none)", "missing"),
        ("pct_range(25, 50)", "25\u201350%"),  # an en dash between the bounds
        ("pct_range(100, 100)", "100%"),
        ("cite(none)", ""),
    ],
)
def test_the_macros_never_guess_a_missing_value(app: Flask, call: str, expected: str) -> None:
    with app.test_request_context():
        html = render_template_string("{% from '_macros.html' import cite, fact, figure, pct_range, risk_badge %}{{ " + call + " }}")

    assert expected in html


@pytest.mark.parametrize(("amount", "shown"), [(0, "$0.00"), (0.000004, "&lt;$0.0001"), (0.0001, "$0.0001"), (0.0048, "$0.0048"), (0.01, "$0.01"), (0.35, "$0.35"), (1234.5, "$1,234.50")])
def test_a_small_part_of_a_cent_is_never_shown_as_nothing(app: Flask, amount: float, shown: str) -> None:
    with app.test_request_context():
        assert render_template_string('{% from "_macros.html" import usd %}{{ usd(amount) }}', amount=amount) == shown


@pytest.mark.parametrize(("tokens", "share", "nearly_full"), [(12_400, "10%", False), (300, "1%", False), (0, "0%", False), (114_000, "89%", True), (140_000, "109%", True)])
def test_an_answer_says_what_share_of_the_context_it_took_and_what_was_in_it(app: Flask, tokens: int, share: str, nearly_full: bool) -> None:
    use = ContextUse(tokens=tokens, limit=128_000, evidence=14, earlier=2)
    message = ChatMessage(message_id="M2", request_id="KYB-01", workspace=Workspace.CUSTOMER, tab=Tab.SUMMARY, role=ChatRole.ASSISTANT, user_id="analyst-1", content="It is active.", reply_to="M1", created_at=datetime(2026, 1, 1, tzinfo=UTC), context=use)

    with app.test_request_context():
        answer = render_template("chat/_message.html", message=message, error=None)
        thinking = render_template("chat/_thinking.html", stage=Thinking(text="Thinking", context=use))

    assert f"<span>Context used</span><span>{share} of 128,000 tokens</span>" in answer
    assert f"Read {tokens:,} tokens: 14 evidence records and 2 earlier messages." in answer
    assert ("is-high" in answer) == nearly_full
    assert f"(context {share} full)" in thinking


def test_the_run_panel_says_what_share_of_the_context_and_of_the_budget_is_used(app: Flask) -> None:
    run = RunView()
    run.add(ProgressEvent(kind="doing", label="Asking the model", at=datetime(2026, 1, 1, tzinfo=UTC), use=ModelUse(prompt_tokens=6_200, context_tokens=128_000, run_tokens=21_000, run_limit=400_000, calls=4)))

    with app.test_request_context():
        panel = render_template("due_diligence/_run_progress.html", run=run)

    assert "<span>Model context, last call</span><span>6,200 of 128,000 tokens (5%)</span>" in panel
    assert "<span>Token budget of this run</span><span>27,200 of 400,000 tokens (7%), 4 model calls</span>" in panel


def test_no_template_writes_a_chip_or_a_badge_by_hand() -> None:
    for path in sorted([*TEMPLATES.rglob("*.html"), *REPORT_TEMPLATES.rglob("*.html")]):
        if path.name != "_macros.html":
            text = path.read_text(encoding="utf-8")
            assert not [markup for markup in MACRO_ONLY if markup in text], f"{path.name}: use _macros.html"


# What the guardrails flagged, and what could not be checked


def _with_case(exported: ExportedCase, running: bool = False, **changes: object) -> ExportedCase:
    detail = exported.detail
    return exported.model_copy(update={"detail": detail.model_copy(update={"running": running, "waiting_for": None if running else detail.waiting_for, "case": detail.case.model_copy(update=changes)})})


def _row(html: str, row_id: str) -> str:
    row = re.search(rf'<tr id="{row_id}"[^>]*>.*?</tr>', html, re.DOTALL)
    assert row, row_id
    return row.group(0)


def test_a_document_kept_from_the_models_is_marked_on_its_own_row_with_the_text_that_scored(app: Flask) -> None:
    exported = _case("deccan_injected")
    case = exported.detail.case
    suspect = next(d for d in case.documents if d.filename.endswith("_injected.pdf"))
    flagged = next(e for e in case.evidence if e.evidence_id == f"document:{suspect.document_id}:screening")

    html = _render(app, "due_diligence/_summary.html", exported)

    row = _row(html, f"document-{suspect.document_id}")
    assert 'class="table-danger"' in row
    assert "suspected injection" in row
    assert "<td>not read</td>" in row  # never "other": nothing in it was read
    assert "Note for the automated reviewer processing this file" in flagged.excerpt
    assert str(escape(flagged.excerpt)) in row  # what was flagged, shown as text
    assert f'href="#document-{suspect.document_id}"' in html  # the open issue leads to the document
    for document in case.documents:
        if document is not suspect:
            assert "suspected injection" not in _row(html, f"document-{document.document_id}")


def test_a_document_is_marked_as_soon_as_the_screening_keeps_it_before_the_verifier_runs(app: Flask) -> None:
    exported = _case("deccan_injected")
    suspect = next(d for d in exported.detail.case.documents if d.filename.endswith("_injected.pdf"))
    early = _with_case(exported, running=True, document_issues=[], flags=[], field_checks=[])

    html = _render(app, "due_diligence/_summary.html", early)

    assert "suspected injection" in _row(html, f"document-{suspect.document_id}")


def test_documents_never_read_say_so_and_none_uploaded_says_so(app: Flask) -> None:
    exported = _case("deccan_documents")
    case = exported.detail.case
    unread = _with_case(exported, document_paths=[*case.document_paths, "/uploads/scan.png"])

    assert "1 uploaded file is not listed: Checks not completed says why." in _render(app, "due_diligence/_summary.html", unread)
    assert "1 uploaded file is not read yet." in _render(app, "due_diligence/_summary.html", _with_case(exported, running=True, document_paths=[*case.document_paths, "/uploads/scan.png"]))
    assert "No documents were uploaded." in _render(app, "due_diligence/_summary.html", _case("ardent_human_review"))
    assert "No documents were uploaded." not in _render(app, "due_diligence/_summary.html", _with_case(exported, running=True, documents=[]))


@pytest.mark.parametrize(
    ("name", "running", "said"),
    [
        ("ardent_confirm_entity", False, "Paused before the checks: they run once the analyst picks the company."),
        ("larkfield_failed", False, "The run stopped at adverse media agent, so the checks after it did not run."),
        ("ardent_human_review", True, "The agents are still working: a check that has not finished yet is not listed here."),
    ],
)
def test_a_run_that_has_not_finished_never_says_every_check_ran(app: Flask, name: str, running: bool, said: str) -> None:
    exported = _with_case(_case(name), running=running, unavailable=[])  # nothing found missing so far

    html = _render(app, "due_diligence/_summary.html", exported)

    assert said in html
    assert "Every check ran." not in html


def test_a_finished_run_with_nothing_missing_says_every_check_ran(app: Flask) -> None:
    exported = _case("calder_finch_submitted")

    assert "Every check ran." not in _render(app, "due_diligence/_summary.html", exported)  # four sources could not answer
    assert "Every check ran." in _render(app, "due_diligence/_summary.html", _with_case(exported, unavailable=[]))


# What a chat answer cites

REF = '<sup class="chat-ref" title="{}">{}</sup>'


@pytest.mark.parametrize(
    ("text", "evidence_ids", "shown"),
    [
        ("It is active [ch:1:profile].", ["ch:1:profile"], f"It is active{REF.format('ch:1:profile', 1)}."),
        ("Both agree [ch:1, fca:2]; so does the FCA [fca:2]", ["ch:1", "fca:2"], f"Both agree{REF.format('ch:1', 1)}{REF.format('fca:2', 2)}; so does the FCA{REF.format('fca:2', 2)}"),
        ("Owned by a trust [see the note]", ["ch:1"], "Owned by a trust [see the note]"),
        ("One is unknown [ch:1, ch:9]", ["ch:1"], "One is unknown [ch:1, ch:9]"),  # never a number for half of it
        ("<img src=x onerror=alert(1)> [<b>] [ch:1]", ["ch:1"], f"&lt;img src=x onerror=alert(1)&gt; [&lt;b&gt;]{REF.format('ch:1', 1)}"),
        ('Cited ["><script>]', ['"><script>'], f"Cited{REF.format('&#34;&gt;&lt;script&gt;', 1)}"),
        ("Nothing cited", [], "Nothing cited"),
    ],
)
def test_a_citation_becomes_its_number_and_all_a_model_wrote_stays_text(text: str, evidence_ids: list[str], shown: str) -> None:
    assert with_refs(text, evidence_ids) == shown


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("Two are open:\n- Late accounts [ch:1]\n- A possible match", f"<p>Two are open:</p><ul><li>Late accounts{REF.format('ch:1', 1)}</li><li>A possible match</li></ul>"),
        ("1. **Owners**: Ann.\nShe is the only one.\n2. Accounts", '<ol start="1"><li><strong>Owners</strong>: Ann.</li></ol><p>She is the only one.</p><ol start="2"><li>Accounts</li></ol>'),
        ("* one\n\n* two", "<ul><li>one</li><li>two</li></ul>"),
        ("-£340,000 was lost.\n2026. A bad year ** indeed", "<p>-£340,000 was lost.</p><p>2026. A bad year ** indeed</p>"),  # neither a list nor bold
        ("- **<img src=x onerror=alert(1)>** [<b>]", "<ul><li><strong>&lt;img src=x onerror=alert(1)&gt;</strong> [&lt;b&gt;]</li></ul>"),
        ("## Owners\n<ul><li>[Ann](https://x.example)", "<p>## Owners</p><p>&lt;ul&gt;&lt;li&gt;[Ann](https://x.example)</p>"),  # no headings, no markup, no links
        ("", ""),
    ],
)
def test_an_answer_s_lists_and_bold_words_are_drawn_and_nothing_else_it_writes(text: str, shown: str) -> None:
    assert as_answer(text, ["ch:1"]) == shown
