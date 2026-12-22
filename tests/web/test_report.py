"""The report as a page and as a PDF, from one view model, on every exported case file: the two
show the same content, and both say whether a decision has been submitted, with no watermark."""

import html
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pymupdf
import pytest
from flask import Flask, render_template

from verikyb.case import CaseState, CaseView
from verikyb.config import load_questionnaire
from verikyb.models import Claim, Evidence, KYBRequest, Report, ReportSection, RequestStatus, RiskFlag, RiskLevel, Source
from verikyb.reports.pdf import TITLE, report_pdf
from verikyb.reports.render import MISSING_RECORD, ReportView, report_view
from verikyb.rules.risk_rules import RULES
from verikyb.settings import Settings
from verikyb.web.app import create_app
from verikyb.wording import EVIDENCE

from .export_cases import CASES, SCENARIOS, ExportedCase

QUESTIONNAIRE = load_questionnaire(Path(__file__).resolve().parents[2] / "config")
WRITTEN = sorted(name for name in SCENARIOS if ExportedCase.model_validate_json((CASES / f"{name}.json").read_text(encoding="utf-8")).detail.case.report)
NOW = datetime(2026, 12, 17, 9, 30, tzinfo=UTC)


@pytest.fixture(scope="module")
def app() -> Flask:
    return create_app(Settings())


def _view(name: str) -> ReportView:
    exported = ExportedCase.model_validate_json((CASES / f"{name}.json").read_text(encoding="utf-8"))
    return report_view(exported.detail, QUESTIONNAIRE)


def _page(app: Flask, view: ReportView) -> str:
    with app.test_request_context():
        return render_template("reports/report.html", report=view)


