"""Write the documentation as a formatted PDF."""
from __future__ import annotations

import os
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    PageBreak,
    PageTemplate,
    Paragraph,
    Preformatted,
    Spacer,
    Table,
    TableStyle,
)
from reportlab.platypus.tableofcontents import TableOfContents

from .document import Document, yes_no
from .model import key

_NAVY = colors.HexColor("#1F3A5F")
_MARGIN = 15 * mm
_WIDTH = landscape(A4)[0] - 2 * _MARGIN


def _fonts() -> tuple[str, str, str]:
    """Windows fonts cover non-English names; fall back to the PDF built-ins."""
    folder = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    files = {"Body": "segoeui.ttf", "BodyBold": "segoeuib.ttf", "Code": "consola.ttf"}
    if not all((folder / f).is_file() for f in files.values()):
        return "Helvetica", "Helvetica-Bold", "Courier"
    for name, file in files.items():
        pdfmetrics.registerFont(TTFont(name, str(folder / file)))
    return "Body", "BodyBold", "Code"


class _Template(BaseDocTemplate):
    def __init__(self, path: Path, title: str, font: str):
        super().__init__(
            str(path),
            pagesize=landscape(A4),
            title=title,
            leftMargin=_MARGIN,
            rightMargin=_MARGIN,
            topMargin=_MARGIN,
            bottomMargin=_MARGIN,
        )
        self._footer = (title, font)
        frame = Frame(_MARGIN, _MARGIN, self.width, self.height, leftPadding=0, rightPadding=0)
        self.addPageTemplates(PageTemplate(id="page", frames=[frame], onPage=self._draw_footer))

    def _draw_footer(self, canvas, _):
        title, font = self._footer
        canvas.saveState()
        canvas.setFont(font, 8)
        canvas.setFillColor(colors.grey)
        canvas.drawString(_MARGIN, 8 * mm, title)
        canvas.drawRightString(landscape(A4)[0] - _MARGIN, 8 * mm, f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    def beforeDocument(self):
        self._headings = 0

    def afterFlowable(self, flowable):
        level = {"H1": 0, "H2": 1}.get(getattr(getattr(flowable, "style", None), "name", ""))
        if level is not None:
            self._headings += 1
            text, anchor = flowable.getPlainText(), f"heading{self._headings}"
            self.canv.bookmarkPage(anchor)
            self.canv.addOutlineEntry(text, anchor, level, closed=level == 0)
            self.notify("TOCEntry", (level, escape(text), self.page, anchor))


def export_pdf(doc: Document, path: Path) -> None:
    body, bold, code = _fonts()
    text = ParagraphStyle("Text", fontName=body, fontSize=9, leading=12)
    cell = ParagraphStyle("Cell", parent=text, fontSize=8, leading=10, splitLongWords=1)
    head = ParagraphStyle("Head", parent=cell, fontName=bold, textColor=colors.white)
    h1 = ParagraphStyle(
        "H1", fontName=bold, fontSize=16, leading=20, textColor=_NAVY, spaceBefore=14, spaceAfter=6, keepWithNext=1
    )
    h2 = ParagraphStyle("H2", parent=h1, fontSize=12, leading=15, spaceBefore=10, spaceAfter=4)
    h3 = ParagraphStyle("H3", parent=h1, fontSize=9.5, leading=12, spaceBefore=8, spaceAfter=3)
    dax = ParagraphStyle(
        "Dax", fontName=code, fontSize=8, leading=10, leftIndent=6, backColor=colors.HexColor("#F3F5F8"), borderPadding=4
    )

    def grid(headers: list[str], rows: list[tuple], widths: list[float]):
        """Table whose widths are given as proportions of the page."""
        if not rows:
            return Paragraph("None found.", text)
        data = [[Paragraph(escape(h), head) for h in headers]]
        data += [[Paragraph(escape(str(v)).replace("\n", "<br/>"), cell) for v in row] for row in rows]
        total = sum(widths)
        table = Table(data, colWidths=[_WIDTH * w / total for w in widths], repeatRows=1, splitInRow=1)
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), _NAVY),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7F8FA")]),
                    ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#D5DAE1")),
                ]
            )
        )
        return table

    def dax_block(expression: str) -> list:
        clean = expression.strip("\r\n").replace("\r\n", "\n").replace("\t", "    ")
        return [Spacer(1, 4), Preformatted(clean, dax, maxLineLength=150, newLineChars=""), Spacer(1, 8)]

    def status(table: str, name: str) -> str:
        return doc.usage[key(table, name)].status

    quality_widths = {
        "Data Quality": [3, 1, 1.2, 1.4, 1.5, 1.4, 1.5, 1.4, 1.5],
        "Validation Results": [1, 2.5, 1.6, 2, 5],
        "Quality History": [2, 1, 1.5, 1, 1, 1.5],
    }
    contents = TableOfContents()
    contents.levelStyles = [
        ParagraphStyle("Toc1", parent=text, fontName=bold, spaceBefore=4),
        ParagraphStyle("Toc2", parent=text, leftIndent=12),
    ]
    story = [
        Paragraph(escape(doc.model.name), ParagraphStyle("Title", parent=h1, fontSize=24, leading=30)),
        Paragraph("Power BI model documentation", text),
        Spacer(1, 10),
        grid(["Item", "Value"], doc.summary(), [1, 2]),
        PageBreak(),
        Paragraph("Contents", ParagraphStyle("ContentsTitle", parent=h1)),
        contents,
        PageBreak(),
        Paragraph("Health check", h1),
        Paragraph(escape(doc.health_basis), text),
        Spacer(1, 6),
        grid(
            ["Severity", "Area", "Item", "Problem", "Why it matters", "How to fix"],
            [(f.severity, f.area, f.item, f.problem, f.why, f.fix) for f in doc.health],
            [1.3, 1.5, 3, 4.5, 3.5, 3.5],
        ),
        Paragraph("Data quality", h1),
        *[
            part
            for s in doc.sections()
            if s.title in quality_widths and (s.rows or s.title == "Data Quality")
            for part in (
                Paragraph(s.title, h3),
                Paragraph(escape(s.note), text),
                Spacer(1, 6),
                grid(s.headers, s.rows, quality_widths[s.title]),
            )
        ],
        Paragraph("Relationships", h1),
        grid(
            ["From", "To", "Cardinality", "Filter direction", "Active"],
            [
                (
                    f"{r.from_table}[{r.from_column}]",
                    f"{r.to_table}[{r.to_column}]",
                    r.cardinality,
                    r.direction,
                    yes_no(r.active),
                )
                for r in doc.model.user_relationships
            ],
            [4, 4, 2, 2, 1],
        ),
        Paragraph("Tables", h1),
    ]
    for t in doc.model.user_tables:
        visibility = "hidden" if t.hidden else "visible"
        facts = f"Type: {t.kind}, {visibility}. Columns: {len(t.columns)}. Measures: {len(t.measures)}. {t.description}"
        story += [Paragraph(escape(t.name), h2), Paragraph(escape(facts), text), Spacer(1, 4)]
        if t.expression:
            story += dax_block(t.expression)
        if t.columns:
            rows = [
                (c.name, c.data_type, yes_no(c.hidden), c.format, c.summarize_by, status(t.name, c.name), c.description)
                for c in t.columns
            ]
            headers = ["Column", "Data type", "Hidden", "Format", "Summarize by", "Usage", "Description"]
            story.append(grid(headers, rows, [3, 1.3, 1, 2.2, 1.6, 2.2, 3]))
        for c in t.columns:
            if c.expression:
                story += [Paragraph(f"Calculated column: {escape(c.name)}", h3), *dax_block(c.expression)]
        for h in t.hierarchies:
            story += [Paragraph(f"Hierarchy: {escape(h.name)}", h3), Paragraph(escape(" > ".join(h.levels)), text)]
        for m in t.measures:
            details = [
                f"Format: {m.format}" if m.format else "",
                f"Folder: {m.folder}" if m.folder else "",
                "Hidden" if m.hidden else "",
                status(t.name, m.name),
                m.description,
            ]
            story += [
                Paragraph(f"Measure: {escape(m.name)}", h3),
                Paragraph(escape(" | ".join(d for d in details if d)), text),
                *dax_block(m.expression),
            ]
    if doc.model.role_filters:
        story.append(Paragraph("Row-level security", h1))
        for f in doc.model.role_filters:
            story += [Paragraph(escape(f"{f.role}: {f.table}"), h3), *dax_block(f.expression)]
    story += [
        Paragraph("Potentially unused fields", h1),
        Paragraph(escape(doc.usage_basis), text),
        Spacer(1, 6),
        grid(
            ["Type", "Table", "Name", "Status", "Size (KB)", "Used by"],
            [
                (u.type, u.field.table, u.field.name, u.status, doc.size_kb(u.field), "\n".join(u.used_by))
                for u in doc.review
            ],
            [1, 2.5, 3, 2.5, 1.2, 4],
        ),
        Paragraph("Naming issues", h1),
        grid(
            ["Type", "Table", "Name", "Issue", "Suggested name"],
            [(i.type, i.table, i.name, i.issue, i.suggestion) for i in doc.naming],
            [1, 2.5, 3, 3, 3],
        ),
    ]
    if doc.missing:
        story += [
            Paragraph("Report fields missing from the model", h1),
            grid(["Table", "Field", "Used in"], doc.missing, [2, 2, 4]),
        ]
    _Template(path, f"{doc.model.name} model documentation", body).multiBuild(story)
