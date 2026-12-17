"""The due diligence report as a PDF, built with ReportLab from the same `ReportView` as the page.

Every page carries the request ID, the draft state, the version and the page number; a draft is
watermarked DRAFT across every page. Text from documents and models is escaped, never read as
markup: ReportLab paragraphs understand tags like <b>, so unescaped data could inject formatting.

The PDF's standard font covers Western European text only. A letter it lacks is printed without
its accent where that is enough (Ō as O); anything else as "?", and the report then says so, so a
character is never silently swapped for another.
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

STYLES = getSampleStyleSheet()
BODY = ParagraphStyle("body", parent=STYLES["BodyText"], fontSize=9, leading=12)
SMALL = ParagraphStyle("small", parent=BODY, fontSize=7.5, leading=9.5, textColor=colors.dimgrey)
GRID = TableStyle([("GRID", (0, 0), (-1, -1), 0.25, colors.lightgrey), ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke), ("VALIGN", (0, 0), (-1, -1), "TOP")])
MARGIN = 18 * mm
FONT_ENCODING = "cp1252"  # what the standard PDF fonts can show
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
        canvas.saveState()  # so the watermark's rotation does not leak into the content
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.dimgrey)
        canvas.drawString(MARGIN, 10 * mm, f"{view.request_id}  |  {'DRAFT' if view.is_draft else 'Submitted'}  |  version {view.version}")
        canvas.drawRightString(A4[0] - MARGIN, 10 * mm, f"Page {doc.page}")
        if view.is_draft:
            canvas.setFont("Helvetica-Bold", 90)
            canvas.setFillColor(colors.Color(0.8, 0.1, 0.1, alpha=0.12))
            canvas.translate(A4[0] / 2, A4[1] / 2)
            canvas.rotate(45)
            canvas.drawCentredString(0, 0, "DRAFT")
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
    story: list[Flowable] = [Paragraph(text(view.customer_name), STYLES["Title"]), _details(view, text), Paragraph(f"<b>{text(view.state)}</b>", BODY)]
    if view.decided_by:
        story.append(Paragraph(text(view.decided_by), BODY))
    if view.real_firm:
        story.append(Paragraph("Real firm: automated signals, not findings.", BODY))
    story += [*_heading("Summary"), Paragraph(text(view.summary), BODY)]
    for section in view.sections:
        story += [*_heading(section.title), *_bullets([f"{text(c.text)} {_cites(c.evidence_ids, text) if c.evidence_ids else '<font color="red">unsupported</font>'}" for c in section.claims])]
    story += _heading("Risk flags")
    story.append(Paragraph(f"Suggested tier from the rules engine: {text(f'{view.suggested_risk} risk' if view.suggested_risk else 'risk pending')}", BODY))
    if view.flags:
        rows = [[text(f"{f.severity} risk"), f"{text(f.title)} {_cites(f.evidence_ids, text)}", text(f.rule_id), text(", ".join(f.policy)), text(f.status)] for f in view.flags]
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
    return _table([[text(cell) for cell in row] for row in rows], header=False)


def _bullets(lines: list[str]) -> list[Flowable]:
    """`lines` are markup already: callers escape text that came from data."""
    return [Paragraph(f"&bull; {line}", BODY) for line in lines]


def _heading(title: str) -> list[Flowable]:
    return [Spacer(1, 4 * mm), Paragraph(escape(title), STYLES["Heading2"])]


def _table(rows: list[list[str]], widths: list[float] | None = None, header: bool = True) -> Table:
    """Cells are markup: callers escape text that came from data. A header row repeats on each page."""
    table = Table([[Paragraph(cell, BODY) for cell in row] for row in rows], colWidths=widths, repeatRows=1 if header else 0)
    table.setStyle(GRID if header else TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    return table


def _cites(evidence_ids: list[str], text: _Printer) -> str:
    return f'<font size="7" color="dimgrey">[{text(", ".join(evidence_ids))}]</font>' if evidence_ids else ""
