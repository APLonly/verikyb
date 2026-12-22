"""What the case file says, in sentences for people: no error, no address and no code ever reaches the
summary, the list of checks not completed, or the PDF."""

import re
from decimal import Decimal

import pytest

from verikyb.case import CaseState
from verikyb.graph.ownership import Holding
from verikyb.models import FlagStatus, ScreeningList, Source
from verikyb.rules.risk_rules import INTERNAL_POLICY
from verikyb.wording import EVIDENCE, LISTS, WITHOUT_MODEL, by_source, case_summary, legal_form, money, percent, plain_note, policy_section, registry_status, share_held

from ..web.export_cases import CASES, SCENARIOS, ExportedCase

# What a reader must never meet: an exception's name, a web address, a status code, a model's task.
FOR_MACHINES = re.compile(r"\w+Error\b|https?://|\bgdelt\b|\banswered \d{3}\b|\b(reasoning|extraction|vision) model\b|Error executing tool|\b[a-z]+_[a-z]+\b|\bNone\b|[{}]")
NEWS_URL = "https://api.gdeltproject.org/api/v2/doc/doc?query=%22Asef+Rafique+Mughal%22&mode=artlist&format=json&maxrecords=75&sort=datedesc"


def _case(name: str) -> CaseState:
    return ExportedCase.model_validate_json((CASES / f"{name}.json").read_text(encoding="utf-8")).detail.case


@pytest.mark.parametrize(
    ("note", "said"),
    [
        # As they stood in the summary of a real request, EXL LTD's.
        ("screening adjudication: no reasoning model answered (APIError); candidates left for review", "Possible sanctions matches: the AI model was not available, so a person needs to review them."),
        ("news for EXL LTD: gdelt answered 429", "News about EXL LTD: the news service was too busy to answer."),
        (f"news for Asef Rafique Mughal: {NEWS_URL}: RemoteProtocolError('Server disconnected without sending a response.')", "News about Asef Rafique Mughal: the news service could not be reached."),
        ("nature of business: no extraction model answered (APIError)", "Nature of business: the AI model was not available."),
        # As the gateway says it now, with the reason.
        ("nature of business: no extraction model answered: the model provider refused the API key (API key is suspended)", "Nature of business: the AI model was not available."),
        ("adverse media assessment: no reasoning model answered; articles left unassessed", "News headlines: the AI model was not available, so a person needs to read them."),
        ("report writer: no reasoning model call: the run's budget of 200,000 tokens is spent; report assembled from the facts", "Report: the run's budget was spent, so it was written from the facts alone."),
        ("report writer: no reasoning model call: a call of about 3,000 tokens would pass the run's budget of 5,000 tokens (2,000 left); report assembled from the facts", "Report: the run's budget was spent, so it was written from the facts alone."),
        ("policy search: policy search unavailable (OperationalError: connection refused); flags cite the internal policy only", "Policy guidance: the policy search was not available, so flags cite the internal policy only."),
        # Other sources, other failures, as the tools report them.
        ("officers: Error executing tool get_officers: companies_house answered 401", "Officers: Companies House refused the request."),
        ("officers: get_officers not called: the run's budget of 60 tool calls is spent", "Officers: the run's budget was spent."),
        ("GLEIF: Error executing tool gleif_parents: gleif answered 503", "Parent companies: GLEIF had a problem (error 503)."),
        ("FCA register: Error executing tool search_fca_firm: no recorded response for https://register.fca.org.uk/services/V0.1/Search?q=STARLING", "FCA registration: the demo has no recorded answer from the FCA register."),
        ("news for Asha Rao: https://api.gdeltproject.org/api: ReadTimeout('')", "News about Asha Rao: the news service did not answer in time."),
        ("registry: Registry lookup for 'X Ltd' failed: Error executing tool lookup_company: https://api.company-information.service.gov.uk/company/1: ConnectError('refused')", "Company register: Companies House could not be reached."),
        ("screening of Asha Rao: Error executing tool screen_name: OSError(22)", "Screening of Asha Rao: the sanctions lists could not be reached."),
        ("officers: Error executing tool get_officers: something odd; and more", "Officers: the source could not be reached."),
        # Whose owners could not be followed is kept, as there may be several.
        ("ownership: owners of ACME Holdings Ltd: owners unavailable (Error executing tool get_psc: companies_house answered 500)", "Owners of ACME Holdings Ltd: Companies House had a problem (error 500)."),
        ("ownership: owners of ACME Holdings Ltd: no registration number disclosed", "Owners of ACME Holdings Ltd: no registration number disclosed."),
        # Documents.
        ("document cert.pdf: cannot be read (a damaged PDF (PdfReadError: Stream has ended (offset 3)))", "Document cert.pdf: it is a damaged PDF, so it was not read."),
        ("document cert.pdf: cannot be read (not a PDF, PNG or JPEG file)", "Document cert.pdf: it is not a PDF, PNG or JPEG file, so it was not read."),
        ("document cert.pdf: not read (no vision model answered (APIError) and OCR found no text)", "Document cert.pdf: the AI model was not available."),
        ("document cert.pdf: the injection classifier could not be loaded (OSError: [Errno 2] no file (model.onnx))", "Document cert.pdf: the check for hidden instructions could not be run."),
        # Already in words: left as they are, as a sentence.
        ("document cert.pdf: page 3 could not be read", "Document cert.pdf: page 3 could not be read."),
        ("UK financials: no machine-readable accounts filed (paper or PDF only, or none yet)", "UK accounts: no machine-readable accounts filed (paper or PDF only, or none yet)."),
        ("sanctions lists not searched (not downloaded): ofac_sdn, un_consolidated, opensanctions_sanctions", "Sanctions lists not searched (not downloaded): OFAC SDN, UN Consolidated, OpenSanctions."),
        ("No company in the registry matches 'X Ltd'", "No company in the registry matches 'X Ltd'."),
    ],
)
def test_a_check_that_could_not_be_made_is_said_in_plain_words(note: str, said: str) -> None:
    assert plain_note(note) == said
    assert not FOR_MACHINES.search(plain_note(note))


