"""Three suggested questions for each tab of both workspaces, shown under its chat. Each can be
answered from what its tab shows."""

from verikyb.models import Tab, Workspace

SUGGESTED_QUESTIONS: dict[Workspace, dict[Tab, tuple[str, str, str]]] = {
    Workspace.DUE_DILIGENCE: {
        Tab.SUMMARY: ("Why is the suggested risk tier what it is?", "Which issues are still open?", "Which checks could not be run?"),
        Tab.QUESTIONNAIRE: ("Which answers need customer input?", "What is the company's nature of business?", "Who are the beneficial owners?"),
        Tab.REPORT: ("What does the report say about ownership?", "What did screening find?", "Which claims did the critic remove?"),
    },
    Workspace.CUSTOMER: {
        Tab.SUMMARY: ("What is the company's regulatory status?", "What are the top risks?", "What are the key financials?"),
        Tab.PROFILE: ("Who are the directors?", "Who owns the company?", "Who is the ultimate parent?"),
        Tab.FINANCES: ("How has revenue changed?", "How leveraged is the company?", "Which figures are missing?"),
        Tab.RISKS: ("Which flags are high severity?", "Which policy applies to each flag?", "Has any flag been cleared?"),
        Tab.INSIGHTS: ("What is the revenue trend?", "Have the FCA permissions changed?", "Are any filings late?"),
        Tab.CONCENTRATION: ("How concentrated is the ownership?", "Is any party in a high-risk country?", "How many other requests are in the same group?"),
    },
}
