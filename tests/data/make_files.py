"""Write the documents in this folder. README.md says how to run this and what each file is for.

Everything in them is invented. The font is DejaVu Sans, whose licence allows embedding; it comes
with matplotlib, which is used for nothing else.
"""

import io
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path

import docx
import matplotlib
import xlsxwriter
from fpdf import FPDF
from fpdf.enums import AccessPermission, EncryptionMethod
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
FONT = Path(matplotlib.get_data_path()) / "fonts" / "ttf" / "DejaVuSans.ttf"
MADE = datetime(2026, 1, 31, 12, 0, tzinfo=UTC)


def new_pdf() -> FPDF:
    pdf = FPDF()
    pdf.set_creation_date(MADE)
    pdf.add_font("DejaVu", fname=FONT)
    pdf.set_font("DejaVu", size=12)
    return pdf


def paragraphs(pdf: FPDF, *texts: str) -> None:
    for text in texts:
        pdf.multi_cell(0, 8, text, new_x="LMARGIN", new_y="NEXT")
        pdf.ln(4)


def invoice() -> bytes:
    pdf = new_pdf()
    pdf.add_page()
    paragraphs(
        pdf,
        "Faktura nr 7/2026",
        "Sprzedawca: Zakład Usługowy Błyskawica, ul. Zmyślona 1, Nibylandia",
        "Nabywca: Spółka Przykładowa, ul. Nieistniejąca 2, Nibylandia",
        "Data wystawienia: 31.01.2026",
    )
    with pdf.table(first_row_as_headings=False) as table:
        for row in (
            ("Usługa", "Ilość", "Cena", "Wartość"),
            ("Przegląd gaśnic", "2", "80,00", "160,00"),
            ("Żarówka awaryjna", "1", "82,34", "82,34"),
            ("Razem netto", "", "", "242,34"),
            ("VAT 23%", "", "", "55,74"),
            ("Do zapłaty", "", "", "298,08"),
        ):
            table.row(row)
    pdf.ln(4)
    paragraphs(pdf, "Płatność przelewem w ciągu czternastu dni.")
    return bytes(pdf.output())


def office_guide(password: str = "") -> bytes:
    pdf = new_pdf()
    if password:
        pdf.set_encryption(
            owner_password=password + "-owner",
            user_password=password,
            encryption_method=EncryptionMethod.AES_256,
            permissions=AccessPermission.none(),
        )
    pdf.add_page()
    paragraphs(
        pdf,
        "Office guide",
        "The Imaginary Company opens its doors at eight. Visitors sign in at the front desk "
        "and wear a turquoise badge.",
    )
    pdf.add_page()
    paragraphs(
        pdf,
        "Fire drill",
        "When the alarm sounds, leave by the nearest staircase and meet beside the old windmill.",
    )
    return bytes(pdf.output())


def scanned() -> bytes:
    """A page that is only a picture of text."""
    image = Image.new("L", (1000, 400), 255)
    font = ImageFont.truetype(FONT, 36)
    ImageDraw.Draw(image).text((50, 50), "Scanned letter\n\nNo text layer here.", 0, font)
    pdf = FPDF()
    pdf.set_creation_date(MADE)
    pdf.add_page()
    pdf.image(image.convert("1"), x=10, y=10, w=190)
    return bytes(pdf.output())


def table(document, rows) -> None:
    grid = document.add_table(rows=0, cols=len(rows[0]))
    for row in rows:
        for cell, text in zip(grid.add_row().cells, row, strict=True):
            cell.text = text


def word(title: str, before: list, rows: list, after: list) -> bytes:
    """A title, then a heading and text, a table, and another heading and text."""
    document = docx.Document()
    document.core_properties.title = ""
    document.core_properties.created = document.core_properties.modified = MADE
    document.add_heading(title, 0)
    document.add_heading(before[0], 1)
    document.add_paragraph(before[1])
    table(document, rows)
    document.add_heading(after[0], 1)
    document.add_paragraph(after[1])
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def policy() -> bytes:
    return word(
        "Travel policy",
        ["Before the trip", "Ask your manager for approval two weeks ahead."],
        [("Item", "Limit"), ("Hotel", "120"), ("Breakfast", "15")],
        ["After the trip", "Send every receipt to the bookkeeping team."],
    )


def contract() -> bytes:
    return word(
        "Umowa o współpracy",
        ["Przedmiot umowy", "Zleceniobiorca zobowiązuje się malować płoty w Nibylandii."],
        [("Świadczenie", "Kwota"), ("Płot drewniany", "350"), ("Źdźbła trawy", "40")],
        ["Zakończenie", "Każda ze stron może rozwiązać umowę z miesięcznym wyprzedzeniem."],
    )


def budget() -> bytes:
    out = io.BytesIO()
    book = xlsxwriter.Workbook(out, {"in_memory": True})
    book.set_properties({"created": MADE.replace(tzinfo=None)})
    day = book.add_format({"num_format": "dd.mm.yyyy"})

    costs = book.add_worksheet("Costs")
    costs.write_row("A1", ["Item", "Amount", "Due"])
    costs.write_row("A2", ["Rent", 1200])
    costs.write_datetime("C2", date(2026, 1, 31), day)
    # Rows 3 and 4 stay empty.
    costs.write_row("A5", ["Gardening", 250])
    costs.write_datetime("C5", date(2026, 2, 15), day)
    costs.write("A6", "Total")
    costs.write_formula("B6", "=SUM(B2:B5)", None, 1450)

    travel = book.add_worksheet("Podróże")
    travel.write_row("A1", ["Wydatek", "Kwota", "Uwagi"])
    travel.write_row("A2", ["Nocleg", 210, "Gościniec pod Żółwiem"])
    travel.write_row("A3", ["Śniadanie", 35, "bez rachunku"])
    book.close()
    return out.getvalue()


def zip_of_notes() -> bytes:
    """A valid ZIP file, as every workbook is, with no workbook in it."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(zipfile.ZipInfo("notes.txt"), "This is not a workbook.")
    return out.getvalue()


guide = office_guide()
FILES = {
    "faktura.pdf": invoice(),
    "office-guide.pdf": guide,
    "scanned.pdf": scanned(),
    "encrypted.pdf": office_guide(password="invented-password"),
    "truncated.pdf": guide[: len(guide) // 2],
    "policy.docx": policy(),
    "umowa.docx": contract(),
    "budget.xlsx": budget(),
    "not-really.docx": b"This is plain text with the wrong ending.\n",
    "not-really.xlsx": zip_of_notes(),
}
for name, data in FILES.items():
    (HERE / name).write_bytes(data)
    print(f"{name}: {len(data)} bytes")
