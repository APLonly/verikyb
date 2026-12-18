"""Typed loaders for the YAML files in `config/`.

Every file is validated on load, so a typo fails at startup rather than halfway through a run.
"""

from datetime import date
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, Field, model_validator

from verikyb.models import CountryCode, DocumentType, DomainModel, Source


def load_yaml[M: BaseModel](path: Path, schema: type[M]) -> M:
    with path.open(encoding="utf-8") as file:
        return schema.model_validate(yaml.safe_load(file))


class Question(DomainModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    section: Literal["identity", "regulatory", "ownership", "screening", "financial", "customer"]
    text: str
    answer_type: Literal["text", "date", "list", "yes_no"] = "text"
    sources: list[Source] = []
    customer_input: bool = False

    @model_validator(mode="after")
    def _filled_by_agents_or_customer(self) -> Self:
        if self.customer_input == bool(self.sources):
            raise ValueError(f"{self.id}: list sources, or mark it customer_input, not both")
        return self


class Questionnaire(DomainModel):
    questions: list[Question] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        ids = [question.id for question in self.questions]
        if len(ids) != len(set(ids)):
            raise ValueError("question IDs must be unique")
        return self


class BeneficialOwnershipRule(DomainModel):
    more_than_pct: float = Field(gt=0, lt=100)
    basis: str


class EntityMatching(DomainModel):
    """Name-score bands for picking the registry match; see `resolution.adjudicator.match_decision`."""

    auto_accept: float = Field(gt=0, le=1)
    margin: float = Field(ge=0, le=1)
    review: float = Field(gt=0, le=1)
    adjudicator_confidence: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def _bands_in_order(self) -> Self:
        if self.review > self.auto_accept:
            raise ValueError("entity_matching: review must not be above auto_accept")
        return self


class ScreeningThresholds(DomainModel):
    candidate_score: float = Field(gt=0, le=1)
    max_candidates: int = Field(gt=0)


class DocumentThresholds(DomainModel):
    name_score: float = Field(gt=0, le=1)
    address_score: float = Field(gt=0, le=1)
    required: dict[CountryCode, list[DocumentType]] = {}


class OwnershipThresholds(DomainModel):
    max_depth: int = Field(gt=0)
    layers_needing_documentation: int = Field(gt=0)


class Budgets(DomainModel):
    screening_tool_calls: int = Field(gt=0)
    run_tokens: int = Field(gt=0)  # input and output tokens, over every model call of one run
    run_llm_calls: int = Field(gt=0)
    run_tool_calls: int = Field(gt=0)
    run_seconds: float = Field(gt=0)


class Guardrails(DomainModel):
    pii_score: float = Field(gt=0, le=1)  # Presidio's score at or above which an identifier is masked
    injection_score: float = Field(gt=0, le=1)  # a chat question scoring this or more is not answered
    document_injection_score: float = Field(gt=0, le=1)  # a document sentence scoring this or more keeps the document from the models


class Thresholds(DomainModel):
    beneficial_ownership: dict[CountryCode, BeneficialOwnershipRule]
    entity_matching: EntityMatching
    screening: ScreeningThresholds
    documents: DocumentThresholds
    ownership: OwnershipThresholds
    budgets: Budgets
    guardrails: Guardrails


class HighRiskCountries(DomainModel):
    source: str
    as_of: date
    call_for_action: dict[CountryCode, str]
    increased_monitoring: dict[CountryCode, str]

    @model_validator(mode="after")
    def _lists_are_disjoint(self) -> Self:
        if overlap := set(self.call_for_action) & set(self.increased_monitoring):
            raise ValueError(f"a country is on both FATF lists: {sorted(overlap)}")
        return self


class RealFirm(DomainModel):
    name: str
    company_number: str = Field(pattern=r"^[A-Z0-9]{8}$")  # Companies House: 8 characters
    lei: str | None = Field(default=None, pattern=r"^[A-Z0-9]{18}[0-9]{2}$")  # ISO 17442
    us_parent_cik: str | None = Field(default=None, pattern=r"^\d{1,10}$")  # its filings: EDGAR


class DemoSet(DomainModel):
    real_firms: list[RealFirm] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_firms(self) -> Self:
        numbers = [firm.company_number for firm in self.real_firms]
        if len(numbers) != len(set(numbers)):
            raise ValueError("each demo firm must have its own company number")
        return self


class PolicyDocument(DomainModel):
    id: str
    title: str
    jurisdiction: str
    path: Path  # where the document lives once downloaded, or in the repository
    page: str | None = None  # its publication page, for a download by hand
    url: str | None = None  # a direct link, where the publisher allows scripted downloads


class PolicyCorpus(DomainModel):
    documents: list[PolicyDocument] = Field(min_length=1)


def load_questionnaire(config_dir: Path) -> Questionnaire:
    return load_yaml(config_dir / "questionnaire.yaml", Questionnaire)


def load_thresholds(config_dir: Path) -> Thresholds:
    return load_yaml(config_dir / "thresholds.yaml", Thresholds)


def load_high_risk_countries(config_dir: Path) -> HighRiskCountries:
    return load_yaml(config_dir / "high_risk_countries.yaml", HighRiskCountries)


def load_demo_set(config_dir: Path) -> DemoSet:
    return load_yaml(config_dir / "demo_set.yaml", DemoSet)


def load_policy_corpus(config_dir: Path) -> PolicyCorpus:
    return load_yaml(config_dir / "policy_corpus.yaml", PolicyCorpus)
