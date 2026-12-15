"""The demo-mode ownership graph: an in-memory NetworkX digraph; edges point owner to owned."""

from itertools import pairwise

import networkx as nx

from verikyb.graph.ownership import Party
from verikyb.models import OwnershipEdge


class NxOwnershipGraph:
    def __init__(self) -> None:
        self._graph: nx.DiGraph[str] = nx.DiGraph()

    def add_party(self, party: Party) -> None:
        known: Party | None = self._graph.nodes.get(party.party_id, {}).get("party")
        if known is not None:
            missing = {field: value for field, value in party if value is not None and getattr(known, field) is None}
            party = known.model_copy(update=missing)
        self._graph.add_node(party.party_id, party=party)

    def add_edge(self, edge: OwnershipEdge) -> None:
        self._graph.add_edge(edge.owner_id, edge.owned_id, edge=edge)

    def parties(self) -> list[Party]:
        return [data["party"] for _, data in self._graph.nodes(data=True)]

    def edges(self) -> list[OwnershipEdge]:
        return [data["edge"] for _, _, data in self._graph.edges(data=True)]

    def paths_to(self, target_id: str) -> dict[str, list[list[OwnershipEdge]]]:
        if target_id not in self._graph:
            return {}
        return {holder: [[self._graph.edges[owner, owned]["edge"] for owner, owned in pairwise(path)] for path in nx.all_simple_paths(self._graph, holder, target_id)] for holder in nx.ancestors(self._graph, target_id)}

    def cycles(self) -> list[list[str]]:
        return [list(cycle) for cycle in nx.simple_cycles(self._graph)]
