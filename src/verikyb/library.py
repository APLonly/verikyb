"""The shared document library: files an admin uploads, which the agents and the chat search beside
the policy corpus, and which everyone signed in can read.

An upload is checked before anything is kept: a PDF must be one (by its first bytes, not its
name), a Markdown or text file must be UTF-8 text, and none may pass the size limit. It is then
stored, with status "indexing", and indexed in the background: read, split into passages, screened,
embedded and written to `policy_chunks` (origin "library"), where policy search finds it. A long PDF
takes minutes to embed, so the upload does not wait.

The passages reach the models' prompts, through the agents' policy lookups and the chat, so each is
screened for prompt injection like a customer's document, at the same threshold. In a passage that
reads as an instruction to the model, each sentence is screened alone: those that read as one are
kept out of search, the rest of the passage stays, and the document says how many sentences were
kept out, with an example. A passage that reads as one, though no sentence does alone, stays out
whole.

Indexing is all or nothing: the document's passages are replaced in one transaction. A document
left "indexing" by a restart, or embedded by another model than the one now configured, is indexed
again when the API starts. Deleting a document removes its passages and its bytes; the row stays,
so the record of who uploaded and deleted what stays too.
"""

import asyncio
import hashlib
import logging
import uuid
from datetime import UTC, datetime
from pathlib import PurePath
from typing import Any

import pymupdf
from sqlalchemy import Engine, delete, func, insert, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert

from verikyb.db.schema import admin_events, library_documents, policy_chunks
from verikyb.guardrails.injection import SENTENCE_END, InjectionDetector
from verikyb.models import DomainModel
from verikyb.rag.chunking import chunk_pages
from verikyb.rag.hybrid import Encoders, text_hash, vector_literal

logger = logging.getLogger(__name__)
LIBRARY = "library"
JURISDICTIONS = {"GB": "United Kingdom", "IN": "India", "international": "Everywhere (international guidance)"}
TYPES = {".pdf": "application/pdf", ".md": "text/markdown", ".markdown": "text/markdown", ".txt": "text/plain"}
MAX_PAGES = 3_000  # a PDF longer than this is refused rather than read for an hour
EXAMPLE_LENGTH = 300  # of a held-back passage, shown to the admin


class LibraryError(Exception):
    """An upload or a change the library refuses; the message says why, for the admin."""


class LibraryDocument(DomainModel):
    document_id: str
    title: str
    description: str
    filename: str
    content_type: str
    size_bytes: int
    jurisdictions: list[str]
    status: str  # indexing, indexed, failed
    passages: int
    held_back: int  # sentences kept out of search: they read as instructions to the model
    held_back_example: str | None
    notes: list[str]  # checks that could not run, and why
    error: str | None  # why indexing failed
    uploaded_by: str
    uploaded_at: datetime
    indexed_at: datetime | None


def check_upload(filename: str, content: bytes, max_bytes: int) -> str:
    """The upload's content type, or LibraryError saying what is wrong with it."""
    suffix = PurePath(filename).suffix.lower()
    if suffix not in TYPES:
        raise LibraryError(f"{filename}: the library takes PDF, Markdown (.md) or text (.txt) files")
    if not content:
        raise LibraryError(f"{filename} is empty")
    if len(content) > max_bytes:
        raise LibraryError(f"{filename} is {len(content) / 1_048_576:.1f} MB; the library takes files up to {max_bytes / 1_048_576:g} MB")
    if suffix == ".pdf" and not content.startswith(b"%PDF"):
        raise LibraryError(f"{filename} is named .pdf but is not a PDF")
    if suffix != ".pdf":
        try:
            decoded = content.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise LibraryError(f"{filename} is not UTF-8 text") from error
        if "\x00" in decoded:
            raise LibraryError(f"{filename} is not text: it holds binary data")
    return TYPES[suffix]


def read_pages(content: bytes, content_type: str) -> list[str]:
    """The text of each page (a text file is one page)."""
    if content_type != "application/pdf":
        return [content.decode("utf-8-sig")]
    with pymupdf.open(stream=content, filetype="pdf") as pdf:  # type: ignore[no-untyped-call]
        if pdf.page_count > MAX_PAGES:
            raise LibraryError(f"the PDF has {pdf.page_count} pages; the library reads up to {MAX_PAGES}")
        return [page.get_text() for page in pdf]


