"""DocumentAgent: reads uploaded documents into fields, each with its page and a confidence.

A PDF whose every page has a text layer is read from its text by the cheap extraction model. A
scan, an image, or a PDF with any page without text goes to a vision model; when no vision model
answers, Tesseract OCR turns the pages into text for the extraction model. Document text is
untrusted: it reaches a model only fenced as data, so instructions written in it are not followed.

Before any model reads it, a document's text is screened for instructions, sentence by sentence
(guardrails/injection.py). A document that scores at or above the threshold never reaches a model:
it is kept with its score and no fields, and an evidence record names the text that scored, so the
registry verifier raises a suspected-injection issue and the rules raise the tier. Pages that only
a vision model can read cannot be screened first, and that gap is reported.

A document that cannot be read is reported as unavailable, never recorded as an empty document.
"""

import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from litellm.types.llms.openai import AllMessageValues, ChatCompletionImageObject, ChatCompletionTextObject, ChatCompletionUserMessage
from pydantic import Field

from verikyb.agents.deps import Deps, evidence
from verikyb.case import CaseState
from verikyb.guardrails.injection import Screening, as_data
from verikyb.ingestion import ocr
from verikyb.ingestion.parsers import DocumentText, UnreadableDocumentError, extract_text, image_data_url, page_images
from verikyb.llm.gateway import LLMUnavailableError, ModelTask
from verikyb.llm.prompts import load_prompt, prompt_messages
from verikyb.llm.structured import complete_structured
from verikyb.models import Confidence, Document, DocumentType, DomainModel, ExtractedField, ExtractionMethod, Source
from verikyb.observability.tracing import record, span


class FieldReading(DomainModel):
    name: str
    value: str
    page: int = Field(ge=1)
    confidence: Confidence


class DocumentReading(DomainModel):
    """What the model must return for one document."""

    doc_type: DocumentType
    fields: list[FieldReading]


class NotReadError(Exception):
    """Neither a model nor OCR could read the document."""


class SuspectedInjectionError(Exception):
    """The document's text reads as an instruction to the model: no model may read it."""

    def __init__(self, screening: Screening, pages: int) -> None:
        super().__init__(f"scored {screening.score:.3f} as an instruction to an automated reader")
        self.screening, self.pages = screening, pages


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    request = case.request
    documents: list[Document] = []
    found, unavailable = [], []
    first_read_as: dict[str, str] = {}  # file digest -> the name it was first read under
    for path in map(Path, case.document_paths):
        if not path.is_file():
            unavailable.append(f"document {path.name}: file not found")
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if digest in first_read_as:
            unavailable.append(f"document {path.name}: the same file as {first_read_as[digest]}, read once")
            continue
        first_read_as[digest] = path.name
        document_id = f"DOC-{digest[:12]}"
        try:
            reading, method, pages, notes, score = await _read(path.name, data, deps)
        except SuspectedInjectionError as suspect:
            documents.append(Document(document_id=document_id, request_id=request.request_id, filename=path.name, doc_type=DocumentType.OTHER, sha256=digest, page_count=suspect.pages, uploaded_by=request.created_by, uploaded_at=datetime.now(UTC), injection_score=suspect.screening.score))
            found.append(evidence(request.request_id, Source.DOCUMENT, f"{document_id}:screening", f"{path.name}: kept from the models, as this text scored {suspect.screening.score:.3f} as an instruction to an automated reader: {suspect.screening.flagged}"))
            unavailable += [f"document {path.name}: {gap}" for gap in suspect.screening.not_checked]
            continue
        except UnreadableDocumentError as error:
            unavailable.append(f"document {path.name}: cannot be read ({error})")
            continue
        except (LLMUnavailableError, NotReadError) as error:
            unavailable.append(f"document {path.name}: not read ({error})")
            continue
        unavailable += notes
        documents.append(
            Document(
                document_id=document_id,
                request_id=request.request_id,
                filename=path.name,
                doc_type=reading.doc_type,
                sha256=digest,
                page_count=pages,
                uploaded_by=request.created_by,
                uploaded_at=datetime.now(UTC),
                fields=[ExtractedField(name=f.name, value=f.value, page=f.page, confidence=f.confidence, method=method) for f in reading.fields],
                injection_score=score,
            )
        )
        found += [evidence(request.request_id, Source.DOCUMENT, f"{document_id}:{f.name}", f"{path.name}, page {f.page}: {f.name} = {f.value}") for f in reading.fields]
    return {"documents": documents, "evidence": found, "unavailable": unavailable}


