"""Acceptance tests for Task 11: PDF, Word and Excel files."""

import io
import logging
import os
import shutil
import sys
import unicodedata
import warnings
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from kb.access.apply import apply_company, apply_private
from kb.access.company import Company
from kb.access.private_rules import PrivateRules
from kb.ingest.reader import ingest
from kb.ingest.scan import scan
from kb.search.index import create_index, project
from kb.search.query import search
from kb.storage.db import document_id
from kb.storage.jobs import claim, finish

DATA = Path(__file__).resolve().parents[1] / "data"
READABLE = ("faktura.pdf", "office-guide.pdf", "policy.docx", "umowa.docx", "budget.xlsx")


@pytest.fixture
def root(tmp_path):
    folder = tmp_path.resolve() / "docs"
    folder.mkdir()
    return folder


def add(root, *names):
    for name in names:
        shutil.copyfile(DATA / name, root / name)


def private(*files):
    return PrivateRules.parse(yaml.safe_dump({"private": {"files": list(files)}}))


def set_up(conn, root, *private_files):
    text = yaml.safe_dump(
        {
            "users": {"ana": {"email": "ana@example.com", "groups": ["everyone"]}},
            "connections": {
                "files": [{"name": "docs", "root": str(root), "access": {".": ["everyone"]}}]
            },
        }
    )
    apply_company(conn, Company.parse(text, root))
    apply_private(conn, private(*private_files))
    conn.commit()


def scan_and_read(conn):
    assert scan(conn, "docs").status == "ok"
    while job := claim(conn, "ingest"):
        ingest(conn, job)


def documents(conn):
    """State, reason and text of each document that isn't purged, by file name."""
    rows = conn.execute(
        "select source_id, state, reason, array_to_string(array("
        " select text from chunks where document_id = d.id order by ordinal), ' ') as text"
        " from documents d where source_id is not null"
    ).fetchall()
    conn.commit()
    return {os.path.basename(r["source_id"]): r for r in rows}


def unread(conn):
    """The number of files still waiting to be read, or given up on."""
    row = conn.execute("select count(*) as n from jobs where kind = 'ingest'").fetchone()
    conn.commit()
    return row["n"]


def plain(text):
    """Text with single spaces and composed accents, whatever the library makes of a layout."""
    return " ".join(unicodedata.normalize("NFC", text).split())


@pytest.mark.parametrize(
    ("name", "searches"),
    [
        # Each search with a passage that the result must show, accents included.
        ("office-guide.pdf", {"turquoise": "turquoise badge", "windmill": "the old windmill"}),
        ("faktura.pdf", {"żarówka": "Żarówka awaryjna", "gasnic": "Przegląd gaśnic"}),
        ("policy.docx", {"bookkeeping": "bookkeeping team", "breakfast": "Breakfast"}),
        ("umowa.docx", {"malować": "malować płoty", "zdzbla": "Źdźbła trawy"}),
        ("budget.xlsx", {"gardening": "Gardening"}),
        ("budget.xlsx", {"śniadanie": "Śniadanie", "zolwiem": "Gościniec pod Żółwiem"}),
    ],
    ids=["pdf-en", "pdf-pl", "word-en", "word-pl", "excel-en", "excel-pl"],
)
def test_AT_11_1_text_of_every_format_can_be_searched(
    conn, os_client, settings, root, name, searches
):
    """Content processing: parse with an existing library, split into chunks, index. Formats:
    PDF, DOCX, XLSX. Languages: English and Polish must both be supported in documents, and
    accents are optional when searching."""
    index = settings.index_name
    create_index(os_client, index)
    add(root, *READABLE)
    set_up(conn, root)
    scan_and_read(conn)
    while job := claim(conn, "project"):
        project(conn, os_client, index, job)
        finish(conn, job)

    for query, passage in searches.items():
        results = search(conn, os_client, index, "ana", query)
        assert [r.document_id for r in results] == [str(document_id("docs", str(root / name)))]
        assert passage in plain(results[0].snippet), query


