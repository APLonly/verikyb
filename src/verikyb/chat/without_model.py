"""Answers worked out in code, for when no language model answers: the questions people ask most of a
case, each recognised by its words and answered from the case file, with its evidence.

A question it does not recognise gets None, and the chat lists the evidence closest to it instead, if
any is. Nothing here guesses: what the case does not hold is said to be missing.
"""

import re
from collections.abc import Callable, Iterable
from decimal import Decimal

from verikyb.case import CaseState
from verikyb.chat.context import File
from verikyb.graph.profile import profile
from verikyb.models import FIGURES, Adjudication, AnswerStatus, FlagStatus, InsightKind, RiskFlag, RiskLevel, most_severe_first
from verikyb.wording import HOLDING_STATUS, LISTS, case_summary, money, percent, plain_note, policy_section, share_held

UNSURE = 0.75  # an answer less certain than this is worth a second look
TOP = 5  # risks named when the main ones are asked for


def answer(question: str, file: File) -> str | None:
    """The answer, citing evidence as [ID], or None for a question this does not recognise."""
    asked = " ".join(question.lower().split())
    return next((reply(file) for pattern, reply in _REPLIES if pattern.search(asked)), None)


def _cite(ids: Iterable[str]) -> str:
    return "".join(f" [{i}]" for i in dict.fromkeys(ids))


def _list(opening: str, lines: Iterable[str], nothing: str) -> str:
    listed = [f"- {line}" for line in lines]
    return "\n".join([opening, *listed]) if listed else nothing


def _open(case: CaseState) -> list[RiskFlag]:
    return [flag for flag in most_severe_first(case.flags) if flag.status is FlagStatus.OPEN]


def _open_flags(number: int) -> str:
    return f"{number} open flag{'' if number == 1 else 's'}"


def _flag(flag: RiskFlag) -> str:
    return f"{flag.severity.capitalize()}: {flag.title}{_cite(flag.evidence_ids)}"


def _tier(file: File) -> str:
    case, flags = file.case, _open(file.case)
    if not flags:
        return f"The rules suggest a {case.request.risk_tier or 'pending'} risk tier because no flag is open."
    top = flags[0].severity
    return _list(f"The rules suggest a {case.request.risk_tier or 'pending'} risk tier. {_open_flags(len(flags))}; the most serious:", (_flag(f) for f in flags if f.severity is top), "")


def _open_issues(file: File) -> str:
    issues = [f"Document: {issue.detail}{_cite(issue.evidence_ids)}" for issue in file.case.document_issues]
    flags = _open(file.case)
    return _list(f"{len(flags) + len(issues)} open, the most serious first:", [*map(_flag, flags), *issues], "No issue is open.")


def _high(file: File) -> str:
    flags = [f for f in _open(file.case) if f.severity is RiskLevel.HIGH]
    return _list(f"{_open_flags(len(flags))} of high severity:", map(_flag, flags), "No open flag is of high severity.")


def _top_risks(file: File) -> str:
    flags = _open(file.case)
    return _list(f"{_open_flags(len(flags))}, the most serious first{f' ({TOP} shown)' if len(flags) > TOP else ''}:", map(_flag, flags[:TOP]), "No flag is open.")


def _cleared(file: File) -> str:
    return _list("Cleared by a reviewer:", (f"{f.title}, because: {f.cleared_reason}{_cite(f.evidence_ids)}" for f in file.case.flags if f.status is FlagStatus.CLEARED), "No flag has been cleared.")


def _policies(file: File) -> str:
    return _list("The policy behind each flag:", (f"{f.title}: {', '.join(map(policy_section, f.policy_citations))}{_cite(f.evidence_ids)}" for f in most_severe_first(file.case.flags)), "No flag was raised, so no policy applies.")


def _gaps(file: File) -> str:
    lines = [*map(plain_note, file.case.unavailable), *(f"Withheld: {note}" for note in file.case.withheld)]
    return _list(f"{len(lines)} not completed:", lines, "Every check ran.")


