"""The due diligence report as a PDF, built with ReportLab from the same `ReportView` as the page.

Every page carries the request ID, whether the decision has been made, the version and the page
number. Text from documents and models is escaped, never read as
markup: ReportLab paragraphs understand tags like <b>, so unescaped data could inject formatting.

The PDF's standard font covers Western European text only. A letter it lacks is printed without
its accent where that is enough (Ō as O), and the rupee sign as INR; anything else as "?", and the
report then says so, so a character is never silently swapped for another.
"""

import io
import unicodedata
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Flowable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from reportlab.platypus.doctemplate import BaseDocTemplate

from verikyb.reports.render import ReportView

INK, BRAND, TEXT, MUTED = colors.HexColor("#14213d"), colors.HexColor("#1d4ed8"), colors.HexColor("#1f2937"), colors.HexColor("#4b5868")
LINE, SOFT = colors.HexColor("#dfe5ee"), colors.HexColor("#f4f6fa")
RISK = {"high": "#a51d1d", "medium": "#8a4b06", "low": "#116631"}  # beside the word, never instead of it
STYLES = getSampleStyleSheet()
BODY = ParagraphStyle("body", parent=STYLES["BodyText"], fontSize=9.5, leading=13.5, textColor=TEXT)
SMALL = ParagraphStyle("small", parent=BODY, fontSize=8, leading=10.5, textColor=MUTED)
TITLE = ParagraphStyle("title", parent=STYLES["Title"], fontSize=20, leading=25, alignment=0, spaceAfter=2, textColor=INK)
HEADING = ParagraphStyle("heading", parent=STYLES["Heading2"], fontSize=13, leading=16, spaceBefore=2, spaceAfter=4, textColor=INK)
HEAD = ParagraphStyle("head", parent=BODY, fontName="Helvetica-Bold", fontSize=8.5, leading=11, textColor=INK)
SUMMARY = ParagraphStyle("summary", parent=BODY, fontSize=10.5, leading=15.5, backColor=SOFT, borderPadding=8, spaceBefore=12, spaceAfter=12)
CELLS = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]
GRID = TableStyle([*CELLS, ("LINEBELOW", (0, 0), (-1, -1), 0.5, LINE), ("BACKGROUND", (0, 0), (-1, 0), SOFT), ("LINEABOVE", (0, 0), (-1, 0), 1.25, BRAND)])
MARGIN = 18 * mm
FONT_ENCODING = "cp1252"  # what the standard PDF fonts can show
SPELLED = {"₹": "INR "}
UNPRINTABLE = "?"


def report_pdf(view: ReportView) -> bytes:
    """The PDF of a written report (a view with `written` false has nothing to print)."""
    if not view.written:
        raise ValueError(f"{view.request_id} has no report to print yet")
    printer = _Printer()
    story = _story(view, printer)
    if printer.replaced:
        story += [Spacer(1, 4 * mm), Paragraph(f"Characters this PDF cannot show are printed as {UNPRINTABLE}; the report page shows them.", SMALL)]
    buffer = io.BytesIO()
    document = SimpleDocTemplate(buffer, pagesize=A4, title=f"{view.request_id} due diligence report", author="VeriKYB", leftMargin=MARGIN, rightMargin=MARGIN, topMargin=20 * mm, bottomMargin=MARGIN)

    def decorate(canvas: Canvas, doc: BaseDocTemplate) -> None:
        canvas.saveState()
        canvas.setFillColor(INK)
        canvas.rect(0, A4[1] - 9 * mm, A4[0], 9 * mm, stroke=0, fill=1)
        canvas.setFillColor(colors.white)
        canvas.setFont("Helvetica-Bold", 9)
        canvas.drawString(MARGIN, A4[1] - 6 * mm, "VeriKYB")
        canvas.setFont("Helvetica", 8)
        canvas.drawRightString(A4[0] - MARGIN, A4[1] - 6 * mm, "Due diligence report")
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 10 * mm, f"{view.request_id}  |  {'Awaiting a decision' if view.is_draft else 'Submitted'}  |  version {view.version}")
        canvas.drawRightString(A4[0] - MARGIN, 10 * mm, f"Page {doc.page}")
        canvas.restoreState()

    document.build(story, onFirstPage=decorate, onLaterPages=decorate)
    return buffer.getvalue()


class _Printer:
    """Turns data into paragraph markup: escaped, and in characters the font can show."""

    def __init__(self) -> None:
        self.replaced = False

    def __call__(self, value: object) -> str:
        return escape("".join(self._char(c) for c in str(value)))

    def _char(self, char: str) -> str:
        if _printable(char):
            return char
        if char in SPELLED:
            return SPELLED[char]
        plain = "".join(c for c in unicodedata.normalize("NFKD", char) if not unicodedata.combining(c))
        if plain and all(_printable(c) for c in plain):
            return plain
        self.replaced = True
        return UNPRINTABLE