def test_a_name_in_a_note_is_kept_as_it_is_written() -> None:
    assert plain_note("news for O'Brien & Sons (Holdings) Ltd: gdelt answered 429") == "News about O'Brien & Sons (Holdings) Ltd: the news service was too busy to answer."


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_summary_is_sentences_for_people(name: str) -> None:
    case = _case(name)

    summary = case_summary(case)

    assert summary.startswith(case.registry.name if case.registry else case.request.customer_name)
    assert summary.endswith(".")
    assert ".." not in summary
    assert "  " not in summary
    assert not FOR_MACHINES.search(summary)
    assert WITHOUT_MODEL not in summary


def test_the_summary_says_who_what_and_where_to_look_first() -> None:
    summary = case_summary(_case("calder_finch_submitted"))

    assert summary.startswith("Calder & Finch Payments Ltd (number 99000105) is a private limited company, incorporated on ")
    assert "Its registry status is active." in summary
    assert "The rules suggest a " in summary
    assert "First to look at: " in summary
    assert "It is owned by " in summary


def test_an_indian_company_is_described_as_well_as_a_british_one() -> None:
    """Its registry gives the legal form and the status in words, with capitals."""
    summary = case_summary(_case("deccan_documents"))

    assert summary.startswith("Deccan Polymer Works Private Limited (number U22209MH2017PTC990110) is a private limited company, incorporated on 15 February 2017. Its registry status is active.")
    assert "First to look at: Certificate of incorporation, registered office: the document says " in summary


def test_the_summary_counts_only_open_flags_and_the_checks_not_completed() -> None:
    case = _case("quillon_sent_back")  # one flag cleared
    still_open = [flag for flag in case.flags if flag.status is FlagStatus.OPEN]
    assert len(still_open) < len(case.flags)

    one = case_summary(case.model_copy(update={"unavailable": ["news for X: gdelt answered 429"]}))
    three = case_summary(case.model_copy(update={"unavailable": ["a: b", "c: d", "e: f"]}))
    none = case_summary(case.model_copy(update={"unavailable": []}))

    assert f": {len(still_open)} open flag" in one
    assert one.endswith("1 check was not completed; the report lists it.")
    assert three.endswith("3 checks were not completed; the report lists them.")
    assert "not completed" not in none


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_flag_and_every_line_of_the_report_is_for_people_too(name: str) -> None:
    case = _case(name)
    lines = [flag.title for flag in case.flags] + [claim.text for section in (case.report.sections if case.report else []) for claim in section.claims]

    for line in lines:
        assert not FOR_MACHINES.search(line), line
        assert not re.search(r"\bubo\b|\d\.\d{2,}%", line), line  # nor a share to four decimals