def _before_deciding(file: File) -> str:
    unsure = [h for h in file.case.screening_hits if h.adjudication is Adjudication.NEEDS_REVIEW]
    lines = [_flag(f) for f in _open(file.case) if f.severity is RiskLevel.HIGH]
    lines += [f"Possible match to review: {h.screened_name} against {h.matched_name}{_cite(h.evidence_ids)}" for h in unsure]
    lines += [f"Not completed: {plain_note(note)}" for note in file.case.unavailable]
    return _list("Look at these first:", lines, "Nothing stands out: no high-severity flag, no match to review, and every check ran.")


def _questions(file: File, chosen: Callable[[AnswerStatus, float | None], bool], opening: str, nothing: str) -> str:
    texts = {q.id: q.text for q in file.questionnaire.questions}
    found = [a for a in file.case.answers if chosen(a.status, a.confidence)]
    return _list(opening, (f"{texts.get(a.question_id, a.question_id)}{f' {a.value}' if a.value else ''}{f' ({a.confidence:.0%} certain)' if a.confidence is not None else ''}{_cite(a.evidence_ids)}" for a in found), nothing)


def _needs_input(file: File) -> str:
    return _questions(file, lambda status, _: status is AnswerStatus.NEEDS_CUSTOMER_INPUT, "Only the customer can answer these:", "No answer needs the customer.")


def _edited(file: File) -> str:
    return _questions(file, lambda status, _: status is AnswerStatus.EDITED_BY_ANALYST, "Changed by an analyst (the audit trail keeps the old value and the reason):", "No answer has been changed by an analyst.")


def _unsure(file: File) -> str:
    return _questions(file, lambda _, sure: sure is not None and sure < UNSURE, f"Answers less than {UNSURE:.0%} certain:", f"Every answer the agents gave is at least {UNSURE:.0%} certain.")


def _nature(file: File) -> str | None:
    found = next((a for a in file.case.answers if a.question_id == "nature_of_business" and a.value), None)
    if found:
        return f"{found.value}{_cite(found.evidence_ids)}"
    codes = file.case.customer.sic_codes if file.case.customer else []
    return f"No description was found. Its registered activity codes are {', '.join(codes)}{_cite(file.case.customer.field_sources.get('sic_codes', []))}." if codes and file.case.customer else "The case does not say what the company does."


def _owners(file: File) -> str:
    analysis = file.case.ownership
    if analysis is None:
        return "The ownership could not be traced."
    by_owner: dict[str, list[str]] = {}
    names = {party.party_id: party.name for party in analysis.parties}
    for edge in analysis.edges:
        by_owner.setdefault(names.get(edge.owner_id, edge.owner_id), []).extend(edge.evidence_ids)
    lines = [f"{h.name}: {share_held(h)}, {HOLDING_STATUS[h.status]}{_cite(by_owner.get(h.name, []))}" for h in analysis.holdings]
    lines += [f"In a circle, each holding the next: {' → '.join([*circle, circle[0]])}{_cite(i for name in circle for i in by_owner.get(name, []))}" for circle in analysis.cycles]
    return _list("Owners and controllers, largest first:", lines, "No owner is on the register.")


def _untraced(file: File) -> str:
    analysis = file.case.ownership
    return _list("Owners that could not be followed:", map(plain_note, analysis.untraced), "Every owner was traced.") if analysis else "The ownership could not be traced."


def _parent(file: File) -> str:
    nodes = {node.id: node for node in profile(file.case).nodes}
    parents = [node for node in nodes.values() if node.kind == "parent"]
    if file.case.gleif and (top := file.case.gleif.ultimate_parent):
        cited = next((node.evidence_ids for node in nodes.values() if node.label == top.legal_name), [])
        return f"GLEIF gives {top.legal_name} as the ultimate parent{_cite(cited)}."
    return _list("Parents on record:", (f"{node.label}{_cite(node.evidence_ids)}" for node in parents), "No parent company is reported.")


