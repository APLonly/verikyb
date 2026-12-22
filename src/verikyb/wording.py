"""What the case file says, in sentences for people: the summary of a report no model wrote, and why a
check could not be made.

The agents note a failed check as it failed ("news for Asha Rao: gdelt answered 429"). The audit log
and the case keep that; whoever reads the case reads `plain_note` of it.
"""

import re
from decimal import Decimal

from verikyb.case import CaseState
from verikyb.graph.ownership import Holding
from verikyb.models import Adjudication, FinancialYear, FlagStatus, RiskLevel, most_severe_first
from verikyb.resolution.matcher import display_name

WITHOUT_MODEL = "This report was assembled from the case facts without a language model."  # how such a summary used to end
SOURCES = {
    "gdelt": "the news service",
    "companies_house": "Companies House",
    "company-information": "Companies House",
    "fca": "the FCA register",
    "gleif": "GLEIF",
    "edgar": "SEC EDGAR",
    "sec.gov": "SEC EDGAR",
    "india_registry": "the India registry",
    "screen_name": "the sanctions lists",
}
SUBJECTS = {
    "screening adjudication": "Possible sanctions matches",
    "adverse media assessment": "News headlines",
    "report writer": "Report",
    "policy search": "Policy guidance",
    "registry": "Company register",
    "registry owners": "Registered owners",
    "GLEIF": "Parent companies",
    "FCA register": "FCA registration",
    "financials": "Accounts",
    "UK financials": "UK accounts",
    "US parent financials": "The US parent's accounts",
}
CONSEQUENCES = {
    "candidates left for review": "a person needs to review them",
    "articles left unassessed": "a person needs to read them",
    "report assembled from the facts": "it was written from the facts alone",
    "flags cite the internal policy only": "flags cite the internal policy only",
}
EVIDENCE = {
    "companies_house": "Companies House",
    "ch_accounts": "Filed accounts",
    "india_registry": "India registry",
    "fca": "FCA register",
    "gleif": "GLEIF",
    "edgar": "SEC EDGAR",
    "sanctions": "Sanctions lists",
    "news": "News",
    "document": "Document",
    "analyst": "Analyst",
    "case": "Case file",  # what a chat answer cites for a fact no record stands behind (chat/context.py)
}
LISTS = {"ofac_sdn": "OFAC SDN", "un_consolidated": "UN Consolidated", "opensanctions": "OpenSanctions", "opensanctions_sanctions": "OpenSanctions", "opensanctions_peps": "OpenSanctions PEPs", "synthetic": "Demo list"}
LEGAL_FORMS = {  # Companies House's codes
    "ltd": "private limited company",
    "plc": "public limited company",
    "llp": "limited liability partnership",
    "limited-partnership": "limited partnership",
    "private-unlimited": "private unlimited company",
    "private-limited-guarant-nsc": "private company limited by guarantee",
    "private-limited-guarant-nsc-limited-exemption": "private company limited by guarantee",
}
HOLDING_STATUS = {"ubo": "beneficial owner", "possible_ubo": "possible beneficial owner", "below_threshold": "below the threshold"}
SYMBOLS = {"GBP": "£", "USD": "$", "EUR": "€", "INR": "₹"}
_LIST = re.compile(rf"\b({'|'.join(name for name in LISTS if name != 'synthetic')})\b")  # not a word that people use


def plain_note(note: str) -> str:
    """A check that could not be made, and why, without the error it failed with."""
    subject, separator, rest = note.removeprefix("ownership: ").partition(": ") if note.startswith("ownership: owners of ") else note.partition(": ")
    if not separator:
        return _sentence(note)
    if subject.startswith("news for "):
        subject = f"News about {subject.removeprefix('news for ')}"
    before, _, last = rest.rpartition("; ")
    consequence = CONSEQUENCES.get(last)
    why = before if consequence else rest
    said = _reason(why) or _LIST.sub(lambda found: LISTS[found[0]], why)
    return _sentence(f"{SUBJECTS.get(subject, subject)}: {said}{f', so {consequence}' if consequence else ''}")


def _reason(error: str) -> str | None:
    """Why, when the text is an error; None when it is in words already."""
    if "run's budget" in error:
        return "the run's budget was spent"
    if re.search(r"\bno \w+ model answered", error):
        return "the AI model was not available"
    if error.startswith("the injection classifier"):
        return "the check for hidden instructions could not be run"
    if error.startswith("policy search unavailable"):
        return "the policy search was not available"
    if document := re.match(r"cannot be read \(([^()]+)", error):  # what is wrong with it; the parser's own error may follow
        return f"it is {document[1].strip()}, so it was not read"
    source = next((name for key, name in SOURCES.items() if key in error), "the source")
    if "no recorded response" in error:
        return f"the demo has no recorded answer from {source}"
    if status := re.search(r"\banswered (\d{3})\b", error):
        code = int(status[1])
        return f"{source} was too busy to answer" if code == 429 else f"{source} refused the request" if code in (401, 403) else f"{source} had a problem (error {code})"
    if re.search(r"Timeout", error):
        return f"{source} did not answer in time"
    if re.search(r"https?://\S+|\b\w+Error\b|Error executing tool", error):
        return f"{source} could not be reached"
    return None


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:].rstrip(".") + "."


