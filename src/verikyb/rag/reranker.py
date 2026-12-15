"""Cross-encoder reranking of a retrieval shortlist.

A cross-encoder reads the query and a passage together, so it judges relevance better than the
distance between two separately computed vectors; it costs one model call per passage, which is
why it only reranks the short fused list. The model (MiniLM trained on MS MARCO) runs on CPU.
"""

from pathlib import Path

from fastembed.rerank.cross_encoder import TextCrossEncoder

RERANK_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"


class Reranker:
    def __init__(self, models_dir: Path) -> None:
        self._model = TextCrossEncoder(RERANK_MODEL, cache_dir=str(models_dir))

    def scores(self, query: str, passages: list[str]) -> list[float]:
        """One relevance score per passage, in the passages' order; higher is more relevant."""
        return [float(score) for score in self._model.rerank(query, passages)]