def _officers(file: File, *, resigned: bool = False) -> str:
    officers = [o for o in profile(file.case).officers if bool(o.resigned_on) == resigned]
    lines = (f"{o.name}, {o.role.replace('-', ' ')}{f', since {o.appointed_on}' if o.appointed_on and not resigned else ''}{f', resigned {o.resigned_on}' if resigned else ''}{_cite(o.evidence_ids)}" for o in officers)
    return _list("Resigned:" if resigned else "Serving now:", lines, "The case keeps only the officers who serve now, so it does not say who has resigned." if resigned else "No serving officer is on record.")


def _regulation(file: File) -> str:
    customer, registry = file.case.customer, file.case.registry
    if customer is None or registry is None:
        return "The company was not identified in the registers."
    lines = [f"Company register: {registry.status}{_cite(customer.field_sources.get('company_number', []))}"]
    if customer.frn:
        since = file.case.fca.firm.status_effective_date if file.case.fca else None
        lines.append(f"FCA: {customer.fca_status or 'status not recorded'}{f' since {since}' if since else ''} (FRN {customer.frn}), {len(customer.fca_permissions)} permissions{_cite(customer.field_sources.get('fca_status', []))}")
    elif file.case.request.jurisdiction == "GB":
        lines.append("FCA: no registration was found")
    return _list("Regulatory status:", lines, "")


def _permissions(file: File) -> str:
    changed = [f for f in file.case.flags if f.rule_id == "regulatory.permissions_changed"]
    if changed:
        return _flag(changed[0])
    return "The FCA permissions are the same as at the last review." if file.case.prior_fca_permissions is not None and file.case.fca else "There is no earlier review to compare the FCA permissions with."


def _screening(file: File) -> str:
    case = file.case
    born = {e.evidence_id: f" (born {e.excerpt.split('; born ')[1]})" for e in case.evidence if "; born " in e.excerpt}  # as the list has it, with its countries
    lines = [f"{h.screened_name} ({h.party_role}) against {h.matched_name}{next((born[i] for i in h.evidence_ids if i in born), '')} on {LISTS.get(h.list_name, h.list_name)}: {h.adjudication.replace('_', ' ')}{_cite(h.evidence_ids)}" for h in case.screening_hits]
    lines += [f"News about {m.subject}: {m.title} ({'adverse' if m.adverse else 'not assessed'}){_cite(m.evidence_ids)}" for m in case.media if m.adverse is not False]
    searched = [f"{e.excerpt} [{e.evidence_id}]" for e in case.evidence if e.evidence_id.endswith(":summary") and "screen" in e.evidence_id]
    return _list("Screening found:", lines, "Screening found no match and no adverse news." + (f" {searched[0]}" if searched else ""))


def _exposed(file: File) -> str:
    hits = [h for h in file.case.screening_hits if h.kind == "pep"]
    return _list("Possible politically exposed persons:", (f"{h.screened_name}: {h.adjudication.replace('_', ' ')}{_cite(h.evidence_ids)}" for h in hits), "No owner or officer matched a PEP list that was searched.")


def _financials(file: File) -> str:
    years = sorted(file.case.financials, key=lambda year: year.period_end, reverse=True)
    if not years:
        return "No machine-readable accounts were found."
    latest = years[0]
    figures = ((name, getattr(latest, name)) for name in FIGURES)
    earlier = f", with those to {' and '.join(f'{year.period_end:%d %b %Y}' for year in years[1:])} also on file" if years[1:] else ""
    return _list(f"The latest accounts, to {latest.period_end:%d %b %Y}{earlier}:", (f"{name.replace('_', ' ').capitalize()}: {money(figure.value, latest.currency)}{_cite([figure.evidence_id])}" for name, figure in figures if figure), "The latest accounts give no figures.")


def _over_time(file: File, name: str, label: str) -> str:
    years = [(y, f) for y in sorted(file.case.financials, key=lambda year: year.period_end) if (f := getattr(y, name))]
    if not years:
        return f"The accounts filed do not give {label}."
    lines, before = [], None
    for year, figure in years:
        change = f" ({(figure.value - before) / abs(before):+.0%})" if before else ""
        lines.append(f"{year.period_end:%d %b %Y}: {money(figure.value, year.currency)}{change}{_cite([figure.evidence_id])}")
        before = figure.value
    return _list(f"{label.capitalize()} by period:", lines, "")


