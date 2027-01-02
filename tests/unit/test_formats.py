import io
import logging
import warnings
import zipfile
from datetime import datetime, time
from pathlib import Path

import docx
import openpyxl
import pytest
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from pypdf import PdfReader, PdfWriter

from kb.ingest import content, formats
from kb.ingest.content import Skip, chunk, parse
from kb.ingest.formats import docx_text, pdf_text, xlsx_text

DATA = Path(__file__).resolve().parents[1] / "data"


def read(name):
    return (DATA / name).read_bytes()


def saved(document):
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def workbook(*rows):
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    return book


def edited(data, old, new):
    """A Word or Excel file with some of its XML replaced."""
    out = io.BytesIO()
    found = False
    with (
        zipfile.ZipFile(io.BytesIO(data)) as source,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        for name in source.namelist():
            part = source.read(name)
            found = found or old in part
            target.writestr(name, part.replace(old, new))
    assert found
    return out.getvalue()


def reason(name, data):
    with pytest.raises(Skip) as e:
        parse(name, data)
    return e.value.reason


def test_invoice_pdf():
    text = pdf_text(read("faktura.pdf"))
    for word in ("Błyskawica", "298,08", "31.01.2026"):
        assert word in text


def test_pdf_pages_are_separated_by_a_blank_line():
    first, second = pdf_text(read("office-guide.pdf")).split("\n\n")
    assert "turquoise" in first and "windmill" in second


def protected(user_password, algorithm):
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(read("office-guide.pdf"))))
    writer.encrypt(user_password, "invented-owner", algorithm=algorithm)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.parametrize("algorithm", ["RC4-128", "AES-128", "AES-256"])
def test_only_a_pdf_that_needs_a_password_is_encrypted(algorithm):
    assert "turquoise" in parse("a.pdf", protected("", algorithm)).text
    assert reason("a.pdf", protected("invented", algorithm)) == "encrypted"


def test_word_keeps_order_of_paragraphs_and_tables():
    title, text = docx_text(read("policy.docx"))
    assert title == "Travel policy"
    assert text.index("Before the trip") < text.index("Hotel | 120") < text.index("After the trip")


def test_word_title_can_be_a_heading_or_else_the_filename():
    document = docx.Document()
    document.add_paragraph("intro")
    document.add_heading("Second level", 2)
    assert parse("trip notes.docx", saved(document)).title == "trip notes"
    document.add_heading(" ", 1)
    document.add_heading("First\nlevel", 1)
    document.add_heading("Later", 0)
    assert parse("trip notes.docx", saved(document)).title == "First level"


def test_word_form_fields_and_tracked_insertions_are_read():
    def part(xml):
        return parse_xml(xml.replace(">", f" {nsdecls('w')}>", 1))

    run = "<w:r><w:t>{}</w:t></w:r>"
    field = "<w:sdt><w:sdtContent>{}</w:sdtContent></w:sdt>"
    document = docx.Document()
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "first row"
    row = f"<w:tr><w:tc><w:p>{run.format('second row')}</w:p></w:tc></w:tr>"
    table._tbl.append(part(field.format(row)))
    paragraph = document.add_paragraph("before ")
    paragraph._p.append(part(f'<w:ins w:id="1" w:author="a">{run.format("added ")}</w:ins>'))
    paragraph._p.append(part(field.format(run.format("chosen"))))
    deleted = "<w:r><w:delText>deleted</w:delText></w:r>"
    paragraph._p.append(part(f'<w:del w:id="2" w:author="a">{deleted}</w:del>'))
    inner = field.format(f"<w:p>{run.format('whole paragraph')}</w:p>")
    document.element.body.insert(2, part(field.format(inner)))
    assert docx_text(saved(document))[1] == (
        "first row\nsecond row\n\nbefore added chosen\n\nwhole paragraph"
    )


@pytest.mark.parametrize("tag", ["fldSimple", "smartTag", "moveTo"])
def test_word_text_inside_other_wrappers_is_read(tag):
    document = docx.Document()
    paragraph = document.add_paragraph("Umowa nr ")
    run = "<w:r><w:t>UM/2026/17</w:t></w:r>"
    paragraph._p.append(parse_xml(f"<w:{tag} {nsdecls('w')}>{run}</w:{tag}>"))
    paragraph.add_run(" z dnia 31.01.2026")
    assert docx_text(saved(document))[1] == "Umowa nr UM/2026/17 z dnia 31.01.2026"


