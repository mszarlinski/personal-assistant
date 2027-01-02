"""Get the text out of PDF, Word and Excel files.

These functions raise Skip for a file that can't be used, and whatever the library raises for a
damaged one. Messages of those errors can quote the file, so they must never be logged.
"""

import logging
import re
import sys
from contextlib import closing
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Context, Decimal
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import docx
from docx.oxml.ns import qn
from docx.oxml.xmlchemy import BaseOxmlElement
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from openpyxl import load_workbook
from openpyxl.cell.read_only import EmptyCell, ReadOnlyCell
from pypdf import PdfReader
from pypdf.errors import FileNotDecryptedError

MAX_TEXT = 5_000_000  # characters; files with more are skipped
MAX_UNZIPPED = 100 * 1024 * 1024  # Word and Excel files are ZIP files, which can expand enormously
MAX_ROWS = 1_048_576  # the most that Excel allows in a sheet

PERCENT = re.compile(r"(?:\.([0#?]+)|[0#?])(?:\\? )*%")  # a digit, then the percent sign
# Parts of a number format that aren't digits: quoted text, escaped characters, colours and currencies
# in brackets, and spaces as wide as a character.
NOT_DIGITS = re.compile(r'"[^"]*"|\[[^]]*]|[\\_*].')
TWO_DECIMALS = re.compile(r"\.00(?![0#?,E])")  # not `0.00E+00` or `0.00,` (in thousands)
# The digits of a shown number are never limited, as Excel's largest number has 309.
ALL_DIGITS = Context(prec=400, rounding=ROUND_HALF_UP)


class Skip(Exception):
    """The file is not indexed.

    `reason` is one of unsupported_type, too_large, not_text, empty, no_text, encrypted, unreadable.
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _silence_libraries() -> None:
    """Stop pypdf and openpyxl from quoting files in logs, warnings and output.

    Python's warning filters are shared by all threads, so changing them while a file is read would
    affect the rest of the program. Instead, openpyxl's own modules get functions that do nothing.
    """
    logging.getLogger("pypdf").setLevel(logging.CRITICAL + 1)  # also applies to its child loggers

    def ignore(*args, **kwargs):
        pass

    for name, module in list(sys.modules.items()):
        if name.startswith("openpyxl."):
            vars(module).update(warn=ignore, print=ignore)
            if hasattr(module, "warnings"):
                module.warnings = SimpleNamespace(warn=ignore)


_silence_libraries()


def pdf_text(data: bytes) -> str:
    """The text of all pages, with a blank line between pages."""
    pages = []
    size = 0
    try:
        for page in PdfReader(BytesIO(data)).pages:
            pages.append(page.extract_text().strip())
            size += len(pages[-1])
            if size > MAX_TEXT:
                raise Skip("too_large")
    except FileNotDecryptedError:
        raise Skip("encrypted") from None
    return "\n\n".join(page for page in pages if page)


def docx_text(data: bytes) -> tuple[str, str]:
    """The title, which may be empty, and the paragraphs and tables in their order."""
    _check_zip(data)
    document = docx.Document(BytesIO(data))
    _unwrap(document.element.body)
    # Looked up once, as asking each paragraph for its style is very slow in a long document.
    title_styles = {s.style_id for s in document.styles if s.name in ("Title", "Heading 1")}
    title = ""
    blocks = []
    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            text = block.text.strip()
            if text and not title and block._p.style in title_styles:
                title = _one_line(text)
        else:
            text = "\n".join(_table_lines(block))
        if text:
            blocks.append(text)
    text = "\n\n".join(blocks)
    if len(text) > MAX_TEXT:
        raise Skip("too_large")
    return title, text


# Form fields, document fields, smart tags, and text that was inserted or moved with changes tracked.
WRAPPERS = [qn(f"w:{name}") for name in ("sdt", "fldSimple", "smartTag", "ins", "moveTo")]


def _unwrap(body: BaseOxmlElement) -> None:
    """Put the content of wrappers in line with the rest: python-docx leaves it out otherwise."""
    for wrapper in list(body.iter(*WRAPPERS)):
        content = wrapper.find(qn("w:sdtContent")) if wrapper.tag == qn("w:sdt") else wrapper
        for child in list(content) if content is not None else []:
            wrapper.addprevious(child)
        wrapper.getparent().remove(wrapper)


def _table_lines(table: Table) -> list[str]:
    # Not row.cells: it repeats a merged cell for every column and row that it covers.
    rows = ([_cell_text(_Cell(tc, table)) for tc in row._tr.tc_lst] for row in table.rows)
    return [line for row in rows if (line := _line(row))]


def _cell_text(cell: _Cell) -> str:
    """Everything in the cell on one line, including tables inside it."""
    return _one_line(
        " ".join(
            block.text if isinstance(block, Paragraph) else " ".join(_table_lines(block))
            for block in cell.iter_inner_content()
        )
    )


def xlsx_text(data: bytes) -> str:
    """Each sheet that isn't empty: its name, then one line per row. Formulas give their value."""
    _check_zip(data)
    sheets = []
    size = 0
    options = {"read_only": True, "data_only": True, "keep_links": False}
    with closing(load_workbook(BytesIO(data), **options)) as book:
        for sheet in book.worksheets:
            sheet.reset_dimensions()  # the size stored in the file can be wrong, or far too big
            lines = []
            for number, row in enumerate(sheet.iter_rows(), start=1):
                if number > MAX_ROWS:
                    raise Skip("unreadable")
                cells = []
                for cell in row:
                    cells.append(_value_text(cell))
                    size += len(cells[-1])
                    if size > MAX_TEXT:  # checked here, as many cells can share one long text
                        raise Skip("too_large")
                if line := _line(cells):
                    lines.append(line)
                    size += line.count(" | ") * 3
            if lines:
                sheets.append("\n".join([f"Sheet: {sheet.title}", *lines]))
    return "\n\n".join(sheets)


def _value_text(cell: ReadOnlyCell | EmptyCell) -> str:
    value = cell.value
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time() else value.isoformat(" ")
    if isinstance(value, date | time):
        return value.isoformat()
    if type(value) in (int, float) and (percent := PERCENT.search(cell.number_format)):
        return _rounded(Decimal(str(value)).scaleb(2, ALL_DIGITS), len(percent[1] or "")) + "%"
    if type(value) in (int, float) and TWO_DECIMALS.search(NOT_DIGITS.sub("", cell.number_format)):
        return _rounded(Decimal(str(value)), 2)
    if isinstance(value, float):  # as Excel does: no ".0", and at most 15 digits
        return str(int(value)) if value.is_integer() else format(value, ".15g")
    return _one_line(str(value))


def _rounded(number: Decimal, decimals: int) -> str:
    return f"{number.quantize(Decimal(1).scaleb(-decimals), context=ALL_DIGITS):f}"


def _line(cells: list[str]) -> str:
    """The cells of a row without the empty ones at the end."""
    while cells and not cells[-1]:
        cells.pop()
    return " | ".join(cells)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _check_zip(data: bytes) -> None:
    """Refuse a Word or Excel file that has a password or expands too much."""
    # With a password, the file isn't a ZIP file but a container with a part of this name.
    if data.startswith(b"\xd0\xcf\x11\xe0") and "EncryptedPackage".encode("utf-16-le") in data:
        raise Skip("encrypted")
    with ZipFile(BytesIO(data)) as archive:  # never unpacks more than these sizes
        if sum(entry.file_size for entry in archive.infolist()) > MAX_UNZIPPED:
            raise Skip("too_large")
