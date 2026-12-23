"""Three suggested questions for each tab of both workspaces, shown under its chat: an analyst's, who
prepares the request, and a reviewer's, who decides on it. An admin does both, and gets some of each.
Each is about what its tab shows, and has an answer without a model too (without_model.py)."""

from verikyb.models import Persona, Tab, Workspace

Questions = tuple[str, str, str]

ANALYST: dict[Workspace, dict[Tab, Questions]] = {
    Workspace.DUE_DILIGENCE: {
        Tab.SUMMARY: ("Which checks could not be run?", "Which issues are still open?", "What did screening find?"),
        Tab.QUESTIONNAIRE: ("Which answers need customer input?", "Which answers are the least certain?", "What is the company's nature of business?"),
        Tab.REPORT: ("Which claims did the critic remove?", "What does the report say about ownership?", "What does the report say about the financials?"),
    },
    Workspace.CUSTOMER: {
        Tab.SUMMARY: ("What is the company's regulatory status?", "What are the key financials?", "Which checks could not be run?"),
        Tab.PROFILE: ("Who are the directors?", "Who owns the company?", "Who is the ultimate parent?"),
        Tab.FINANCES: ("How has revenue changed?", "Which figures are missing?", "What are the key financials?"),
        Tab.RISKS: ("Which policy applies to each flag?", "Which issues are still open?", "Has any flag been cleared?"),
        Tab.INSIGHTS: ("What is the revenue trend?", "Are any filings late?", "Have the FCA permissions changed?"),
        Tab.CONCENTRATION: ("How concentrated is the ownership?", "How many other requests are in the same group?", "Which sector is the company in?"),
    },
}
REVIEWER: dict[Workspace, dict[Tab, Questions]] = {
    Workspace.DUE_DILIGENCE: {
        Tab.SUMMARY: ("Why is the suggested risk tier what it is?", "Which flags are high severity?", "What should I check before deciding?"),
        Tab.QUESTIONNAIRE: ("Which answers did an analyst change?", "Who are the beneficial owners?", "Is any owner or director a politically exposed person?"),
        Tab.REPORT: ("What are the main risks in the report?", "What did screening find?", "Which claims did the critic remove?"),
    },
    Workspace.CUSTOMER: {
        Tab.SUMMARY: ("What are the top risks?", "Why is the suggested risk tier what it is?", "What is the company's regulatory status?"),
        Tab.PROFILE: ("Who controls the company?", "Is any owner untraced?", "Who is the ultimate parent?"),
        Tab.FINANCES: ("Is the company profitable?", "How leveraged is the company?", "How has revenue changed?"),
        Tab.RISKS: ("Which flags are high severity?", "Has any flag been cleared, and why?", "Which policy applies to each flag?"),
        Tab.INSIGHTS: ("Have the FCA permissions changed?", "Are any filings late?", "What stands out about this company?"),
        Tab.CONCENTRATION: ("Is any party in a high-risk country?", "How concentrated is the ownership?", "How many other requests are in the same group?"),
    },
}

SUGGESTED = frozenset(question for persona in (ANALYST, REVIEWER) for tabs in persona.values() for asked in tabs.values() for question in asked)


def suggested_questions(workspace: Workspace, tab: Tab, persona: Persona) -> list[str]:
    analyst, reviewer = ANALYST[workspace][tab], REVIEWER[workspace][tab]
    if persona is Persona.ADMIN:
        return list(dict.fromkeys((reviewer[0], analyst[0], reviewer[1], analyst[1], *reviewer, *analyst)))[:3]
    return list(analyst if persona is Persona.ANALYST else reviewer)
