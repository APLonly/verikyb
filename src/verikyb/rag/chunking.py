"""Policy documents split into citable chunks.

The internal policy is split per rule (POL-6.1, ...), so a flag cites exactly the rule it applies;
each rule carries its section title, which helps retrieval. PDFs are split per page into passages
of a few paragraphs, keeping the page number for the citation.
"""

import re

_HEADING = re.compile(r"^#{1,6} ")
_SECTION = re.compile(r"^## (POL-\d+) (.+)$")
_RULE = re.compile(r"^(POL-\d+\.\d+) (.+)", re.DOTALL)
_SENTENCE_END = re.compile(r"(?<=[.;:!?])\s+")


def chunk_rules(markdown: str) -> list[tuple[str, str]]:
    """(rule ID, '<section>: <rule text>') for every rule. A paragraph after a rule (a list, say)
    belongs to it until the next rule or heading. A rule ID used twice is an error: citations
    would be ambiguous."""
    rules: dict[str, list[str]] = {}
    current: list[str] | None = None
    section = ""
    for paragraph in (part.strip() for part in markdown.split("\n\n")):
        if heading := _SECTION.match(paragraph):
            section, current = heading[2], None
        elif _HEADING.match(paragraph):
            section, current = "", None
        elif rule := _RULE.match(paragraph):
            if rule[1] in rules:
                raise ValueError(f"policy rule {rule[1]} is defined twice")
            current = rules[rule[1]] = [f"{section}: {rule[2]}" if section else rule[2]]
        elif current is not None and paragraph:
            current.append(paragraph)
    return [(rule_id, " ".join(" ".join(parts).split())) for rule_id, parts in rules.items()]


def chunk_pages(pages: list[str], size: int = 1200) -> list[tuple[int, str]]:
    """(page number, passage), packing whole paragraphs up to about `size` characters. A paragraph
    longer than `size` (PDF text often has no blank lines) is split between sentences, so no
    passage is too long for the embedding model to read whole."""
    chunks = []
    for number, text in enumerate(pages, start=1):
        passage = ""
        for paragraph in re.split(r"\n\s*\n", text):
            for piece in _pieces(" ".join(paragraph.split()), size):
                if passage and len(passage) + len(piece) + 1 > size:
                    chunks.append((number, passage))
                    passage = ""
                passage = f"{passage} {piece}".strip()
        if passage:
            chunks.append((number, passage))
    return chunks


def _pieces(paragraph: str, size: int) -> list[str]:
    """The paragraph whole, or, when it is longer than `size`, its sentences packed up to `size`.
    A single sentence longer than `size` stays whole: it is never cut mid-sentence."""
    if len(paragraph) <= size:
        return [paragraph] if paragraph else []
    pieces, piece = [], ""
    for sentence in _SENTENCE_END.split(paragraph):
        if piece and len(piece) + len(sentence) + 1 > size:
            pieces.append(piece)
            piece = ""
        piece = f"{piece} {sentence}".strip()
    return [*pieces, piece] if piece else pieces
