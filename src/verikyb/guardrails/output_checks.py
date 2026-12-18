"""Checks on what a model wrote, before anyone reads it.

- A report claim must cite evidence IDs, and every one must be in the case file.
- An insight must cite evidence in the case file, and each number it quotes must match the figure
  or ratio computed for the period it names, within 0.5% for rounding in the text.
- A chat answer's citations are read out of its text (cited_ids), for the chat to check against
  the evidence the answer could use.
"""

import re
from decimal import Decimal

from verikyb.case import CaseState
from verikyb.models import FIGURES, Claim, Insight

RATIOS = ("current_ratio", "debt_to_equity", "operating_margin", "net_margin", "revenue_growth")
TOLERANCE = Decimal("0.005")
SMALLEST = Decimal("0.0001")  # the precision ratios are kept to: a ratio of zero needs some margin

Computed = dict[tuple[str, str], Decimal]  # (figure or ratio name, period end) -> value


def supported(claim: Claim, known: set[str]) -> bool:
    """The claim cites evidence, and all of it is in the case file."""
    return bool(claim.evidence_ids) and set(claim.evidence_ids) <= known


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


CITATION = re.compile(r"\[([^\[\]\n]{1,500})\]")  # what the model writes after a statement: [id] or [id, id]
EVIDENCE_ID = re.compile(r"[a-z][a-z_]*:\S+")  # "<source>:<key>", as every evidence ID is written


def cited_ids(text: str) -> list[str]:
    """The evidence IDs an answer cites, in the order it first cites them. Only bracketed tokens
    shaped like an evidence ID count: "[see above]" or a Markdown link's text are not citations."""
    found: list[str] = []
    for brackets in CITATION.findall(text):
        for token in re.split(r"[,;\s]+", brackets.strip()):
            if EVIDENCE_ID.fullmatch(token) and token not in found:
                found.append(token)
    return found
