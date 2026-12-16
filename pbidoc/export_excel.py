"""Write the documentation as an Excel workbook, one sheet per topic."""
from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .document import Document

_HEADER_FILL = PatternFill("solid", fgColor="1F3A5F")
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_MAX_CELL = 32767  # Excel's limit


def _write(sheet, row: int, column: int, value) -> None:
    if isinstance(value, str):
        value = ILLEGAL_CHARACTERS_RE.sub("", value)[:_MAX_CELL]
    cell = sheet.cell(row, column, value)
    if isinstance(value, str):
        cell.data_type = "s"  # keep text such as "=SUM(...)" from becoming a formula
    cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)


def _sheet(book: Workbook, title: str, headers: list[str], rows: list[tuple], note: str = "") -> None:
    sheet = book.create_sheet(title)
    top = 1
    if note:
        sheet.cell(1, 1, note).font = Font(italic=True, color="555555")
        top = 3
    for c, header in enumerate(headers, 1):
        cell = sheet.cell(top, c, header)
        cell.fill, cell.font = _HEADER_FILL, _HEADER_FONT
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        longest = max((len(line) for r in rows for line in str(r[c - 1]).splitlines()), default=0)
        sheet.column_dimensions[get_column_letter(c)].width = min(max(len(header), longest) + 4, 70)
    for r, row in enumerate(rows, top + 1):
        for c, value in enumerate(row, 1):
            _write(sheet, r, c, value)
    sheet.freeze_panes = sheet.cell(top + 1, 1)
    if rows:
        sheet.auto_filter.ref = f"A{top}:{get_column_letter(len(headers))}{top + len(rows)}"
    else:
        sheet.cell(top + 1, 1, "None found").font = Font(italic=True, color="555555")


def export_excel(doc: Document, path: Path) -> None:
    book = Workbook()
    book.remove(book.active)
    _sheet(book, "Summary", ["Item", "Value"], doc.summary())
    for section in doc.sections():
        _sheet(book, section.title, section.headers, section.rows, section.note)
    book.save(path)