def case_summary(case: CaseState) -> str:
    """Who the customer is, what the rules found and what to look at first, worked out from the case."""
    registry, customer = case.registry, case.customer
    missed = len(case.unavailable)
    gaps = f"{missed} check{' was' if missed == 1 else 's were'} not completed; the report lists {'it' if missed == 1 else 'them'}." if missed else ""
    if registry is None:
        return f"{case.request.customer_name} was not identified in the company registers, so the checks that need a registry record could not be made. {_risk(case)} {gaps}".rstrip()
    code = (customer.legal_form or "").lower() if customer else ""
    form = LEGAL_FORMS.get(code, code if code.endswith("company") else "company")  # the India registry gives it in words
    started = f", incorporated on {registry.incorporated_on:%d %B %Y}".replace(" 0", " ") if registry.incorporated_on else ""
    parts = [f"{registry.name} (number {registry.number}) is a {form}{started}. Its registry status is {registry_status(registry.status)}."]
    if customer and customer.frn:
        parts.append(f"The FCA lists it as {(customer.fca_status or 'registered').lower()} (FRN {customer.frn}).")
    parts += [_risk(case), _owners(case), _screening(case), _accounts(case.financials)]
    if case.withheld:
        parts.append("Screening and news results are not shown for real firms in this demo.")
    return " ".join(part for part in [*parts, gaps] if part)


def _risk(case: CaseState) -> str:
    flags = [flag for flag in most_severe_first(case.flags) if flag.status is FlagStatus.OPEN]
    if not flags:
        return f"The rules suggest a {case.request.risk_tier} risk tier, with no open flags." if case.request.risk_tier else "The risk rules have not been applied."
    high = sum(flag.severity is RiskLevel.HIGH for flag in flags)
    count = f"{len(flags)} open flag{'' if len(flags) == 1 else 's'}" + (f", {high} of high severity" if high else "")
    return f"The rules suggest a {case.request.risk_tier or 'pending'} risk tier: {count}. First to look at: {'; '.join(flag.title for flag in flags[:3])}."


def _owners(case: CaseState) -> str:
    if case.ownership is None or not case.ownership.holdings:
        return ""
    named = [f"{display_name(h.name)} ({share_held(h)})" for h in case.ownership.holdings[:3]]
    more = len(case.ownership.holdings) - len(named)
    return f"It is owned by {', '.join(named)}{f' and {more} more' if more > 0 else ''}."


def _screening(case: CaseState) -> str:
    if case.withheld:
        return ""
    confirmed = sum(hit.adjudication is Adjudication.TRUE_MATCH for hit in case.screening_hits)
    review = sum(hit.adjudication is Adjudication.NEEDS_REVIEW for hit in case.screening_hits)
    adverse = sum(item.adverse is True for item in case.media)
    found = [f"{confirmed} confirmed sanctions or PEP match{'' if confirmed == 1 else 'es'}"] if confirmed else []
    found += [f"{review} possible match{'' if review == 1 else 'es'} to review"] if review else []
    found += [f"{adverse} adverse news report{'' if adverse == 1 else 's'}"] if adverse else []
    return f"Screening found {', '.join(found)}." if found else "Screening found no sanctions or PEP match that needs review."


def _accounts(years: list[FinancialYear]) -> str:
    if not years:
        return ""
    latest = max(years, key=lambda year: year.period_end)
    told = [f"{name} of {money(figure.value, latest.currency)}" for name, figure in (("revenue", latest.revenue), ("net income", latest.net_income), ("equity", latest.equity)) if figure]
    return f"Its accounts to {latest.period_end:%d %B %Y} show {', '.join(told)}.".replace(" 0", " ") if told else ""


def money(value: Decimal, currency: str) -> str:
    """£1.2 million, -£340,000: as people say an amount."""
    size, sign = abs(value), "-" if value < 0 else ""
    text = f"{size / 1_000_000:,.1f} million" if size >= 1_000_000 else f"{size:,.0f}"
    return f"{sign}{SYMBOLS.get(currency, currency + ' ')}{text}"


def percent(low: float, high: float) -> str:
    low, high = round(low, 1), round(high, 1)
    return f"{low:g}%" if low == high else f"{low:g}-{high:g}%"


def legal_form(form: str | None) -> str | None:
    """In words: Companies House gives a code, such as "ltd"."""
    return LEGAL_FORMS.get(form, form.replace("-", " ")).capitalize() if form else None


def registry_status(status: str) -> str:
    """In the middle of a sentence: "active" for the India registry's "Active", "converted closed" for a code."""
    return status.lower().replace("-", " ")


def share_held(holding: Holding) -> str:
    """The share someone holds: "25-50%", or that they control the company without a disclosed one."""
    share = percent(holding.min_pct, holding.max_pct) if holding.max_pct else ""
    control = "control without a disclosed share" if holding.control_only else ""
    return " and ".join(filter(None, (share, control))) or "0%"


def by_source(evidence_ids: list[str] | None) -> list[tuple[str, list[str]]]:
    """Evidence IDs under the name of the source each comes from: ("Companies House", [its IDs])."""
    found: dict[str, list[str]] = {}
    for evidence_id in evidence_ids or []:
        found.setdefault(EVIDENCE.get(evidence_id.split(":", 1)[0], "Evidence"), []).append(evidence_id)
    return list(found.items())


def policy_section(citation: str) -> str:
    """What a policy is known by: "POL-3.3" for a rule of the firm's own policy, and the document and
    its page for any other guidance ("rbi-kyc-master-direction, page 12")."""
    document, _, section = citation.rpartition("#")
    if not document or section.startswith("POL-"):
        return section
    page = re.fullmatch(r"p(\d+)-\d+", section)
    return f"{document}, page {page[1]}" if page else f"{document} {section}"
