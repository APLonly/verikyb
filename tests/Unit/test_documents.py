"""Reading documents: text from every synthetic document, OCR for scanned pages, and a clear error
for a file that cannot be read. The synthetic documents are drawn into a temporary folder by the
generator itself, so the suite does not need `make data`."""

import base64
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pymupdf
import pytest
import yaml

from verikyb.ingestion import ocr
from verikyb.ingestion.parsers import UnreadableDocumentError, extract_text, image_data_url, media_type, page_images, pdf_page_images, pdf_pages
from verikyb.models import ExtractionMethod

SYNTHETIC = Path(__file__).resolve().parents[2] / "data" / "synthetic"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@pytest.fixture(scope="module")
def synthetic_documents(tmp_path_factory: pytest.TempPathFactory) -> list[dict[str, Any]]:
    """Every Indian demo company's documents, as `generate.py` draws them: a PDF and a scan each."""
    sys.path.insert(0, str(SYNTHETIC))
    try:
        from documents import render  # type: ignore[import-not-found]
        from spec import World  # type: ignore[import-not-found]
    finally:
        sys.path.remove(str(SYNTHETIC))
    world = World.model_validate(yaml.safe_load((SYNTHETIC / "companies.yaml").read_text("utf-8")))
    out = tmp_path_factory.mktemp("documents")
    drawn = [render(company, doc_type, out) | {"name": company.name, "dir": out} for company in world.india_companies for doc_type in company.documents]
    assert drawn
    return drawn


def fake_ocr(image: bytes) -> str:
    assert image.startswith(PNG_SIGNATURE)  # OCR is given an image, never a PDF
    return "TEXT READ FROM THE SCAN"


# Every synthetic document


def test_text_comes_out_of_every_synthetic_pdf(synthetic_documents: list[dict[str, Any]]) -> None:
    for document in synthetic_documents:
        read = extract_text((document["dir"] / document["pdf"]).read_bytes(), ocr=fake_ocr)

        assert [page.method for page in read.pages] == [ExtractionMethod.TEXT], document["pdf"]
        identifiers = [document["fields"][name] for name in ("cin", "gstin", "pan") if name in document["fields"]]
        assert identifiers, document["pdf"]
        assert all(identifier in read.text for identifier in identifiers), document["pdf"]
        assert read.unread_pages == []


def test_every_synthetic_scan_goes_to_ocr(synthetic_documents: list[dict[str, Any]]) -> None:
    for document in synthetic_documents:
        read = extract_text((document["dir"] / document["scan"]).read_bytes(), ocr=fake_ocr)

        assert [(page.number, page.method, page.text) for page in read.pages] == [(1, ExtractionMethod.OCR, "TEXT READ FROM THE SCAN")]


@pytest.mark.skipif(not ocr.tesseract_available(), reason="Tesseract is not installed")
def test_tesseract_reads_the_synthetic_scans(synthetic_documents: list[dict[str, Any]]) -> None:
    for document in synthetic_documents:
        read = extract_text((document["dir"] / document["scan"]).read_bytes())

        assert read.pages[0].method is ExtractionMethod.OCR, document["scan"]
        assert len(read.text) > 50, document["scan"]


# Scanned pages inside a PDF


def _pdf(*pages: str | bytes) -> bytes:
    """A PDF with a text page for each string and an image-only (scanned) page for each image."""
    pdf = pymupdf.open()
    for content in pages:
        page = pdf.new_page()
        if isinstance(content, str):
            page.insert_text((72, 72), content)
        else:
            page.insert_image(page.rect, stream=content)
    data: bytes = pdf.tobytes()
    pdf.close()
    return data


def test_only_the_scanned_pages_of_a_pdf_go_to_ocr(synthetic_documents: list[dict[str, Any]]) -> None:
    scan = (synthetic_documents[0]["dir"] / synthetic_documents[0]["scan"]).read_bytes()
    seen: list[bytes] = []

    def ocr_spy(image: bytes) -> str:
        seen.append(image)
        return fake_ocr(image)

    read = extract_text(_pdf("Certificate of Incorporation, page one of three.", scan, "Shareholding extract, page three of three."), ocr=ocr_spy)

    assert [page.method for page in read.pages] == [ExtractionMethod.TEXT, ExtractionMethod.OCR, ExtractionMethod.TEXT]
    assert len(seen) == 1
    assert read.pages[1].text == "TEXT READ FROM THE SCAN"