def test_AT_11_2_an_unusable_file_is_skipped_with_its_own_reason(conn, root):
    """Non-goals: scanned PDFs are recorded as "no extractable text", not silently dropped.
    Sync: one bad file never blocks a sync."""
    reasons = {
        "scanned.pdf": "no_text",
        "encrypted.pdf": "encrypted",
        "truncated.pdf": "unreadable",
        "not-really.docx": "unreadable",
        "not-really.xlsx": "unreadable",
    }
    add(root, *READABLE, *reasons)
    (root / "note.md").write_text("# Note\n\nAn ordinary note.")
    set_up(conn, root)
    scan_and_read(conn)

    found = documents(conn)
    assert {name: (d["state"], d["reason"]) for name, d in found.items()} == {
        **{name: ("skipped", reason) for name, reason in reasons.items()},
        **{name: ("indexed", None) for name in (*READABLE, "note.md")},
    }
    assert [name for name in reasons if found[name]["text"]] == []
    assert unread(conn) == 0


def test_AT_11_3_files_skipped_before_an_update_are_read_after_it(conn, root):
    """Sync: a file skipped as unsupported before an update is read after it, without being
    touched."""
    add(root, *READABLE)
    (root / "drawing.dwg").write_bytes(b"still unsupported")
    set_up(conn, root)
    conn.execute("insert into connections values ('docs', 'ok', null, now())")
    stats = {path: path.stat() for path in root.iterdir()}
    for path, st in stats.items():  # what step 1 stored for a type it couldn't read
        conn.execute(
            "insert into documents (id, connection, source_id, link, modified_at,"
            " seen_fingerprint, state, reason, access, version)"
            " values (%s, 'docs', %s, %s, %s, %s, 'skipped', 'unsupported_type', %s, 2)",
            (
                document_id("docs", str(path)),
                str(path),
                path.as_uri(),
                datetime.fromtimestamp(st.st_mtime, UTC),
                f"{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}",
                ["group:everyone"],
            ),
        )
    conn.commit()

    scan_and_read(conn)
    found = documents(conn)
    assert {name: d["state"] for name, d in found.items()} == {
        **dict.fromkeys(READABLE, "indexed"),
        "drawing.dwg": "skipped",
    }
    assert "gaśnic" in plain(found["faktura.pdf"]["text"])
    for path, before in stats.items():
        now = path.stat()
        assert (now.st_mtime_ns, now.st_ctime_ns) == (before.st_mtime_ns, before.st_ctime_ns)

    # Once is enough: the next scan finds nothing new to read.
    assert scan(conn, "docs").status == "ok"
    assert unread(conn) == 0


_opened: list[str] | None = None  # paths opened while recording


def _record(event, args):
    if event == "open" and _opened is not None:
        _opened.append(str(args[0]))


@pytest.fixture
def opened():
    """Every path that this process opens, in any way, from when the test asks for it."""
    global _opened
    _opened = []
    sys.addaudithook(_record)  # can't be removed, but does nothing once the test is over
    yield _opened
    _opened = None


@pytest.mark.parametrize("marked", ["before the scan", "after the scan"])
def test_AT_11_4_a_private_pdf_is_never_opened(conn, root, opened, marked):
    """Private files: checked before reading. Connectors apply the rules before fetching
    content."""
    add(root, "office-guide.pdf")
    (root / "hr").mkdir()
    shutil.copyfile(DATA / "faktura.pdf", root / "hr" / "pay.pdf")
    opened.clear()  # copying opened the files too

    if marked == "before the scan":
        set_up(conn, root, "**/pay.pdf")  # not the folder, so that the scan gets to the file
    else:
        set_up(conn, root)
        assert scan(conn, "docs").status == "ok"
        apply_private(conn, private("**/pay.pdf"))
        conn.commit()
        opened.clear()
    scan_and_read(conn)

    assert not any("pay.pdf" in path for path in opened)
    assert any("office-guide.pdf" in path for path in opened), "no opened file was recorded"
    found = documents(conn)
    assert {name: d["state"] for name, d in found.items()} == {"office-guide.pdf": "indexed"}


