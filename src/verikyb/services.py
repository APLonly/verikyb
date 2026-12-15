"""Everything the MCP tools, the agents and the chat read from, created once per process.

One client per source, so each source's rate limiter is shared by every caller. The searches and
their models are built on first use: loading them takes seconds, and many commands never need them.
"""

from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Self

from verikyb.config import Thresholds, load_policy_corpus, load_thresholds
from verikyb.rag.corpus import load_policy_chunks
from verikyb.rag.hybrid import Encoders, FastEmbedEncoders
from verikyb.rag.retriever import PolicyIndex, PolicySearch
from verikyb.settings import Settings
from verikyb.sources.companies_house import CompaniesHouseClient
from verikyb.sources.edgar import EdgarClient
from verikyb.sources.fca import FcaClient
from verikyb.sources.gleif import GleifClient
from verikyb.sources.mock_india import MockIndiaRegistry
from verikyb.sources.registry import RegistryAdapter


@dataclass
class Services:
    settings: Settings
    thresholds: Thresholds
    companies_house: CompaniesHouseClient
    india: MockIndiaRegistry
    fca: FcaClient
    gleif: GleifClient
    edgar: EdgarClient
    policy_search: PolicySearch | None = field(default=None, repr=False)

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        return cls(
            settings=settings,
            thresholds=load_thresholds(settings.config_dir),
            companies_house=CompaniesHouseClient(settings),
            india=MockIndiaRegistry(settings),
            fca=FcaClient(settings),
            gleif=GleifClient(settings),
            edgar=EdgarClient(settings),
        )

    def registry(self, jurisdiction: str) -> RegistryAdapter:
        """The company registry for a jurisdiction: Companies House for GB, the mock MCA for IN."""
        registries: dict[str, RegistryAdapter] = {"GB": self.companies_house, "IN": self.india}
        if jurisdiction not in registries:
            raise ValueError(f"no registry adapter for jurisdiction {jurisdiction}")
        return registries[jurisdiction]

    @property
    def policy(self) -> PolicySearch:
        """Policy search over the corpus, chunked on first use; the index itself is built on the
        first search."""
        if self.policy_search is None:
            chunks = load_policy_chunks(load_policy_corpus(self.settings.config_dir), root=Path())
            self.policy_search = PolicyIndex(chunks, self.encoders)
        return self.policy_search

    @cached_property
    def encoders(self) -> Encoders:
        """Shared by every search, so each model is loaded once."""
        return FastEmbedEncoders(self.settings.models_dir)

    async def aclose(self) -> None:
        """Closes the source clients' connections."""
        for client in (self.companies_house, self.fca, self.gleif, self.edgar):
            await client.aclose()
