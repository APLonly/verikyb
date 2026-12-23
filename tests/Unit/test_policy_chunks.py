import re
import shutil
from pathlib import Path

import pymupdf
import pytest

from verikyb.config import PolicyCorpus, load_policy_corpus
from verikyb.rag.chunking import chunk_pages, chunk_rules
from verikyb.rag.corpus import load_policy_chunks, missing_documents

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "config" / "policies" / "internal_risk_policy.md"

RULES = """# Policy

## 5. Definitions

POL-0.1 is not a rule: it sits outside a POL section, but it is still a rule ID.

## POL-2 Ownership structure

POL-2.1 Circular ownership is a high-risk
indicator.

POL-2.2 Layers must be documented, including:

- the owner of each layer
- the evidence for it

## 6. Record keeping

Records are kept for five years.
"""


def test_each_rule_is_one_chunk_with_its_section_title() -> None:
    chunks = dict(chunk_rules(RULES))

    assert chunks["POL-2.1"] == "Ownership structure: Circular ownership is a high-risk indicator."
    assert chunks["POL-2.2"] == "Ownership structure: Layers must be documented, including: - the owner of each layer - the evidence for it"


def test_a_heading_ends_a_rule_and_its_section() -> None:
    chunks = dict(chunk_rules(RULES))

    assert "five years" not in chunks["POL-2.2"]  # the next heading ended it
    assert chunks["POL-0.1"].startswith("is not a rule")  # no section title outside a POL section


def test_a_rule_id_used_twice_is_an_error() -> None:
    with pytest.raises(ValueError, match=r"POL-2\.1 is defined twice"):
        chunk_rules("## POL-2 Ownership\n\nPOL-2.1 One.\n\nPOL-2.1 Two.")


def test_every_rule_of_the_internal_policy_is_one_chunk() -> None:
    text = POLICY.read_text(encoding="utf-8")
    rule_ids = re.findall(r"^(POL-\d+\.\d+) ", text, flags=re.MULTILINE)

    chunks = chunk_rules(text)

    assert [rule_id for rule_id, _ in chunks] == rule_ids
    assert dict(chunks)["POL-2.1"].startswith("Ownership structure: Circular ownership")


def test_pages_are_packed_into_passages_of_whole_paragraphs() -> None:
    page = "\n\n".join(f"Paragraph {n} " + "word " * 40 for n in range(6))  # about 210 characters each

    chunks = chunk_pages([page, "Second page."], size=500)

    assert [number for number, _ in chunks] == [1, 1, 1, 2]
    assert all(len(text) <= 500 for _, text in chunks)
    assert chunks[0][1].startswith("Paragraph 0")
    assert "Paragraph 1" in chunks[0][1]  # two whole paragraphs share the first passage
    assert chunks[-1] == (2, "Second page.")


def test_a_paragraph_too_long_for_one_passage_is_split_between_sentences() -> None:
    """PDF text often has single line breaks only, so a whole page arrives as one paragraph."""
    page = "\n".join(f"Sentence {n} is about beneficial ownership." for n in range(60))

    chunks = chunk_pages([page], size=300)

    assert len(chunks) > 1
    assert all(len(text) <= 300 for _, text in chunks)
    assert all(text.endswith(".") for _, text in chunks)  # never cut mid-sentence
    assert " ".join(text for _, text in chunks) == " ".join(page.split())  # nothing lost


def test_a_blank_page_gives_no_passage() -> None:
    assert chunk_pages(["", "   \n\n  "]) == []


# The corpus


def test_the_internal_policy_loads_as_rule_chunks_where_only_the_config_is(config_dir: Path, tmp_path: Path) -> None:
    """As in production's image, which holds the code and config/ and nothing of data/."""
    shutil.copytree(config_dir, tmp_path / "config")
    corpus = load_policy_corpus(tmp_path / "config")

    chunks = load_policy_chunks(corpus, tmp_path)  # no regulator PDFs downloaded here

    rule = next(chunk for chunk in chunks if chunk.chunk_id == "verikyb-internal-risk-policy#POL-6.1")
    assert rule.jurisdictions == ["GB", "IN"]
    assert rule.page is None
    assert {chunk.document_id for chunk in chunks} == {"verikyb-internal-risk-policy"}
    assert {document.id for document in missing_documents(corpus, tmp_path)} == {"fatf-bo-legal-persons-2023", "rbi-kyc-master-direction"}


def test_a_policy_kept_in_the_repository_must_be_there(config_dir: Path, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="verikyb-internal-risk-policy should be in the repository"):
        load_policy_chunks(load_policy_corpus(config_dir), tmp_path)


def test_a_downloaded_pdf_is_chunked_per_page(tmp_path: Path) -> None:
    pdf = pymupdf.open()
    for text in ("Customer due diligence applies to legal persons.", "Beneficial owners must be identified."):
        pdf.new_page().insert_text((72, 72), text)
    pdf.save(tmp_path / "guidance.pdf")
    pdf.close()
    corpus = PolicyCorpus.model_validate({"documents": [{"id": "fatf", "title": "FATF guidance", "jurisdiction": "international", "path": "guidance.pdf", "page": "https://example.org"}]})

    chunks = load_policy_chunks(corpus, tmp_path)

    assert [(c.chunk_id, c.page, c.jurisdictions) for c in chunks] == [("fatf#p1-0", 1, ["international"]), ("fatf#p2-1", 2, ["international"])]
    assert chunks[1].text == "Beneficial owners must be identified."