def _page_text(page: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", page))


def _pdf_pages(view: ReportView) -> list[str]:
    with pymupdf.open(stream=report_pdf(view), filetype="pdf") as document:
        return [page.get_text() for page in document]


def _slanted_or_huge(view: ReportView) -> list[str]:
    """Any text that is not level or is bigger than the title: what a watermark is."""
    with pymupdf.open(stream=report_pdf(view), filetype="pdf") as document:
        lines = [line for page in document for block in page.get_text("dict")["blocks"] for line in block.get("lines", [])]
    return [span["text"] for line in lines for span in line["spans"] if tuple(line["dir"]) != (1.0, 0.0) or span["size"] > TITLE.fontSize]


def _squeezed(text: str) -> str:
    """Without whitespace and case: the PDF wraps lines, and breaks long IDs, where the page does not."""
    return re.sub(r"\s+", "", text).casefold()


def _texts(value: Any) -> list[str]:
    """Every text the view holds, however deep."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [t for item in value.values() for t in _texts(item)]
    if isinstance(value, list):
        return [t for item in value for t in _texts(item)]
    return []


def _case(**changes: Any) -> CaseView:
    request = KYBRequest(request_id="KYB-01", customer_name="Ardent Freight Services Ltd", jurisdiction="GB", created_by="analyst-1", created_at=NOW, status=RequestStatus.READY_FOR_REVIEW)
    claims = changes.pop("claims", [Claim(text="Registered in England.", evidence_ids=["companies_house:99000103:profile"])])
    evidence = [Evidence(evidence_id="companies_house:99000103:profile", request_id="KYB-01", source=Source.COMPANIES_HOUSE, locator="/company/99000103", excerpt="ARDENT FREIGHT SERVICES LTD, active", retrieved_at=NOW)]
    report = Report(request_id="KYB-01", version=1, generated_at=NOW, summary=changes.pop("summary", "A freight forwarder."), sections=[ReportSection(title="Identity", claims=claims)], is_draft=changes.pop("is_draft", True))
    return CaseView(case=CaseState(request=request, report=report, evidence=evidence, **changes), waiting_for=None)


@pytest.mark.parametrize("name", WRITTEN)
def test_the_pdf_and_the_page_show_the_same_content(app: Flask, name: str) -> None:
    view = _view(name)
    page, pdf = _squeezed(_page_text(_page(app, view))), _squeezed("".join(_pdf_pages(view)))

    texts = [t for t in _texts(view.model_dump(exclude={"not_written"})) if t.strip()]
    assert texts
    assert [t for t in texts if _squeezed(t) not in page] == []
    assert [t for t in texts if _squeezed(t) not in pdf] == []


@pytest.mark.parametrize("name", WRITTEN)
def test_no_page_is_watermarked_and_every_one_says_whether_a_decision_is_submitted(app: Flask, name: str) -> None:
    view = _view(name)
    submitted = view.state.startswith("Submitted")

    assert view.is_draft != submitted
    assert view.filename.endswith("-draft.pdf") == view.is_draft
    page, pages = _page(app, view), _pdf_pages(view)
    assert _slanted_or_huge(view) == []
    assert "DRAFT" not in "".join([page, *pages])
    assert "watermark" not in page
    assert [bool(re.search(r"\|\s+Awaiting a decision\s+\|", text)) for text in pages] == [view.is_draft] * len(pages)  # in the footer
    assert [bool(re.search(r"\|\s+Submitted\s+\|", text)) for text in pages] == [submitted] * len(pages)


def test_some_scenario_is_submitted_and_some_is_not() -> None:
    assert {_view(name).is_draft for name in WRITTEN} == {True, False}


def test_a_report_marked_final_is_still_a_draft_until_the_request_is_submitted() -> None:
    view = report_view(_case(is_draft=False), QUESTIONNAIRE)  # the request waits for review

    assert view.is_draft
    assert view.state == "Awaiting a decision: this report is not final yet."


def test_text_from_documents_and_models_is_printed_never_read_as_markup(app: Flask) -> None:
    hostile = 'Revenue <b>doubled</b> & <font size="40">grew</font> <script>alert(1)</script>'
    view = report_view(_case(summary=hostile), QUESTIONNAIRE)

    [first, *_] = _pdf_pages(view)
    assert "Revenue <b>doubled</b> & <font" in first
    assert "<script>" not in _page(app, view)
    assert "&lt;script&gt;" in _page(app, view)


def test_a_character_the_pdf_font_lacks_is_marked_and_explained_never_swapped() -> None:
    view = report_view(_case(summary="Ōsaka (大阪) branch"), QUESTIONNAIRE)

    text = "".join(_pdf_pages(view))

    assert "Osaka (??) branch" in text
    assert "Characters this PDF cannot show are printed as ?" in text


def test_an_amount_in_rupees_is_whole_in_the_pdf() -> None:
    view = report_view(_case(summary="Its accounts show revenue of ₹4.2 million and net income of -₹98,000."), QUESTIONNAIRE)

    text = " ".join("".join(_pdf_pages(view)).split())

    assert "revenue of INR 4.2 million and net income of -INR 98,000." in text
    assert "cannot show" not in text


def test_the_report_names_its_sources_and_lists_the_worst_flags_first(app: Flask) -> None:
    view = _view("quillon_sent_back")
    page, pdf = _page_text(_page(app, view)), " ".join("\n".join(_pdf_pages(view)).split())

    assert [flag.severity for flag in view.flags] == ["high", "medium"]  # the rules raised them the other way round
    assert "Auto filled, from Companies House, confidence 1.00" in page
    assert "Auto filled, from Companies House, confidence 1.00" in pdf
    assert {line.source for line in view.evidence} <= {*EVIDENCE.values(), "none"}


def test_a_rule_s_name_is_never_cut_in_the_middle_of_a_word() -> None:
    flags = [RiskFlag(flag_id=f"F{n}", rule_id=rule.rule_id, category=rule.category, severity=RiskLevel.LOW, title="A flag", evidence_ids=["companies_house:99000103:profile"], policy_citations=[rule.policy_rule]) for n, rule in enumerate(RULES)]

    lines = "\n".join(_pdf_pages(report_view(_case(flags=flags), QUESTIONNAIRE))).splitlines()

    assert [half for rule in RULES for half in (f"{rule.rule_id.split('.')[0]}.", rule.rule_id.split(".")[1]) if half not in {line.strip() for line in lines}] == []


def test_every_citation_is_listed_also_one_with_no_record_behind_it() -> None:
    claims = [Claim(text="Profitable.", evidence_ids=["ch_accounts:99000103:2025"]), Claim(text="Registered.", evidence_ids=["companies_house:99000103:profile"])]
    view = report_view(_case(claims=claims), QUESTIONNAIRE)

    assert [(e.evidence_id, e.excerpt) for e in view.evidence] == [("ch_accounts:99000103:2025", MISSING_RECORD), ("companies_house:99000103:profile", "ARDENT FREIGHT SERVICES LTD, active")]
    assert MISSING_RECORD in "".join(_pdf_pages(view))


def test_a_long_report_flows_over_pages_without_failing() -> None:
    claims = [Claim(text=f"Claim {n}: " + "word " * 300, evidence_ids=["companies_house:99000103:profile"]) for n in range(40)]
    claims.append(Claim(text="x" * 3000, evidence_ids=["companies_house:99000103:profile"]))  # one unbreakable word

    pages = _pdf_pages(report_view(_case(claims=claims), QUESTIONNAIRE))

    assert len(pages) > 5
    assert all("KYB-01" in page and f"Page {n}" in page for n, page in enumerate(pages, start=1))


def test_there_is_no_pdf_before_the_report_is_written(app: Flask) -> None:
    view = report_view(CaseView(case=_case().case.model_copy(update={"report": None}), waiting_for=None), QUESTIONNAIRE)

    assert (view.written, view.not_written) == (False, "The agents have not written the report yet.")
    assert "<article" not in _page(app, view)
    with pytest.raises(ValueError, match="KYB-01 has no report to print yet"):
        report_pdf(view)