def _profit(file: File) -> str:
    return _over_time(file, "net_income" if any(y.net_income for y in file.case.financials) else "operating_profit", "profit")


def _leverage(file: File) -> str:
    ratios = [r for r in sorted(file.case.ratios, key=lambda r: r.period_end, reverse=True) if r.debt_to_equity is not None]
    if not ratios:
        return "Debt to equity could not be worked out: the accounts filed leave out a figure it needs."
    latest = ratios[0]
    year = next((y for y in file.case.financials if y.period_end == latest.period_end), None)
    cited = [f.evidence_id for f in (year.total_liabilities, year.equity) if f] if year else []
    assert latest.debt_to_equity is not None
    strength = "high" if latest.debt_to_equity > Decimal(2) or latest.debt_to_equity < 0 else "moderate" if latest.debt_to_equity > 1 else "low"
    return f"Debt to equity was {latest.debt_to_equity:.2f} at {latest.period_end:%d %b %Y}, which is {strength}{_cite(cited)}."


def _missing_figures(file: File) -> str:
    if not file.case.financials:
        return "All of them: no machine-readable accounts were found."
    lines = ((year, [name.replace("_", " ") for name in FIGURES if getattr(year, name) is None]) for year in sorted(file.case.financials, key=lambda y: y.period_end, reverse=True))
    return _list("Not in the accounts filed:", (f"{year.period_end:%d %b %Y}: {', '.join(names)}" for year, names in lines if names), "No figure is missing.")


def _late(file: File) -> str:
    late = [_flag(f) for f in file.case.flags if "overdue" in f.title.lower() or " late" in f.title.lower()]
    late += [f"{i.text}{_cite(i.evidence_ids)}" for i in file.case.insights if i.kind is InsightKind.LATE_FILINGS]
    registry, customer = file.case.registry, file.case.customer
    due = f" The next accounts are due by {registry.accounts_next_due:%d %b %Y}{_cite(customer.field_sources.get('company_number', []))}." if registry and customer and registry.accounts_next_due else ""
    return _list("Late filings:", late, f"No filing is late.{due}")


def _insights(file: File) -> str:
    return _list("What stands out:", (f"{i.text}{_cite(i.evidence_ids)}" for i in file.case.insights), _tier(file))


def _removed(file: File) -> str:
    return _list("Removed, because the evidence did not support it:", file.case.critic_notes, "Nothing was removed: every claim is backed by its evidence.")


def _concentrated(file: File) -> str:
    ownership = file.measures.ownership
    verdict = {True: "highly concentrated", False: "not highly concentrated", None: "of unclear concentration, as the register gives bands only"}[ownership.highly_concentrated]
    return _list(f"Ownership is {verdict}:", (f"{s.holder}: {percent(s.min_pct, s.max_pct)}{_cite(s.evidence_ids)}" for s in ownership.shareholdings), "No owner has a disclosed share, so the concentration cannot be measured.")


def _countries(file: File) -> str:
    exposed = [c for c in file.measures.countries if c.fatf]
    return _list("Parties in countries on a FATF list:", (f"{c.name} ({(c.fatf or '').replace('_', ' ')}): {', '.join(c.parties)}{_cite(c.evidence_ids)}" for c in exposed), "No party is in a country on a FATF list.")


def _shares(file: File, dimension: str, what: str) -> str:
    found = [s for s in file.measures.portfolio if s.dimension == dimension]
    return _list(f"Requests in the same {what}:", (f"{s.value}: {len(s.request_ids)} of {s.total} ({', '.join(s.request_ids)})" for s in found), f"The company's {what} is not known.")


def _identity(file: File) -> str:
    registry, customer = file.case.registry, file.case.customer
    if registry is None or customer is None:
        return "The company was not identified in the registers."
    sources, address = customer.field_sources, customer.registered_address
    lines = [f"Legal name: {customer.legal_name}{_cite(sources.get('legal_name', []))}", f"Company number: {registry.number}{_cite(sources.get('company_number', []))}"]
    lines += [f"Incorporated: {registry.incorporated_on}{_cite(sources.get('incorporation_date', []))}"] if registry.incorporated_on else []
    lines += [f"Registered address: {', '.join(filter(None, [*address.lines, address.locality, address.postal_code]))}{_cite(sources.get('registered_address', []))}"] if address else []
    lines += [f"LEI: {customer.lei}{_cite(sources.get('lei', []))}"] if customer.lei else []
    return _list("On the register:", lines, "")


