"""Everything the MCP tools, the agents and the chat read from, created once per process.

One client per source, so each source's rate limiter is shared by every caller. The sanctions
index, the searches and their models are built on first use: loading them takes seconds, and many
commands never need them.
"""

from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Self

from sqlalchemy import Engine

from verikyb.config import Thresholds, load_policy_corpus, load_thresholds
from verikyb.db import create_db_engine, prepare_database, sqlalchemy_url
from verikyb.guardrails.injection import InjectionClassifier, InjectionDetector, LayeredDetector
from verikyb.ingestion.pii import PiiMasker
from verikyb.rag.corpus import load_policy_chunks
from verikyb.rag.evidence_index import EvidenceIndex, EvidenceSearch
from verikyb.rag.hybrid import Encoders, FastEmbedEncoders
from verikyb.rag.retriever import PolicyIndex, PolicySearch
from verikyb.settings import Environment, Settings
from verikyb.sources.companies_house import CompaniesHouseClient
from verikyb.sources.edgar import EdgarClient
from verikyb.sources.fca import FcaClient
from verikyb.sources.gleif import GleifClient
from verikyb.sources.mock_india import MockIndiaRegistry
from verikyb.sources.registry import RegistryAdapter
from verikyb.sources.sanctions import SanctionsIndex, load_entries, synthetic_list

_PREPARED: set[tuple[str, str]] = set()  # (database, environment) this process has prepared


@dataclass
class Services:
    settings: Settings
    thresholds: Thresholds
    companies_house: CompaniesHouseClient
    india: MockIndiaRegistry | None  # the demo's synthetic stand-in: none in production
    fca: FcaClient
    gleif: GleifClient
    edgar: EdgarClient
    policy_search: PolicySearch | None = field(default=None, repr=False)
    evidence_search: EvidenceSearch | None = field(default=None, repr=False)
    injection_detector: InjectionDetector | None = field(default=None, repr=False)
    sanctions_index: SanctionsIndex | None = field(default=None, repr=False)
    sanctions_coverage: tuple[tuple[str, ...], tuple[str, ...]] = ((), ())  # (lists searched, lists missing)
    db_engine: Engine | None = field(default=None, repr=False)

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(
            settings=settings,
            thresholds=load_thresholds(settings.config_dir),
            companies_house=CompaniesHouseClient(settings),
            india=MockIndiaRegistry(settings) if "IN" in settings.jurisdictions else None,
            fca=FcaClient(settings),
            gleif=GleifClient(settings),
            edgar=EdgarClient(settings),
        )

    def registry(self, jurisdiction: str) -> RegistryAdapter:
        """The company registry for a jurisdiction: Companies House for GB, the mock MCA for IN
        (never in production)."""
        registries: dict[str, RegistryAdapter] = {"GB": self.companies_house}
        if self.india is not None:
            registries["IN"] = self.india
        if jurisdiction not in registries:
            raise ValueError(f"no registry adapter for jurisdiction {jurisdiction}")
        return registries[jurisdiction]

    @property
    def engine(self) -> Engine:
        """The Postgres engine every table shares, opened on first use. The database is prepared
        (upgraded in development, checked in production) once per process."""
        if self.db_engine is None:
            engine = create_db_engine(self.settings)
            key = (sqlalchemy_url(self.settings), self.settings.environment)
            if key not in _PREPARED:
                prepare_database(engine, self.settings.environment)
                _PREPARED.add(key)
            self.db_engine = engine
        return self.db_engine

    @property
    def sanctions(self) -> SanctionsIndex:
        """Every configured list that has been downloaded, and the demo's synthetic list outside
        production, loaded on first use. `sanctions_coverage` then says which lists were searched
        and which are missing, so screening without them never looks complete."""
        if self.sanctions_index is None:
            lists = {name: self.settings.sanctions_dir / f"{name}.jsonl" for name in self.settings.sanctions_lists}
            synthetic = {} if self.settings.environment is Environment.PRODUCTION else {"synthetic": synthetic_list(self.settings.fixtures_dir)}
            searched = synthetic | {name: path for name, path in lists.items() if path.exists()}
            self.sanctions_index = SanctionsIndex(load_entries(list(searched.values())))
            self.sanctions_coverage = (tuple(searched), tuple(name for name in lists if name not in searched))
        return self.sanctions_index

    @property
    def policy(self) -> PolicySearch:
        """Policy search over the corpus, chunked on first use; the index itself is built on the
        first search."""
        if self.policy_search is None:
            chunks = load_policy_chunks(load_policy_corpus(self.settings.config_dir), root=Path())
            self.policy_search = PolicyIndex(chunks, self.encoders, self.engine)
        return self.policy_search

    @property
    def evidence(self) -> EvidenceSearch:
        """The chat's search over each request's evidence, within the open tab's scope; records are
        embedded as searches first need them."""
        if self.evidence_search is None:
            self.evidence_search = EvidenceIndex(self.encoders, self.engine)
        return self.evidence_search

    @property
    def injection(self) -> InjectionDetector:
        """The injection screening: patterns and the classifier, which loads on first use."""
        if self.injection_detector is None:
            self.injection_detector = LayeredDetector(InjectionClassifier(self.settings.models_dir))
        return self.injection_detector

    @cached_property
    def pii(self) -> PiiMasker:
        """Masks personal data before model calls and in log lines, at the configured score."""
        return PiiMasker(self.thresholds.guardrails.pii_score)

    @cached_property
    def encoders(self) -> Encoders:
        """Shared by every search, so each model is loaded once."""
        return FastEmbedEncoders(self.settings.models_dir)

    async def aclose(self) -> None:
        """Closes the source clients' connections and the database pool."""
        for client in (self.companies_house, self.fca, self.gleif, self.edgar):
            await client.aclose()
        if self.db_engine is not None:
            self.db_engine.dispose()
            self.db_engine = None
