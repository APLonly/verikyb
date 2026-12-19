"""The chat's evidence search: every request's evidence in one hybrid index, searched only within
a scope, the records the open tab cites.

A point is one evidence record: its text is the evidence ID, the source and the excerpt (the ID's
words, such as "owners" or "officers", help keyword search), and its payload names the request and
the evidence ID. A search is filtered to the scope's request and to the scope's evidence IDs, so
nothing outside the tab can come back, also when another request about the same company holds
records with the same IDs. Records are embedded the first time a search needs them, and again only
if their text changes.

Every scope of more than one record is ranked, also one within the limit: the order is the answer
(the chat without a model lists the first records as the closest, and the evaluation scores the
ranking), so the scope's own order is never passed off as one. A single record needs no models.
"""

import asyncio
import uuid
from typing import Protocol

from qdrant_client import models

from verikyb.models import Evidence
from verikyb.rag.hybrid import Encoders, HybridIndex


class EvidenceSearchUnavailableError(Exception):
    """The search models could not be loaded or run; the next search tries again."""


class EvidenceSearch(Protocol):
    async def search(self, query: str, scope: list[Evidence], limit: int) -> list[Evidence]:
        """The records of `scope`, all from one request, that best answer the query, best first."""
        ...


class EvidenceIndex:
    def __init__(self, encoders: Encoders) -> None:
        self._encoders = encoders
        self._lock = asyncio.Lock()  # one update and search at a time: the in-memory index is not built for concurrent writes
        self._index: HybridIndex | None = None
        self._texts: dict[str, str] = {}  # point ID -> the text embedded for it

    async def search(self, query: str, scope: list[Evidence], limit: int) -> list[Evidence]:
        """At most `limit` records of `scope`, best first. A scope that mixes requests is a bug in
        the caller, and refused: filtering it to one of them would drop the rest unseen."""
        requests = {e.request_id for e in scope}
        if len(requests) > 1:
            raise ValueError(f"a scope is one request's evidence, not {sorted(requests)}")
        scope = list({e.evidence_id: e for e in scope}.values())  # one record per ID, in the scope's order
        if limit < 1 or not scope:
            return []
        if len(scope) == 1:
            return scope
        try:
            async with self._lock:
                return await asyncio.to_thread(self._search, query, scope, limit)
        except Exception as error:  # a model download or load failed: any library's error
            raise EvidenceSearchUnavailableError(f"evidence search unavailable ({type(error).__name__}: {error})") from error

    def _search(self, query: str, scope: list[Evidence], limit: int) -> list[Evidence]:
        if self._index is None:
            self._index = HybridIndex(self._encoders, "evidence")
        points = [(_point_id(e), _text(e), {"request_id": e.request_id, "evidence_id": e.evidence_id, "source": str(e.source)}) for e in scope]
        changed = [point for point in points if self._texts.get(point[0]) != point[1]]
        self._index.add(changed)
        self._texts.update({point_id: text for point_id, text, _ in changed})  # only once embedded: a failure embeds them again next time
        by_id = {e.evidence_id: e for e in scope}
        conditions: list[models.Condition] = [
            models.FieldCondition(key="request_id", match=models.MatchValue(value=scope[0].request_id)),
            models.FieldCondition(key="evidence_id", match=models.MatchAny(any=list(by_id))),
        ]
        return [by_id[payload["evidence_id"]] for payload, _ in self._index.search(query, conditions, limit)]


def _point_id(evidence: Evidence) -> str:
    """Evidence IDs repeat across requests about the same company, so the point ID has both."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{evidence.request_id}/{evidence.evidence_id}"))


def _text(evidence: Evidence) -> str:
    return f"{evidence.evidence_id} ({evidence.source}): {evidence.excerpt}"