def rewritten(name, **parts):
    """A Word or Excel file from tests/data with some of its parts changed. Each part is named by
    its file name without the ending, and given as a function from old to new text."""
    out = io.BytesIO()
    changed = set()
    with zipfile.ZipFile(DATA / name) as old, zipfile.ZipFile(out, "w") as new:
        for entry in old.namelist():
            content = old.read(entry)
            part = os.path.basename(entry).removesuffix(".xml")
            if part in parts:
                content = parts[part](content.decode()).encode()
                assert content != old.read(entry), "the part was not changed"
                changed.add(part)
            new.writestr(entry, content)
    assert changed == set(parts)
    return out.getvalue()


def test_AT_11_5_reading_a_file_writes_nothing_about_it_to_the_log(conn, root, caplog, capfd):
    """Logs contain document IDs and reason codes, never titles, paths, text or queries. That holds
    for everything the libraries log, warn about or print while a file is read."""
    guide = (DATA / "office-guide.pdf").read_bytes()

    def titled(xml):
        return xml.replace("Travel policy", "Tapir policy").replace("Hotel", "Tapir hotel")

    def named_sheet(xml):
        return xml.replace('name="Costs"', 'name="Tapir costs"')

    def odd_print_area(xml):  # openpyxl warns about it and quotes it
        area = '<definedName name="_xlnm.Print_Area" localSheetId="0">Tapir</definedName>'
        return named_sheet(xml).replace(
            "</sheets>", f"</sheets><definedNames>{area}</definedNames>"
        )

    good = {
        "tapir.md": b"# Tapir note\n\nThe tapir sleeps.",
        "tapir-title.docx": rewritten("policy.docx", document=titled),
        "tapir-sheet.xlsx": rewritten(
            "budget.xlsx",
            workbook=odd_print_area,
            sharedStrings=lambda xml: xml.replace("Rent", "Tapir rent"),
        ),
    }
    bad = {
        "tapir-text.pdf": b"Tapir salaries: 7 coins for every tapir.\n" * 20,
        "tapir-header.pdf": b"%PDF-1.4\nTapir salaries\nstartxref\nTapir\n%%EOF\n",
        "tapir-text.docx": b"Tapir salaries: 7 coins for every tapir.",
        "tapir-text.xlsx": b"Tapir salaries: 7 coins for every tapir.",
        "tapir-tag.docx": rewritten(
            "policy.docx", document=lambda xml: titled(xml).replace("</w:body>", "</tapir>")
        ),
        "tapir-tag.xlsx": rewritten(
            "budget.xlsx", workbook=lambda xml: named_sheet(xml).replace("</sheets>", "</tapir>")
        ),
        "tapir-cell.xlsx": rewritten(
            "budget.xlsx",
            workbook=named_sheet,
            sheet1=lambda xml: xml.replace("<v>1200</v>", "<v>Tapir</v>"),
        ),
    }
    # Bytes before the real start, which a library may accept or refuse.
    either = {"tapir-prefix.pdf": b"Tapir\n" + guide}
    (root / "tapir").mkdir()
    for name, content in (good | bad | either).items():
        (root / "tapir" / name).write_bytes(content)
    set_up(conn, root)

    caplog.set_level(logging.DEBUG)
    logging.getLogger("some.library").debug("seen by this test")
    capfd.readouterr()
    with warnings.catch_warnings(record=True) as warned:
        warnings.simplefilter("always")
        scan_and_read(conn)
    printed = capfd.readouterr()

    assert "seen by this test" in caplog.text
    written = {
        "log": caplog.text,
        "warnings": "\n".join(str(w.message) for w in warned),
        "stdout": printed.out,
        "stderr": printed.err,
    }
    quoted = [
        f"{where}: {line}"
        for where, text in written.items()
        for line in text.splitlines()
        if "tapir" in line.lower()
    ]
    assert quoted == []
    # The files really were read: nothing is quoted if nothing is opened.
    found = documents(conn)
    assert {name: found[name]["state"] for name in good} == dict.fromkeys(good, "indexed")
    assert {name: found[name]["reason"] for name in bad} == dict.fromkeys(bad, "unreadable")
    assert unread(conn) == 0
