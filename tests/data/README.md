# Test documents

Everything in these files is invented. They are made by `make_files.py` and committed, so the tests need none of the packages that made them.

| File | What it is for |
|------|----------------|
| `faktura.pdf` | A Polish invoice with a table: accents, amounts and a date |
| `office-guide.pdf` | English text on two pages |
| `scanned.pdf` | A page that is only a picture of text, so there is no text to read |
| `encrypted.pdf` | `office-guide.pdf` protected with a password, which is needed to open it (AES-256) |
| `truncated.pdf` | The first half of `office-guide.pdf`: a damaged file |
| `policy.docx` | English, with a title, headings, and a table between two paragraphs |
| `umowa.docx` | The same in Polish |
| `budget.xlsx` | Two sheets, English and Polish: a formula with its stored value, dates shown as `31.01.2026`, empty rows |
| `not-really.docx` | Plain text with the wrong ending |
| `not-really.xlsx` | A ZIP file with no workbook in it |

To make them again, run this in the project folder:

```bash
uv run --no-project --python 3.13 \
  --with fpdf2==2.9.1 --with matplotlib==3.11.2 --with python-docx==1.2.0 \
  --with xlsxwriter==3.3.8 --with pillow==13.0.0 --with cryptography==51.0.1 \
  python tests/data/make_files.py
```

The Word files and the encrypted PDF differ in some bytes each time, because they hold times or random values. Their contents stay the same.

The PDFs embed the letters they use from DejaVu Sans, whose [licence](https://dejavu-fonts.github.io/License.html) allows that. matplotlib is only needed because it brings the font.