def test_a_company_that_was_not_found_has_a_summary_that_says_so() -> None:
    summary = case_summary(_case("nonexistent_not_found"))

    assert summary.startswith("Nonexistent Widgets Ltd was not identified in the company registers, so the checks that need a registry record could not be made.")


def test_a_real_firm_in_the_demo_has_a_summary_that_says_what_is_held_back() -> None:
    summary = case_summary(_case("starling_real_firm"))

    assert "Screening and news results are not shown for real firms in this demo." in summary
    assert "Screening found" not in summary


@pytest.mark.parametrize(
    ("citation", "said"),
    [
        (f"{INTERNAL_POLICY}#POL-3.3", "POL-3.3"),
        ("POL-3.3", "POL-3.3"),
        ("rbi-kyc-master-direction#p12-3", "rbi-kyc-master-direction, page 12"),
        ("fatf-recommendations#R24", "fatf-recommendations R24"),
    ],
)
def test_a_policy_is_known_by_its_short_name(citation: str, said: str) -> None:
    assert policy_section(citation) == said


@pytest.mark.parametrize(
    ("value", "currency", "said"),
    [("1250000", "GBP", "£1.2 million"), ("-340000", "GBP", "-£340,000"), ("0", "USD", "$0"), ("4815200", "EUR", "€4.8 million"), ("98000", "INR", "₹98,000"), ("5000", "SEK", "SEK 5,000")],
)
def test_an_amount_is_said_as_people_say_it(value: str, currency: str, said: str) -> None:
    assert money(Decimal(value), currency) == said


@pytest.mark.parametrize(("low", "high", "said"), [(75.0, 100.0, "75-100%"), (62.5, 62.5, "62.5%"), (33.333, 33.334, "33.3%"), (100.0, 100.0, "100%")])
def test_a_share_is_one_number_when_it_is_known_and_a_band_when_it_is_not(low: float, high: float, said: str) -> None:
    assert percent(low, high) == said


@pytest.mark.parametrize(
    ("low", "high", "control", "said"),
    [
        (25, 50, False, "25-50%"),
        (12.5, 42.1875, False, "12.5-42.2%"),  # shares of shares, multiplied
        (0, 0, True, "control without a disclosed share"),  # never "0%": they do control it
        (25, 50, True, "25-50% and control without a disclosed share"),
        (0, 0, False, "0%"),
    ],
)
def test_what_someone_holds_is_a_share_or_control(low: float, high: float, control: bool, said: str) -> None:
    holding = Holding(party_id="person:ann", name="Ann Lee", kind="person", min_pct=low, max_pct=high, exact=False, control_only=control, through_cycle=False, layers=1, status="possible_ubo", paths=[])

    assert share_held(holding) == said


@pytest.mark.parametrize(
    ("code", "said"),
    [
        ("ltd", "Private limited company"),
        ("private-limited-guarant-nsc", "Private company limited by guarantee"),
        ("registered-overseas-entity", "Registered overseas entity"),  # one without a name of its own here
        ("Private Limited Company", "Private limited company"),  # as the India registry says it
        (None, None),
    ],
)
def test_a_legal_form_is_said_in_words(code: str | None, said: str | None) -> None:
    assert legal_form(code) == said


def test_every_sanctions_list_and_every_source_has_a_name_for_people() -> None:
    """A flag's title and the questionnaire look them up: one that is missing would stop the run, or the page."""
    assert set(ScreeningList) <= set(LISTS)
    assert set(Source) <= set(EVIDENCE)


@pytest.mark.parametrize(("status", "said"), [("Active", "active"), ("active", "active"), ("converted-closed", "converted closed")])
def test_a_registry_status_reads_on_in_a_sentence(status: str, said: str) -> None:
    assert registry_status(status) == said


def test_evidence_is_grouped_under_the_name_of_its_source() -> None:
    assert by_source(["companies_house:1:profile", "fca:2:firm", "companies_house:1:officers", "somewhere:3"]) == [
        ("Companies House", ["companies_house:1:profile", "companies_house:1:officers"]),
        ("FCA register", ["fca:2:firm"]),
        ("Evidence", ["somewhere:3"]),
    ]
    assert by_source([]) == by_source(None) == []