def test_word_table_with_merged_cells_line_breaks_and_a_table_inside():
    document = docx.Document()
    table = document.add_table(rows=4, cols=3)
    table.cell(0, 0).merge(table.cell(0, 1)).text = "Wide"
    table.cell(0, 2).text = "two\nlines"
    table.cell(1, 0).merge(table.cell(2, 0)).text = "Tall"
    table.cell(1, 1).text = "a"
    table.cell(2, 1).text = "b"
    inner = table.cell(3, 0).add_table(rows=1, cols=2)
    inner.cell(0, 0).text, inner.cell(0, 1).text = "in", "side"
    assert docx_text(saved(document))[1] == "Wide | two lines\nTall | a\n | b\nin | side"


def test_spreadsheet_shows_values_not_formulas():
    text = xlsx_text(read("budget.xlsx"))
    assert "Sheet: Costs" in text and "Rent | 1200 | 2026-01-31" in text
    assert "1450" in text and "=SUM" not in text


def test_spreadsheet_values():
    book = workbook(
        [1200.0, 298.08, 0.1 + 0.2, 10**15],
        [datetime(2026, 1, 31, 14, 30), time(8, 15), True],
        [None, None, None],
        [None, "two\nlines", None, "last", None],
    )
    book.create_sheet("Empty")
    assert xlsx_text(saved(book)).split("\n") == [
        "Sheet: Sheet",
        "1200 | 298.08 | 0.3 | 1000000000000000",
        "2026-01-31 14:30:00 | 08:15:00 | True",
        " | two lines |  | last",
    ]


@pytest.mark.parametrize(
    "value,number_format,shown",
    [
        (0.23, "0%", "23%"),
        (1, "0%", "100%"),
        (0.085, "0.00%", "8.50%"),
        (0.125, "0%", "13%"),  # Excel rounds halves up
        (-0.0825, "0.0%;[Red]-0.0%", "-8.3%"),
        (0.0825, "0.00 %", "8.25%"),
        (0.23, "0.00", "0.23"),
        (-0.0825, '0.0%;-0.0%;"-"', "-8.3%"),
        (0.0825, "0.0%_);(0.0%)", "8.3%"),
        (0.23, '0%" VAT"', "23%"),
        (23, r"0\%", "23"),  # only a percent sign after the number
        (23, '0"%"', "23"),
        (23, '0" % VAT"', "23"),
        (True, "0%", "True"),
        ("text", "0%", "text"),
        (1e300, "0%", "1" + "0" * 302 + "%"),
    ],
)
def test_percentages_are_written_as_shown(value, number_format, shown):
    book = workbook([value])
    book.active["A1"].number_format = number_format
    assert xlsx_text(saved(book)) == f"Sheet: Sheet\n{shown}"


@pytest.mark.parametrize(
    "value,number_format,shown",
    [
        (250.5, "0.00", "250.50"),
        (250, "#,##0.00", "250.00"),
        (1234.5, '#,##0.00\\ "zł"', "1234.50"),
        (-12.5, '_-* #,##0.00\\ _z_ł_-;-* #,##0.00\\ _z_ł_-;_-* "-"??_-', "-12.50"),
        (99.9, "[$€-407]#,##0.00;[Red]-[$€-407]#,##0.00", "99.90"),
        (0.125, "0.00", "0.13"),  # Excel rounds halves up
        (1e300, "0.00", "1" + "0" * 300 + ".00"),
        (250.5, "General", "250.5"),
        (250.5, "0.0", "250.5"),
        (250.5, "0.000", "250.5"),
        (250.5, "0.0#", "250.5"),  # at most two
        (1250.5, "0.00E+00", "1250.5"),
        (1250.5, "0.00,", "1250.5"),  # in thousands
        (7, '"1.00" 0', "7"),
        (True, "0.00", "True"),
        ("text", "0.00", "text"),
    ],
)
def test_two_decimals_are_written_as_shown(value, number_format, shown):
    """An amount must be found as it stands in the sheet: 250,50 and not 250,5."""
    book = workbook([value])
    book.active["A1"].number_format = number_format
    assert xlsx_text(saved(book)) == f"Sheet: Sheet\n{shown}"


def test_spreadsheet_with_a_wrong_stored_size_is_read_completely():
    data = saved(workbook(["a", "b"], ["c", "d"]))
    small = edited(data, b'<dimension ref="A1:B2"', b'<dimension ref="A1:A1"')
    huge = edited(data, b'<dimension ref="A1:B2"', b'<dimension ref="A1:XFD1048576"')
    assert xlsx_text(small) == xlsx_text(huge) == "Sheet: Sheet\na | b\nc | d"


