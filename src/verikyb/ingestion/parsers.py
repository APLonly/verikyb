"""Reading uploaded documents: each page's text, or images of the pages for a vision model or OCR.

PDF, PNG and JPEG are read (PyMuPDF; see docs/adr/0012 on its licence). `extract_text` is the
code-only path: a PDF page's text layer, and Tesseract OCR for a page that has none (a scan) or
for an image. A page nothing could read is reported, never passed off as blank. The calls block
(OCR can take a while), so async callers run them in a thread.
"""

import base64
from collections.abc import Callable, Sequence
from typing import Any, Literal

import pymupdf

from verikyb.ingestion.ocr import tesseract_text
from verikyb.models import DomainModel, ExtractionMethod

RENDER_DPI = 150  # enough for a vision model or OCR to read 9-point text
MIN_PAGE_TEXT = 20  # characters: a page whose text layer is shorter is treated as scanned
MediaType = Literal["application/pdf", "image/png", "image/jpeg"]
_SIGNATURES: dict[bytes, MediaType] = {b"%PDF-": "application/pdf", b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg"}


class UnreadableDocumentError(Exception):
    """Not a PDF, PNG or JPEG, a damaged file, or a password-protected PDF."""


class PageText(DomainModel):
    number: int  # from 1
    text: str
    method: ExtractionMethod | None  # how the text was read; None: it could not be


class DocumentText(DomainModel):
    pages: list[PageText]

    @property
    def text(self) -> str:
        return "\n\n".join(page.text for page in self.pages if page.text)

    @property
    def unread_pages(self) -> list[int]:
        return [page.number for page in self.pages if page.method is None]


def media_type(data: bytes) -> MediaType:
    """What the file is, from its first bytes, never from its name or the uploader's claim."""
    for signature, kind in _SIGNATURES.items():
        if data.startswith(signature):
            return kind
    raise UnreadableDocumentError("not a PDF, PNG or JPEG file")


def pdf_pages(data: bytes) -> list[str]:
    """The text layer of each page; empty strings for a scanned PDF."""
    with _open_pdf(data) as pdf:
        return [page.get_text() for page in pdf]


def pdf_page_images(data: bytes, pages: Sequence[int] | None = None) -> list[bytes]:
    """PNG images of the given pages (numbered from 1), or of every page."""
    with _open_pdf(data) as pdf:
        numbers = pages if pages is not None else range(1, pdf.page_count + 1)
        return [pdf[number - 1].get_pixmap(dpi=RENDER_DPI).tobytes("png") for number in numbers]


def page_images(data: bytes) -> list[bytes]:
    """Every page as an image: an uploaded image is its own single page."""
    return pdf_page_images(data) if media_type(data) == "application/pdf" else [data]


def image_data_url(image: bytes) -> str:
    """The image as a `data:` URL, the form vision models accept."""
    return f"data:{media_type(image)};base64,{base64.b64encode(image).decode()}"


def extract_text(data: bytes, ocr: Callable[[bytes], str | None] = tesseract_text) -> DocumentText:
    """Each page's text: the PDF text layer where there is one, OCR for the other pages."""
    if media_type(data) != "application/pdf":
        return DocumentText(pages=[_ocr_page(1, data, ocr)])
    layers = pdf_pages(data)
    scanned = [number for number, text in enumerate(layers, start=1) if len(text.strip()) < MIN_PAGE_TEXT]
    images = dict(zip(scanned, pdf_page_images(data, scanned), strict=True))
    return DocumentText(pages=[_ocr_page(number, images[number], ocr) if number in images else PageText(number=number, text=text.strip(), method=ExtractionMethod.TEXT) for number, text in enumerate(layers, start=1)])


def _ocr_page(number: int, image: bytes, ocr: Callable[[bytes], str | None]) -> PageText:
    text = (ocr(image) or "").strip()
    return PageText(number=number, text=text, method=ExtractionMethod.OCR if text else None)


def _open_pdf(data: bytes) -> Any:
    """The open PDF; PyMuPDF 2 ships no type hints, hence `Any`."""
    if media_type(data) != "application/pdf":
        raise UnreadableDocumentError("not a PDF")
    try:
        pdf: Any = pymupdf.open(stream=data, filetype="pdf")  # type: ignore[no-untyped-call]
    except pymupdf.FileDataError as error:
        raise UnreadableDocumentError(f"a damaged PDF ({error})") from error
    if pdf.needs_pass:
        pdf.close()
        raise UnreadableDocumentError("a password-protected PDF")
    return pdf
