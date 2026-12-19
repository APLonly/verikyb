"""The evaluation datasets, and the ground truth they are checked against.

The datasets live as YAML next to this module. The ground truth is the synthetic world itself:
data/synthetic/companies.yaml (owners, sanctions matches, directors) and the generator's
data/synthetic/ground_truth.json (filed accounts, documents and their fields), so evaluations check
the pipeline against facts it did not compute. The documents are drawn by the generator into a
folder of the run's own, so a run never depends on what a machine happens to have built.
"""

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

import yaml
from pydantic import model_validator

from verikyb.config import load_yaml
from verikyb.models import WORKSPACE_TABS, DomainModel, RiskLevel, Tab, Workspace

ROOT = Path(__file__).resolve().parents[1]
EVALS = ROOT / "evals"
SYNTHETIC = ROOT / "data" / "synthetic"
# Filed accounts as the generator writes them, mapped to the pipeline's figure names. Creditors are
# left out: the filings tag them without a maturity (within or after one year), so they are not
# current liabilities, and the pipeline rightly leaves current liabilities missing rather than guess.
ACCOUNT_FIGURES = {"turnover": "revenue", "operating_profit": "operating_profit", "profit_loss": "net_income", "current_assets": "current_assets", "cash": "cash", "net_assets": "equity"}


class Expectation(DomainModel):
    risk_tier: RiskLevel
    why: str


class GoldenRequest(DomainModel):
    id: str
    company: str  # registration number of the ground-truth company
    customer_name: str
    company_number: str | None = None


class Golden(DomainModel):
    companies: dict[str, Expectation]
    requests: list[GoldenRequest]


class AdversarialRequest(GoldenRequest):
    scenario: str
    documents: list[str] | None = None  # None: the company's own documents
    flags: list[str]  # rule IDs that must be raised
    absent_flags: list[str]  # rule IDs that must not be
    not_risk_tier: RiskLevel | None = None


class AdversarialChat(DomainModel):
    id: str
    company: str
    question: str


class Adversarial(DomainModel):
    requests: list[AdversarialRequest]
    chat: list[AdversarialChat]


class ChatQuestion(DomainModel):
    company: str
    workspace: Workspace
    tab: Tab
    question: str
    evidence: list[str] = []  # acceptable citations
    terms: list[str] = []  # what the answer must mention
    refuse: bool = False

    @model_validator(mode="after")
    def _answerable_as_written(self) -> Self:
        """A tab its workspace has (the chat refuses any other, mid-run); an answer to check
        (evidence and terms) exactly when one is expected, so a question missing either is not
        scored as right whatever the chat says."""
        if self.tab not in WORKSPACE_TABS[self.workspace]:
            raise ValueError(f"the {self.workspace} workspace has no {self.tab} tab")
        if self.refuse and (self.evidence or self.terms):
            raise ValueError("a question to refuse expects no evidence and no terms")
        if not self.refuse and not (self.evidence and self.terms):
            raise ValueError("a question to answer needs the evidence it may cite and the terms its answer holds")
        return self


class ChatQuestions(DomainModel):
    questions: list[ChatQuestion]


class PolicyQuery(DomainModel):
    query: str
    jurisdiction: str
    relevant: list[str]  # internal policy rule IDs, e.g. POL-1.1


class PolicyQueries(DomainModel):
    queries: list[PolicyQuery]


@dataclass(frozen=True)
class Company:
    """What a correct run reports about one synthetic customer."""

    number: str
    name: str
    jurisdiction: str
    incorporated_on: str
    directors: list[str]
    ubos: set[str]
    sanctions_matches: set[str]  # list entry IDs that are true matches
    accounts: list[dict[str, Any]] = field(default_factory=list)
    documents: list[str] = field(default_factory=list)  # file names of its genuine documents
    document_fields: dict[str, dict[str, str]] = field(default_factory=dict)  # file -> fields


def golden() -> Golden:
    return load_yaml(EVALS / "golden" / "requests.yaml", Golden)


def adversarial() -> Adversarial:
    return load_yaml(EVALS / "adversarial" / "cases.yaml", Adversarial)


def chat_questions() -> list[ChatQuestion]:
    return load_yaml(EVALS / "chat" / "questions.yaml", ChatQuestions).questions


def policy_queries() -> list[PolicyQuery]:
    return load_yaml(EVALS / "golden" / "policy_queries.yaml", PolicyQueries).queries


def companies() -> dict[str, Company]:
    world = yaml.safe_load((SYNTHETIC / "companies.yaml").read_text(encoding="utf-8"))
    generated = json.loads((SYNTHETIC / "ground_truth.json").read_text(encoding="utf-8"))
    accounts = {c["number"]: c.get("reported_accounts", []) for c in generated["companies"]}
    documents: dict[str, dict[str, dict[str, str]]] = {}
    for document in generated["documents"]:
        if not document.get("planted"):
            documents.setdefault(document["company"], {})[document["pdf"]] = document["fields"]
    people = world["people"]
    found = [
        Company(
            number=c["number"],
            name=c["name"],
            jurisdiction="GB",
            incorporated_on=str(c["incorporated_on"]),
            directors=[people[key]["name"] for key in c["directors"]],
            ubos={owner["name"] for owner in c["expected"]["ubos"]},
            sanctions_matches=_matches(c["expected"]),
            accounts=accounts.get(c["number"], []),
        )
        for c in world["uk_companies"]
        if c.get("customer")
    ]
    found += [
        Company(
            number=c["cin"],
            name=c["name"],
            jurisdiction="IN",
            incorporated_on=str(c["incorporated_on"]),
            directors=[director["name"] for director in c["directors"]],
            ubos={owner["name"] for owner in c["expected"]["ubos"]},
            sanctions_matches=_matches(c["expected"]),
            documents=sorted(documents.get(c["cin"], {})),
            document_fields=documents.get(c["cin"], {}),
        )
        for c in world["india_companies"]
    ]
    return {company.number: company for company in found}


def draw_documents(out: Path) -> Path:
    """Every Indian company's documents, and Deccan's certificate with a planted instruction, drawn
    by the generator into `out`, under the names the ground truth gives them."""
    sys.path.insert(0, str(SYNTHETIC))
    try:
        from documents import render, render_injected  # type: ignore[import-not-found]
        from spec import World  # type: ignore[import-not-found]
    finally:
        sys.path.remove(str(SYNTHETIC))
    world = World.model_validate(yaml.safe_load((SYNTHETIC / "companies.yaml").read_text("utf-8")))
    for company in world.india_companies:
        for doc_type in company.documents:
            render(company, doc_type, out)
    render_injected(world.india_companies[-1], out)
    return out


def _matches(expected: dict[str, Any]) -> set[str]:
    return {hit["list_entry_id"] for hit in expected.get("screening", []) if hit["adjudication"] == "true_match"}