async def _read(name: str, data: bytes, deps: Deps) -> tuple[DocumentReading, ExtractionMethod, int, list[str], float | None]:
    """The reading, how it was read, the page count, notes on what could not be read or
    screened, and the screening's score; SuspectedInjectionError instead of any model call when
    the text scores too high."""
    text_layers = await asyncio.to_thread(extract_text, data, _no_ocr)
    pages = len(text_layers.pages)
    screening = await _screened(name, text_layers, pages, deps)  # every page with a text layer, before any model
    notes = [f"document {name}: {gap}" for gap in screening.not_checked]
    if not text_layers.unread_pages:
        return await _from_text(_fenced(name, text_layers), deps), ExtractionMethod.TEXT, pages, notes, screening.score
    try:
        images = await asyncio.to_thread(page_images, data)
        unscreened = [f"document {name}: page {n} was read from its image by a vision model, so it could not be screened for planted instructions first" for n in text_layers.unread_pages]
        return await _from_images(images, deps), ExtractionMethod.VISION, pages, notes + unscreened, screening.score
    except LLMUnavailableError as vision_error:
        with_ocr = await asyncio.to_thread(extract_text, data, ocr.tesseract_text)  # the text layers, and OCR for the rest
        if not with_ocr.text:
            raise NotReadError(f"no vision model answered ({vision_error}) and OCR found no text") from vision_error
        screening = await _screened(name, with_ocr, pages, deps)  # the OCR text too, before the extraction model reads it
        notes = [f"document {name}: {gap}" for gap in screening.not_checked] + [f"document {name}: page {n} could not be read" for n in with_ocr.unread_pages]
        return await _from_text(_fenced(name, with_ocr), deps), ExtractionMethod.OCR, pages, notes, screening.score


async def _screened(name: str, read: DocumentText, pages: int, deps: Deps) -> Screening:
    """The text's screening; SuspectedInjectionError at or above the documents' threshold."""
    if not read.text.strip():
        return Screening(score=0.0)
    with span("injection screening", "guardrail", {"verikyb.document": name}) as traced:
        screening = await deps.injection.screen(read.text, sentences=True)
        record(traced, {"verikyb.injection_score": screening.score, "verikyb.not_checked": "; ".join(screening.not_checked) or None})
    if screening.score >= deps.thresholds.guardrails.document_injection_score:
        raise SuspectedInjectionError(screening, pages)
    return screening


def _no_ocr(image: bytes) -> None:
    """Text layers only: a page without one is found first, then read by a model or OCR."""
    return None


def _fenced(name: str, read: DocumentText) -> str:
    """Each page as its own data block, so the model can say which page a field is on."""
    return "\n".join(as_data(f"{name}, page {page.number}", page.text) for page in read.pages if page.text)


async def _from_text(text: str, deps: Deps) -> DocumentReading:
    messages = prompt_messages("document_extraction", text)
    return await complete_structured(deps.llm, ModelTask.EXTRACTION, messages, DocumentReading)


async def _from_images(images: list[bytes], deps: Deps) -> DocumentReading:
    parts: list[ChatCompletionTextObject | ChatCompletionImageObject] = [ChatCompletionTextObject(type="text", text="The document pages, in order:")]
    parts += [ChatCompletionImageObject(type="image_url", image_url={"url": image_data_url(image)}) for image in images]
    messages: list[AllMessageValues] = [{"role": "system", "content": load_prompt("document_extraction").render()}, ChatCompletionUserMessage(role="user", content=parts)]
    return await complete_structured(deps.llm, ModelTask.VISION, messages, DocumentReading)