class LibraryStore:
    def __init__(self, engine: Engine, now: Any = None) -> None:
        self._engine = engine
        self._now = now or (lambda: datetime.now(UTC))

    def add(self, *, title: str, description: str, filename: str, content: bytes, jurisdictions: list[str], by: str, max_bytes: int) -> LibraryDocument:
        """Checks and stores an upload, to be indexed; LibraryError if it cannot be taken."""
        content_type = check_upload(filename, content, max_bytes)
        chosen = [j for j in JURISDICTIONS if j in set(jurisdictions)]
        if not chosen or set(jurisdictions) - set(JURISDICTIONS):
            raise LibraryError(f"say where the document applies: one or more of {', '.join(JURISDICTIONS)}")
        name = PurePath(filename).name[:255]
        title = " ".join(title.split())[:300] or PurePath(name).stem
        document_id = f"library-{uuid.uuid4().hex[:12]}"
        now = self._now()
        with self._engine.begin() as connection:
            connection.execute(
                insert(library_documents).values(
                    document_id=document_id,
                    title=title,
                    description=" ".join(description.split())[:2000],
                    filename=name,
                    content_type=content_type,
                    size_bytes=len(content),
                    sha256=hashlib.sha256(content).hexdigest(),
                    content=content,
                    jurisdictions=chosen,
                    status="indexing",
                    passages=0,
                    held_back=0,
                    notes=[],
                    uploaded_by=by,
                    uploaded_at=now,
                )
            )
            connection.execute(insert(admin_events).values(at=now, actor=by, action="library_uploaded", details={"document_id": document_id, "filename": name, "bytes": len(content)}))
        return self.get(document_id)

    def get(self, document_id: str) -> LibraryDocument:
        with self._engine.connect() as connection:
            row = connection.execute(select(*_LISTED).where(library_documents.c.document_id == document_id, library_documents.c.status != "deleted")).mappings().first()
        if row is None:
            raise LibraryError(f"no document {document_id} in the library")
        return LibraryDocument(**row)

    def all(self) -> list[LibraryDocument]:
        """Every document still in the library, newest first."""
        with self._engine.connect() as connection:
            rows = connection.execute(select(*_LISTED).where(library_documents.c.status != "deleted").order_by(library_documents.c.uploaded_at.desc())).mappings().all()
        return [LibraryDocument(**row) for row in rows]

    def file(self, document_id: str) -> tuple[LibraryDocument, bytes]:
        document = self.get(document_id)
        with self._engine.connect() as connection:
            content = connection.execute(select(library_documents.c.content).where(library_documents.c.document_id == document_id)).scalar_one()
        return document, bytes(content)

    def delete(self, document_id: str, *, by: str) -> None:
        """Takes the document out of search and frees its bytes; its row stays, as the record."""
        document = self.get(document_id)
        now = self._now()
        with self._engine.begin() as connection:
            connection.execute(delete(policy_chunks).where(policy_chunks.c.origin == LIBRARY, policy_chunks.c.document_id == document_id))
            connection.execute(update(library_documents).where(library_documents.c.document_id == document_id).values(status="deleted", content=None, passages=0, deleted_by=by, deleted_at=now))
            connection.execute(insert(admin_events).values(at=now, actor=by, action="library_deleted", details={"document_id": document_id, "filename": document.filename}))

    def to_index(self, model: str) -> list[str]:
        """The documents to index now: left "indexing" (a restart cut it short), or embedded by
        another model than `model`."""
        stale = select(policy_chunks.c.document_id).where(policy_chunks.c.origin == LIBRARY, policy_chunks.c.model != model)
        with self._engine.connect() as connection:
            return list(connection.execute(select(library_documents.c.document_id).where((library_documents.c.status == "indexing") | ((library_documents.c.status == "indexed") & library_documents.c.document_id.in_(stale)))).scalars())

    def mark_indexing(self, document_id: str) -> LibraryDocument:
        """The document, marked to be indexed again."""
        self.get(document_id)
        with self._engine.begin() as connection:
            connection.execute(update(library_documents).where(library_documents.c.document_id == document_id).values(status="indexing", error=None))
        return self.get(document_id)


_LISTED = [column for column in library_documents.c if column.name not in ("content", "sha256", "model", "deleted_by", "deleted_at")]


