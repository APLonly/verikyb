"""The policy corpus as chunks, from the documents listed in config/policy_corpus.yaml.

A document kept in the repository (no download `url` or `page`) must be there. A regulator's PDF
that has not been downloaded yet is skipped, and `missing_documents` names it, so a search without
it says so instead of looking complete.
"""

from pathlib import Path

import pymupdf

from verikyb.config import PolicyCorpus, PolicyDocument
from verikyb.models import DomainModel
from verikyb.rag.chunking import chunk_pages, chunk_rules


class PolicyChunk(DomainModel):
    chunk_id: str  # "<document id>#POL-6.1" or "<document id>#p12-3"
    document_id: str
    title: str
    jurisdictions: list[str]
    page: int | None = None
    text: str


def load_policy_chunks(corpus: PolicyCorpus, root: Path) -> list[PolicyChunk]:
    chunks: list[PolicyChunk] = []
    for document in corpus.documents:
        path = root / document.path
        if not path.exists():
            if _in_repository(document):
                raise FileNotFoundError(f"policy {document.id} should be in the repository at {document.path}")
            continue
        if path.suffix == ".md":
            rules = chunk_rules(path.read_text(encoding="utf-8"))
            chunks += [_chunk(document, rule_id, text) for rule_id, text in rules]
        else:
            with pymupdf.open(path) as pdf:  # type: ignore[no-untyped-call]  # PyMuPDF 2 ships no hints for it
                pages = [page.get_text() for page in pdf]
            chunks += [_chunk(document, f"p{page}-{number}", text, page) for number, (page, text) in enumerate(chunk_pages(pages))]
    return chunks


def missing_documents(corpus: PolicyCorpus, root: Path) -> list[PolicyDocument]:
    """The documents not downloaded yet: `make lists` fetches them or says where to save a copy."""
    return [document for document in corpus.documents if not (root / document.path).exists()]


def _in_repository(document: PolicyDocument) -> bool:
    return document.url is None and document.page is None


def _chunk(document: PolicyDocument, anchor: str, text: str, page: int | None = None) -> PolicyChunk:
    return PolicyChunk(
        chunk_id=f"{document.id}#{anchor}",
        document_id=document.id,
        title=document.title,
        jurisdictions=[part.strip() for part in document.jurisdiction.split(",")],
        page=page,
        text=text,
    )
