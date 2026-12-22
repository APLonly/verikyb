"""Checks on what a model wrote, before anyone reads it.

- A report claim must cite evidence IDs, and every one must be in the case file. Each number it
  states must also be backed by what it cites: a number in a cited record's text, a filed figure
  whose record it cites (with that period's ratios and date), an ownership band whose owners
  record it cites, a screening score whose list entry it cites, or the count of records it cites.
  A true number citing the wrong record is rejected like an invented one: the reviewer must be able
  to check every figure against the evidence shown beside it. A number matches at the precision it
  is written: "4.8 million" to 0.1 million, "4,800,000" to 100,000, "80" or "2019" exactly. Signs
  and wording are not checked.
- An insight must cite evidence in the case file, and each number it quotes must match the figure
  or ratio computed for the period it names, within 0.5% for rounding in the text; the numbers in
  its text must be backed as a claim's are.
- A chat answer's citations are read out of its text (tidied, cited_ids), for the chat to check against
  the evidence the answer could use.
"""

import re
from decimal import Decimal

from verikyb.case import CaseState
from verikyb.models import FIGURES, Claim, Figure, Insight

RATIOS = ("current_ratio", "debt_to_equity", "operating_margin", "net_margin", "revenue_growth")
TOLERANCE = Decimal("0.005")
SMALLEST = Decimal("0.0001")  # the precision ratios are kept to: a ratio of zero needs some margin

Computed = dict[tuple[str, str], Decimal]  # (figure or ratio name, period end) -> value
Backing = dict[str, set[Decimal]]  # evidence ID -> the numbers it backs
# A number as written: digits, maybe decimals, maybe a scale word after it. Thousands commas are
# removed first. Dates and identifiers split into their digit runs on both sides alike.
NUMBER = re.compile(r"(\d+)(?:\.(\d+))?(?:\s*(million|billion|thousand|bn|m|k)\b)?", re.IGNORECASE)
SCALES = {"thousand": 3, "k": 3, "million": 6, "m": 6, "billion": 9, "bn": 9}


def supported(claim: Claim, known: set[str]) -> bool:
    """The claim cites evidence, and all of it is in the case file."""
    return bool(claim.evidence_ids) and set(claim.evidence_ids) <= known


def claim_problem(claim: Claim, backed: Backing) -> str | None:
    """Why the claim cannot be shown, or None when its evidence backs it. `backed` comes from
    `backing(case)`."""
    if not claim.evidence_ids:
        return "it cites no evidence"
    if missing := sorted(set(claim.evidence_ids) - set(backed)):
        return f"it cites evidence that is not in the case file ({', '.join(missing)})"
    if unbacked := unbacked_numbers(claim.text, claim.evidence_ids, backed):
        return f"its cited evidence does not give {', '.join(unbacked)}"
    return None


def backing(case: CaseState) -> Backing:
    """Every evidence record's numbers: those in its text, and the computed values it stands behind."""
    backed: Backing = {}
    for evidence in case.evidence:
        backed.setdefault(evidence.evidence_id, set()).update(value for value, _ in _numbers(evidence.excerpt))
    ratios = {r.period_end: r for r in case.ratios}
    for year in case.financials + case.parent_financials:
        figures = [f for name in FIGURES if isinstance(f := getattr(year, name), Figure)]
        period = {value for value, _ in _numbers(year.period_end.isoformat())}
        values = {f.value for f in figures} | period
        if (computed := ratios.get(year.period_end)) is not None:
            values |= {v * scale for name in RATIOS if (v := getattr(computed, name)) is not None for scale in (1, 100)}  # a ratio, or as a percentage
        for figure in figures:
            backed.setdefault(figure.evidence_id, set()).update(values)
    if case.ownership:
        bands = {Decimal(str(pct)) for h in case.ownership.holdings for pct in (h.min_pct, h.max_pct)}
        bands |= {Decimal(str(pct)) for e in case.ownership.edges for pct in (e.min_pct, e.max_pct) if pct is not None}
        for edge in case.ownership.edges:
            for evidence_id in edge.evidence_ids:
                backed.setdefault(evidence_id, set()).update(bands)
    for hit in case.screening_hits:
        for evidence_id in hit.evidence_ids:
            backed.setdefault(evidence_id, set()).update({Decimal(str(hit.match_score)), Decimal(str(hit.match_score)) * 100})
    return backed