class LibraryIndexer:
    """Indexes uploads in the background of the API's event loop, one document at a time, so a big
    PDF never takes every CPU from the requests."""

    def __init__(self, engine: Engine, encoders: Encoders, injection: InjectionDetector, injection_threshold: float, now: Any = None) -> None:
        self._engine = engine
        self._encoders = encoders
        self._injection = injection
        self._threshold = injection_threshold
        self._now = now or (lambda: datetime.now(UTC))
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()

    def start(self, document_id: str) -> None:
        """Indexes the document in the background; the task is kept until it ends."""
        task = asyncio.create_task(self.index(document_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def resume(self) -> list[str]:
        """Starts every document a restart left half done, or another model embedded."""
        pending = LibraryStore(self._engine).to_index(self._encoders.model_id)
        for document_id in pending:
            self.start(document_id)
        return pending

    async def wait(self) -> None:
        """Until every indexing started has ended (for shutdown and for tests)."""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def stop(self) -> None:
        """Stops the indexing under way, as the API shuts down: the document stays "indexing", and
        the next start indexes it again."""
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def index(self, document_id: str) -> None:
        """Reads, splits, screens, embeds and writes the document's passages, replacing any it had;
        a failure is kept on the document, with its reason, never raised."""
        async with self._lock:
            try:
                await self._index(document_id)
            except Exception as error:
                logger.exception("the library document %s could not be indexed", document_id)
                with self._engine.begin() as connection:
                    connection.execute(update(library_documents).where(library_documents.c.document_id == document_id, library_documents.c.status != "deleted").values(status="failed", error=f"{type(error).__name__}: {error}"[:2000]))

    async def _index(self, document_id: str) -> None:
        store = LibraryStore(self._engine)
        document, content = store.file(document_id)
        pages = await asyncio.to_thread(read_pages, content, document.content_type)
        if not any(page.strip() for page in pages):
            raise LibraryError("no text could be read from the file: a scanned PDF needs its text recognised (OCR) first")
        is_pdf = document.content_type == "application/pdf"
        passages = [(page if is_pdf else None, passage) for page, passage in chunk_pages(pages)]
        kept, held, example, notes = [], 0, None, set[str]()
        if blank := [str(number) for number, page in enumerate(pages, start=1) if not page.strip()]:
            notes.add(f"page{'s' if len(blank) > 1 else ''} {', '.join(blank)} had no text to read (scanned?), so {'they are' if len(blank) > 1 else 'it is'} not searched")
        for page, passage in passages:
            screening = await self._injection.screen(passage, sentences=True)
            notes.update(screening.not_checked)
            if screening.score < self._threshold:
                kept.append((page, passage))  # nearly every passage: screened once, kept whole
                continue
            clean, dropped = await self._without_instructions(passage, notes)
            if not dropped:  # the passage reads as one, though no sentence does alone: all of it stays out
                dropped = [screening.flagged or passage]
                clean = []
            held += len(dropped)
            example = example or dropped[0][:EXAMPLE_LENGTH]
            if clean:
                kept.append((page, " ".join(clean)))
        vectors = await asyncio.to_thread(self._encoders.dense, [passage for _, passage in kept]) if kept else []
        model = self._encoders.model_id
        with self._engine.begin() as connection:
            if connection.execute(select(library_documents.c.status).where(library_documents.c.document_id == document_id)).scalar_one() == "deleted":
                return  # deleted while it was being read: nothing to write
            connection.execute(delete(policy_chunks).where(policy_chunks.c.origin == LIBRARY, policy_chunks.c.document_id == document_id))
            for number, ((page, passage), vector) in enumerate(zip(kept, vectors, strict=True)):
                anchor = f"p{page}-{number}" if page is not None else str(number)
                row = {"chunk_id": f"{document_id}#{anchor}", "document_id": document_id, "title": document.title, "jurisdictions": document.jurisdictions, "page": page, "text": passage, "origin": LIBRARY, "text_hash": text_hash(passage), "model": model}
                connection.execute(postgres_insert(policy_chunks).values(**row, embedding=text("CAST(:vector AS vector)").bindparams(vector=vector_literal(vector))))
            connection.execute(update(library_documents).where(library_documents.c.document_id == document_id).values(status="indexed", passages=len(kept), held_back=held, held_back_example=example, notes=sorted(notes), error=None, model=model, indexed_at=self._now()))

    async def _without_instructions(self, passage: str, notes: set[str]) -> tuple[list[str], list[str]]:
        """The passage's sentences that do not read as instructions to the model, and those that do.
        Every sentence, short ones too (the guardrails' own splitter keeps only those long enough to
        score, and would drop the rest of the passage)."""
        clean: list[str] = []
        dropped: list[str] = []
        for sentence in (part.strip() for part in SENTENCE_END.split(passage) if part.strip()):
            verdict = await self._injection.screen(sentence)
            notes.update(verdict.not_checked)
            (dropped if verdict.score >= self._threshold else clean).append(sentence)
        return clean, dropped

    def passages(self, document_id: str) -> int:
        with self._engine.connect() as connection:
            return int(connection.execute(select(func.count()).select_from(policy_chunks).where(policy_chunks.c.origin == LIBRARY, policy_chunks.c.document_id == document_id)).scalar_one())
