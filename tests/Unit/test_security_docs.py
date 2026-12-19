"""The threat model and the failure taxonomy (docs/) kept true to the code: every threat names a
defence, the files that implement it (which must exist) and the risk that remains; the taxonomy
describes exactly the failure categories the evaluations count, and every failure says what the
person using VeriKYB sees."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
THREATS = ROOT / "docs" / "threat-model.md"
FAILURES = ROOT / "docs" / "failure-taxonomy.md"
STRIDE = ("Spoofing", "Tampering", "Repudiation", "Information disclosure", "Denial of service", "Elevation")


def table(document: Path, heading: str) -> list[list[str]]:
    """The rows of the first table under `heading`, each a list of its cells, without the header."""
    text = document.read_text(encoding="utf-8")
    section = text.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]
    lines = [line for line in section.splitlines() if line.startswith("|")]
    assert len(lines) > 2, f"{document.name}: no table under '{heading}'"
    return [[cell.strip() for cell in line.strip().strip("|").split(" | ")] for line in lines[2:]]


def counted_categories() -> set[str]:
    """Every category `evals/run_evals.py` records a failure under."""
    source = (ROOT / "evals" / "run_evals.py").read_text(encoding="utf-8")
    return set(re.findall(r'\.fail\("([^"]+)"', source)) | set(re.findall(r'failures\.setdefault\("([^"]+)"', source))


def where(path: str) -> Path:
    """A path from the "Where" column: under src/verikyb/ unless it starts with a top-level name."""
    return ROOT / path if (ROOT / path.split("/")[0]).exists() else ROOT / "src" / "verikyb" / path


THREAT_ROWS = table(THREATS, "Threats, defences and what remains")


def test_threats_are_numbered_in_order_and_complete() -> None:
    assert [row[0] for row in THREAT_ROWS] == [str(n) for n in range(1, len(THREAT_ROWS) + 1)]
    assert all(len(row) == 5 for row in THREAT_ROWS), [row[0] for row in THREAT_ROWS if len(row) != 5]


@pytest.mark.parametrize("row", THREAT_ROWS, ids=lambda row: f"threat-{row[0]}")
def test_each_threat_names_its_defence_and_the_risk_that_remains(row: list[str]) -> None:
    number, threat, defence, places, remains = row
    assert any(f"**{kind}" in threat for kind in STRIDE), f"threat {number} has no STRIDE class"
    assert len(defence) > 20, f"threat {number} names no defence"
    assert len(remains) > 20, f"threat {number} names no remaining risk"
    assert re.findall(r"`([^`]+)`", places), f"threat {number} names no file"


@pytest.mark.parametrize("row", THREAT_ROWS, ids=lambda row: f"threat-{row[0]}")
def test_the_files_named_for_each_threat_exist(row: list[str]) -> None:
    missing = [path for path in re.findall(r"`([^`]+)`", row[3]) if not where(path).is_file()]
    assert not missing, f"threat {row[0]} names files that do not exist: {missing}"


def test_every_stride_class_is_covered() -> None:
    threats = " ".join(row[1] for row in THREAT_ROWS)
    assert [kind for kind in STRIDE if kind not in threats] == []


def test_the_taxonomy_describes_exactly_the_categories_the_evaluations_count() -> None:
    described = {row[0].casefold() for row in table(FAILURES, "Failures the evaluations count")}
    counted = counted_categories()
    assert counted, "no failure categories found in evals/run_evals.py"
    assert described == counted, f"not described: {sorted(counted - described)}; not counted: {sorted(described - counted)}"


@pytest.mark.parametrize(("heading", "cells"), [("Failures the evaluations count", 6), ("Failures at run time", 4)])
def test_each_failure_names_what_the_user_sees(heading: str, cells: int) -> None:
    rows = table(FAILURES, heading)
    assert all(len(row) == cells for row in rows), [row[0] for row in rows if len(row) != cells]
    assert [row[0] for row in rows if len(row[-1]) < 20] == [], "these name nothing the user sees"