def test_impossible_row_number_is_unreadable():
    data = edited(saved(workbook(["a"])), b'r="1"', b'r="99999999999"')
    assert reason("a.xlsx", data) == "unreadable"


def test_long_tables_are_split_between_rows():
    rows = [[f"Item {i}", i, "some words about it"] for i in range(200)]
    parsed = parse("a.xlsx", saved(workbook(*rows)))
    chunks = chunk(parsed.text, by_line=parsed.by_line)
    assert len(chunks) > 1
    lines = [line for c in chunks for line in c.split("\n")]
    assert lines[1:] == [" | ".join(map(str, row)) for row in rows]


@pytest.mark.parametrize(
    "name,expected",
    [
        ("scanned.pdf", "no_text"),
        ("encrypted.pdf", "encrypted"),
        ("truncated.pdf", "unreadable"),
        ("not-really.docx", "unreadable"),
        ("not-really.xlsx", "unreadable"),
    ],
)
def test_skips(name, expected, caplog):
    assert reason(name, read(name)) == expected
    assert name not in caplog.text


def test_word_and_excel_files_without_text_are_empty():
    assert reason("a.docx", saved(docx.Document())) == "empty"
    assert reason("a.xlsx", saved(openpyxl.Workbook())) == "empty"


@pytest.mark.parametrize("name", ["a.docx", "a.xlsx"])
def test_office_file_with_a_password_is_encrypted(name):
    data = b"\xd0\xcf\x11\xe0" + bytes(600) + "EncryptedPackage".encode("utf-16-le") + bytes(600)
    assert reason(name, data) == "encrypted"


@pytest.mark.parametrize("name", ["office-guide.pdf", "policy.docx", "budget.xlsx"])
def test_text_over_the_limit_is_too_large(name, monkeypatch):
    length = len(parse(name, read(name)).text)
    monkeypatch.setattr(formats, "MAX_TEXT", length)
    parse(name, read(name))
    monkeypatch.setattr(formats, "MAX_TEXT", 40)
    assert reason(name, read(name)) == "too_large"


def test_small_spreadsheet_with_much_text_is_stopped_while_reading():
    """One long text, shared by many cells: 3 billion characters in a small file."""
    cells = b'<row><c t="s"><v>0</v></c></row>' * 100_000
    data = edited(read("budget.xlsx"), b"</sheetData>", cells + b"</sheetData>")
    data = edited(data, b"<t>Item</t>", b"<t>" + b"x" * 30_000 + b"</t>")
    assert len(data) < 100_000
    assert reason("a.xlsx", data) == "too_large"


@pytest.mark.parametrize("name", ["policy.docx", "budget.xlsx"])
def test_file_that_expands_too_much_is_not_unpacked(name):
    out = io.BytesIO(read(name))
    with zipfile.ZipFile(out, "a", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("extra.xml", bytes(formats.MAX_UNZIPPED))
    assert len(out.getvalue()) < 1_000_000
    assert reason(name, out.getvalue()) == "too_large"


def test_characters_that_cannot_be_stored_are_removed(monkeypatch):
    text = "a\x00b\ud800c\udc00d \ud83d\ude00 z\u0307"
    monkeypatch.setattr(content, "docx_text", lambda data: (text, text))
    parsed = parse("a.docx", b"")
    assert parsed.text == parsed.title == "abcd \U0001f600 ż"
    monkeypatch.setattr(content, "pdf_text", lambda data: "\x00\ud800")
    assert reason("a.pdf", b"") == "no_text"


def test_libraries_are_quiet_and_nothing_else_is(caplog, capfd):
    caplog.set_level(logging.DEBUG)
    printed_area = edited(
        read("budget.xlsx"),
        b"</sheets>",
        b'</sheets><definedNames><definedName name="_xlnm.Print_Area" localSheetId="0">Tapir'
        b"</definedName></definedNames>",
    )
    with warnings.catch_warnings(record=True) as warned:
        warnings.simplefilter("always")
        parse("a.xlsx", printed_area)
        reason("a.pdf", b"%PDF-1.4\nTapir\nstartxref\nTapir\n%%EOF\n")
        warnings.warn("still shown", stacklevel=1)
        logging.getLogger("other").debug("still logged")
    assert [str(w.message) for w in warned] == ["still shown"]
    assert "still logged" in caplog.text and "Tapir" not in caplog.text
    assert capfd.readouterr() == ("", "")