def test_a_page_with_only_a_stray_line_of_text_counts_as_scanned() -> None:
    read = extract_text(_pdf("Scan 1"), ocr=fake_ocr)  # a scanner's footer is not the page's text

    assert read.pages[0].method is ExtractionMethod.OCR


@pytest.mark.parametrize("answer", [None, "", "   \n"])
def test_a_page_ocr_cannot_read_is_reported_not_passed_off_as_blank(answer: str | None) -> None:
    read = extract_text(_pdf("A readable first page with enough text.", _png()), ocr=lambda image: answer)

    assert [page.method for page in read.pages] == [ExtractionMethod.TEXT, None]
    assert read.unread_pages == [2]
    assert read.text == "A readable first page with enough text."


# Files that cannot be read


def _png() -> bytes:
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 8, 8), 0)
    pixmap.clear_with(255)  # a new pixmap's memory is not cleared: the same image every time
    data: bytes = pixmap.tobytes("png")
    return data


def test_the_file_type_comes_from_the_bytes_not_the_name() -> None:
    assert media_type(_pdf("x")) == "application/pdf"
    assert media_type(_png()) == "image/png"
    assert media_type(b"\xff\xd8\xff\xe0JFIF") == "image/jpeg"


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"PK\x03\x04 a zip file", "not a PDF, PNG or JPEG"),
        (b"", "not a PDF, PNG or JPEG"),
        (b"%PDF-1.7 cut off in the middle", "a damaged PDF"),
    ],
)
def test_a_file_that_cannot_be_read_is_an_error_with_a_reason(data: bytes, reason: str) -> None:
    with pytest.raises(UnreadableDocumentError, match=reason):
        extract_text(data, ocr=fake_ocr)


def test_a_password_protected_pdf_is_an_error() -> None:
    pdf = pymupdf.open()
    pdf.new_page().insert_text((72, 72), "Confidential")
    locked = pdf.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner")

    with pytest.raises(UnreadableDocumentError, match="password-protected"):
        pdf_pages(locked)


def test_pages_render_as_png_images_for_a_vision_model() -> None:
    data = _pdf("one", "two", "three")

    assert len(pdf_page_images(data)) == 3
    assert len(pdf_page_images(data, [2])) == 1
    assert all(image.startswith(PNG_SIGNATURE) for image in page_images(data))
    assert page_images(_png()) == [_png()]  # an image is its own page


def test_images_become_data_urls() -> None:
    url = image_data_url(_png())

    assert url.startswith("data:image/png;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == _png()
    with pytest.raises(UnreadableDocumentError):
        image_data_url(b"GIF89a")


# Tesseract, through a stand-in executable on the PATH


@pytest.fixture
def fake_tesseract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A `tesseract` that reads stdin and behaves as FAKE_TESSERACT says: read, fail or hang."""
    script = tmp_path / "fake_tesseract.py"
    script.write_text(
        "import os, sys, time\n"
        "image = sys.stdin.buffer.read()\n"
        "mode = os.environ.get('FAKE_TESSERACT', 'read')\n"
        # Longer than the test's 1-second timeout. Short, because on Windows the .bat wrapper's
        # child keeps the pipes open until it exits; a real tesseract.exe has no wrapper.
        "if mode == 'hang': time.sleep(4)\n"
        "if mode == 'fail': sys.exit(1)\n"
        "assert sys.argv[1:] == ['stdin', 'stdout'], sys.argv\n"
        "sys.stdout.write(f'read {len(image)} bytes')\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        (tmp_path / "tesseract.bat").write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        launcher = tmp_path / "tesseract"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return tmp_path


def test_tesseract_reads_the_image_from_stdin(fake_tesseract: Path) -> None:
    assert ocr.tesseract_available()
    assert ocr.tesseract_text(b"image bytes") == "read 11 bytes"


@pytest.mark.parametrize("mode", ["fail", "hang"])
def test_tesseract_failing_or_hanging_gives_no_text(fake_tesseract: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("FAKE_TESSERACT", mode)
    monkeypatch.setattr(ocr, "TIMEOUT_SECONDS", 1)

    assert ocr.tesseract_text(b"image bytes") is None


def test_without_tesseract_there_is_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr.shutil, "which", lambda name: None)

    assert not ocr.tesseract_available()
    assert ocr.tesseract_text(b"image bytes") is None