def _status(file: File) -> str:
    decision = file.case.decision
    if decision:
        return f"Decided: {decision.outcome.replace('_', ' ')} at {decision.risk_level} risk, by {decision.decided_by}{f', signed off by {decision.second_reviewer}' if decision.second_reviewer else ''}."
    return f"No decision has been made. The request is {file.case.request.status.replace('_', ' ')}, and the rules suggest a {file.case.request.risk_tier or 'pending'} risk tier."


# The first that matches answers: the narrower question before the broader one.
_REPLIES: list[tuple[re.Pattern[str], Callable[[File], str | None]]] = [
    (re.compile(pattern), reply)
    for pattern, reply in (
        (r"critic|removed", _removed),
        (r"before (deciding|a decision|i decide)|should i (check|look)", _before_deciding),
        (r"(checks?|sources?).*(not|n't|fail|miss|skip)|not (be )?(run|checked|completed|done)|gaps?\b|unavailable", _gaps),
        (r"permission.*chang|chang.*permission", _permissions),
        (r"polic(y|ies)", _policies),
        (r"cleared", _cleared),
        (r"(why|reason).*(risk|tier|high|medium|low|rat)|risk tier|risk rating", _tier),
        (r"flags?.*high|high[- ]severity", _high),
        (r"(top|main|biggest|serious) (risk|issue|concern)", _top_risks),
        (r"high[- ]risk countr|fatf|sanctioned countr", _countries),
        (r"(open|outstanding|unresolved|remaining).*(issue|flag|risk|problem)|(issue|flag|risk|problem)s?.*(open|outstanding)|\brisks?\b|\bflags?\b|\bissues?\b", _open_issues),
        (r"customer input|need.*(customer|from them)|unanswered|only the customer", _needs_input),
        (r"analyst.*(chang|edit|correct)|(chang|edit|correct)ed.*(analyst|answer)", _edited),
        (r"(certain|confiden|sure)", _unsure),
        (r"nature of (its |the )?business|what (does|do) .*\bdo\b|line of business|business activit", _nature),
        (r"politically exposed|\bpeps?\b", _exposed),
        (r"sanction|screen|watch ?list|adverse|news|media", _screening),
        (r"untraced|could not be traced|follow.*owner|unknown owner", _untraced),
        (r"concentrat", _concentrated),
        (r"same group|other requests", lambda file: _shares(file, "group", "group")),
        (r"\bsector|industr", lambda file: _shares(file, "sector", "sector")),
        (r"parent", _parent),
        (r"resign|former (director|officer)", lambda file: _officers(file, resigned=True)),
        (r"director|officer|who runs|management", _officers),
        (r"own(s|ed|er|ers|ership)?\b|control|shareholder|beneficial|circular|\bloop\b", _owners),
        (r"regulat|\bfca\b|authori[sz]ed|licen[cs]e", _regulation),
        (r"miss.*(figure|number)|(figure|number)s?.*miss", _missing_figures),
        (r"revenue|turnover|sales", lambda file: _over_time(file, "revenue", "revenue")),
        (r"profit|loss|earning", _profit),
        (r"leverag|debt|gearing|borrow", _leverage),
        (r"\blate\b|overdue|\bdue\b(?! diligence)|deadline|\bfilings?\b", _late),
        (r"financ|figure|accounts|balance|asset|cash|equity", _financials),
        (r"insight|stand.? out|notable|unusual", _insights),
        (r"decid|decision|status|where does .* stand|submitted", _status),
        (r"\b(the|its|their|company'?s|office) address|incorporat|registered|company number|\blei\b|legal name|identif", _identity),  # not a person's
        (r"summar|overview|tell me about|what is this|who is (the|this) (customer|company)|describe", lambda file: case_summary(file.case)),
    )
]