def _printable(char: str) -> bool:
    try:
        char.encode(FONT_ENCODING)
    except UnicodeEncodeError:
        return False
    return True


def _story(view: ReportView, text: _Printer) -> list[Flowable]:
    story: list[Flowable] = [Paragraph(text(view.customer_name), TITLE), _details(view, text), Paragraph(f"<b>{text(view.state)}</b>", BODY)]
    if view.decided_by:
        story.append(Paragraph(text(view.decided_by), BODY))
    if view.real_firm:
        story.append(Paragraph("Real firm: automated signals, not findings.", BODY))
    story += [*_heading("Summary"), Paragraph(text(view.summary), SUMMARY)]
    for section in view.sections:
        story += [*_heading(section.title), *_bullets([f"{text(c.text)} {_cites(c.evidence_ids, text) if c.evidence_ids else '<font color="red">unsupported</font>'}" for c in section.claims])]
    story += _heading("Risk flags")
    story.append(Paragraph(f"Suggested tier from the rules engine: {_risk(view.suggested_risk)}", BODY))
    if view.flags:
        rows = [[_risk(f.severity), f"{text(f.title)} {_cites(f.evidence_ids, text)}", _rule(f.rule_id, text), text(", ".join(f.policy)), text(f.status)] for f in view.flags]
        story.append(_table([["Severity", "Flag", "Rule", "Policy", "Status"], *rows], [18 * mm, 62 * mm, 32 * mm, 32 * mm, 30 * mm]))
    else:
        story.append(Paragraph("No rule raised a flag.", BODY))
    if view.insights:
        lines = [f"<b>{text(i.kind)}</b> {text(i.text)} {_cites(i.evidence_ids, text)}" + (f'<br/><font size="7.5">Figures: {text(i.figures)}</font>' if i.figures else "") for i in view.insights]
        story += [*_heading("Insights"), *_bullets(lines)]
    if view.answers:
        rows = [[text(a.question), f"{text(a.value)} {_cites(a.evidence_ids, text)}", text(a.status)] for a in view.answers]
        story += [*_heading("KYB questionnaire"), _table([["Question", "Answer", "How it was answered"], *rows], [56 * mm, 78 * mm, 40 * mm])]
    for group in view.notes:
        story += [*_heading(group.title), *_bullets([text(line) for line in group.lines])]
    story += _heading("Evidence cited")
    for e in view.evidence:
        found = f"{text(e.locator)}, retrieved {text(e.retrieved)}" if e.retrieved else "no record"
        story.append(Paragraph(f"<b>{text(e.evidence_id)}</b> ({text(e.source)}; {found}): {text(e.excerpt)}", SMALL))
    return story


def _details(view: ReportView, text: _Printer) -> Table:
    rows = [
        ["Request", view.request_id, "Version", f"{view.version}, {view.generated}"],
        ["Company number", view.company_number or "no company number", "Jurisdiction", view.jurisdiction],
    ]
    return _table([[text(cell) for cell in row] for row in rows], [32 * mm, 50 * mm, 26 * mm, 66 * mm], header=False)


def _bullets(lines: list[str]) -> list[Flowable]:
    """`lines` are markup already: callers escape text that came from data."""
    return [Paragraph(f"&bull; {line}", BODY) for line in lines]


def _heading(title: str) -> list[Flowable]:
    return [Spacer(1, 4 * mm), Paragraph(escape(title), HEADING)]


def _table(rows: list[list[str]], widths: list[float] | None = None, header: bool = True) -> Table:
    """Cells are markup: callers escape text that came from data. A header row repeats on each page."""
    table = Table([[Paragraph(cell, HEAD if header and number == 0 else BODY) for cell in row] for number, row in enumerate(rows)], colWidths=widths, repeatRows=1 if header else 0)
    table.setStyle(GRID if header else TableStyle(CELLS))
    return table


def _risk(level: str | None) -> str:
    return f'<font color="{RISK[level]}"><b>{level} risk</b></font>' if level else "risk pending"


def _rule(rule_id: str, text: _Printer) -> str:
    """The rule's ID on a line for each of its halves: whole, it is cut wherever the column ends."""
    return f'<font size="8">{text(rule_id).replace(".", ".<br/>", 1)}</font>'


def _cites(evidence_ids: list[str], text: _Printer) -> str:
    return f'<font size="7" color="dimgrey">[{text(", ".join(evidence_ids))}]</font>' if evidence_ids else ""