def unbacked_numbers(text: str, cited: list[str], backed: Backing, also: frozenset[Decimal] = frozenset()) -> list[str]:
    """The numbers in `text`, as written, that nothing in `cited` (or `also`) backs."""
    allowed = set().union(*(backed.get(i, set()) for i in cited)) | {Decimal(len(cited))} | also  # "in 3 news searches", citing the 3
    found = []
    for value, (written, tolerance) in _numbers(text):
        if not any(abs(abs(value) - abs(a)) <= tolerance for a in allowed) and written not in found:
            found.append(written)
    return found


def _numbers(text: str) -> list[tuple[Decimal, tuple[str, Decimal]]]:
    """Each number in the text: its value, and (as written, the half-unit it was rounded to)."""
    plain = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    found = []
    for match in NUMBER.finditer(plain):
        whole, decimals, scale = match.group(1), match.group(2) or "", (match.group(3) or "").lower()
        power = SCALES.get(scale, 0)
        value = Decimal(f"{whole}.{decimals}" if decimals else whole).scaleb(power)
        # The precision it was written to: "4.8 million" to 0.1 million, "4,800,000" to 100,000
        # (from 10,000 up, trailing zeros mark a rounded amount), "80", "2020" or "430,850" exactly.
        rounded = len(whole) - len(whole.rstrip("0")) if not decimals and int(whole) >= 10_000 else 0
        half_unit = Decimal(5).scaleb(power - len(decimals) - 1 + rounded)
        found.append((value, (match.group(0).strip(), half_unit)))
    return found


def computed_values(case: CaseState) -> Computed:
    """Every figure and ratio computed for the case; the customer's own come before a parent's."""
    values: Computed = {}
    for year in case.financials + case.parent_financials:
        for name in FIGURES:
            if figure := getattr(year, name):
                values.setdefault((name, str(year.period_end)), figure.value)
    for ratios in case.ratios:
        for name in RATIOS:
            if (value := getattr(ratios, name)) is not None:
                values[(name, str(ratios.period_end))] = value
    return values


def insight_problem(insight: Insight, known: set[str], computed: Computed) -> str | None:
    """Why the insight cannot be shown, or None when it checks out."""
    if missing := sorted(set(insight.evidence_ids) - known):
        return f"it cites evidence that is not in the case file ({', '.join(missing)})"
    for figure in insight.figures:
        expected = computed.get((figure.name, str(figure.period_end)))
        if expected is None:
            return f"no {figure.name} was computed for {figure.period_end or 'an unnamed period'}"
        if abs(figure.value - expected) > max(abs(expected) * TOLERANCE, SMALLEST):
            return f"{figure.name} {figure.value} for {figure.period_end} differs from the computed {expected}"
    return None


def insight_text_problem(insight: Insight, backed: Backing) -> str | None:
    """A number in the insight's words that neither its figures nor its evidence back."""
    figures = frozenset(v for f in insight.figures for v in {f.value, f.value * 100} | {v for v, _ in _numbers(str(f.period_end or ""))})
    if unbacked := unbacked_numbers(insight.text, insight.evidence_ids, backed, also=figures):
        return f"its text states {', '.join(unbacked)}, which neither its figures nor its evidence give"
    return None


CITATION = re.compile(r"\[([^\[\]\n]{1,500})\]")  # what the model writes after a statement: [id] or [id, id]
# "<source>:<key>", as every evidence ID is written, or "case:<part>" for a part of the case file (what
# a model adds after the part is a place inside it). A label before an ID is not part of it.
CITED = re.compile(r"(?:\bevidence(?:_ids?)?:\s*)?(case:[a-z_]+|\b[a-z][a-z_]*:[^\s,;\"']+)")
# What some models write in place of plain brackets, hyphens, spaces and apostrophes, inside an ID too.
PLAIN = str.maketrans({"\u3010": "[", "\u3011": "]", "\u2010": "-", "\u2011": "-", "\u202f": " ", "\u00a0": " ", "\u2019": "'"})


def tidied(text: str) -> str:
    """A model's answer with its citations written as the prompt asks, [id] or [id, id], so that none
    is lost for its punctuation: whatever brackets, hyphens, quotes or labels the model puts there."""

    def plain(brackets: re.Match[str]) -> str:
        ids = CITED.findall(brackets[1])
        return f"[{', '.join(ids)}]" if ids else brackets[0]

    return CITATION.sub(plain, text.translate(PLAIN))


def cited_ids(text: str) -> list[str]:
    """The evidence IDs an answer cites, in the order it first cites them. Only what is shaped like an
    ID, in brackets, counts: "[see above]" or a Markdown link's text are not citations."""
    return list(dict.fromkeys(i for brackets in CITATION.findall(text) for i in CITED.findall(brackets)))
