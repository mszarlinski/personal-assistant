"""Turn file bytes into a title and text, and text into chunks."""

import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import PurePath

import yaml

from kb.connectors.base import MAX_BYTES
from kb.ingest.formats import Skip, docx_text, pdf_text, xlsx_text

log = logging.getLogger(__name__)

# Raise this when a change to this module or formats.py gives other text, titles or chunks for the
# same file, or when more types are supported. The next scan then reads every file once more.
PARSER_VERSION = 1

MAX_TITLE = 200
MARKDOWN = {".md", ".markdown"}
OFFICE = {".pdf", ".docx", ".xlsx"}
SUPPORTED = MARKDOWN | {".txt"} | OFFICE

FRONT_MATTER = re.compile(r"---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.DOTALL | re.MULTILINE)
MAX_FRONT_MATTER = 20_000  # characters; parsing YAML is slow
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
HEADING = re.compile(r"^ {0,3}#(?:[ \t]+(.*))?$")
PARAGRAPH_BREAK = re.compile(r"\n\s*\n")


@dataclass(frozen=True)
class Parsed:
    title: str
    text: str
    by_line: bool = False  # the lines are table rows or lines of a page: split between them


def supported_type(filename: str) -> str:
    """The ending of the filename in lower case, or Skip if files of this type aren't read."""
    suffix = PurePath(filename).suffix.lower()
    if suffix not in SUPPORTED:
        raise Skip("unsupported_type")
    return suffix


def parse(filename: str, data: bytes) -> Parsed:
    suffix = supported_type(filename)
    if len(data) > MAX_BYTES:
        raise Skip("too_large")
    title = ""
    if suffix in OFFICE:
        title, text = _office_text(suffix, data)
    else:
        text = _decode(data)
        if suffix in MARKDOWN:
            title, text = _front_matter(text)
            title = title or markdown_title(text)
    title, text = _clean(title), _clean(text)
    if not text.strip():
        raise Skip("no_text" if suffix == ".pdf" else "empty")
    title = (title or PurePath(filename).stem)[:MAX_TITLE].strip()
    return Parsed(title, text, by_line=suffix in OFFICE)


def _decode(data: bytes) -> str:
    try:
        text = data.decode("utf-8-sig")  # strict: rejects bad UTF-8 and lone surrogates
    except UnicodeDecodeError:
        raise Skip("not_text") from None
    if "\x00" in text:
        raise Skip("not_text")
    return text


def _office_text(suffix: str, data: bytes) -> tuple[str, str]:
    """Title, which may be empty, and text. Any error of a library means the file is damaged."""
    try:
        if suffix == ".docx":
            return docx_text(data)
        return "", pdf_text(data) if suffix == ".pdf" else xlsx_text(data)
    except Skip:
        raise
    except Exception as e:  # noqa: BLE001
        # The message may quote the file, so only its type is logged.
        log.warning("unreadable file: type=%s error=%s", suffix, type(e).__name__)
        raise Skip("unreadable") from None


def _clean(text: str) -> str:
    """Composed accents (NFC), without the NUL characters and lone surrogates of a library."""
    text = text.replace("\x00", "")
    text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "ignore")
    return unicodedata.normalize("NFC", text)


def _front_matter(text: str) -> tuple[str, str]:
    """The title in the YAML block at the top, and the text without it and the two lines.

    The other fields stay in the text. Without a usable title, nothing is changed.
    """
    block = FRONT_MATTER.match(text)
    if not block or len(block[1]) > MAX_FRONT_MATTER:
        return "", text
    try:
        fields = yaml.compose(block[1], Loader=yaml.SafeLoader)
    except Exception:  # noqa: BLE001  # not valid YAML, so ordinary text between two lines
        return "", text
    if not isinstance(fields, yaml.MappingNode):
        return "", text
    titles = [(key, value) for key, value in fields.value if key.value == "title"]
    if len(titles) != 1:
        return "", text
    key, value = titles[0]
    start, end = key.start_mark.index, value.end_mark.index
    # An alias (*name) leads to a value elsewhere in the block, maybe before the key.
    if value.tag != "tag:yaml.org,2002:str" or not value.value.strip() or end < start:
        return "", text
    others = (block[1][:start] + block[1][end:]).strip()
    body = text[block.end() :]
    return " ".join(value.value.split()), f"{others}\n\n{body}" if others else body


def markdown_title(text: str) -> str:
    """The first `# Title` heading outside fenced code blocks, or an empty string."""
    fence = ""
    for line in text.splitlines():
        opening = FENCE.match(line)
        if fence:
            if opening and opening[1][0] == fence[0] and len(opening[1]) >= len(fence):
                fence = ""
        elif opening:
            fence = opening[1]
        elif heading := HEADING.match(line):
            title = (heading[1] or "").strip()
            body = title.rstrip("#")  # an optional closing run of #, set off by a space or tab
            return body.rstrip() if not body or body[-1] in " \t" else title
    return ""


def chunk(text: str, max_chars: int = 1200, by_line: bool = False) -> list[str]:
    """Pack whole paragraphs into chunks of at most max_chars; split longer ones.

    With by_line, longer ones are split between lines where possible, so table rows stay whole.
    """
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    chunks: list[str] = []
    current = ""
    for paragraph in PARAGRAPH_BREAK.split(text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(split_long(paragraph, max_chars, by_line))
        elif current and len(current) + 2 + len(paragraph) <= max_chars:
            current += "\n\n" + paragraph
        else:
            if current:
                chunks.append(current)
            current = paragraph
    if current:
        chunks.append(current)
    return chunks


def split_long(paragraph: str, max_chars: int, by_line: bool = False) -> list[str]:
    """Split a stripped paragraph at the last whitespace within the limit, else mid-word.

    With by_line, a line break is preferred to other whitespace.
    """
    pieces = []
    start = 0
    while len(paragraph) - start > max_chars:
        end = start + max_chars
        cut = paragraph.rfind("\n", start, end + 1) if by_line else -1
        if cut == -1:
            cut = next((i for i in range(end, start, -1) if paragraph[i].isspace()), end)
        pieces.append(paragraph[start:cut].rstrip())
        start = cut
        while paragraph[start].isspace():  # the rest of a stripped paragraph is never all blank
            start += 1
    pieces.append(paragraph[start:])
    return pieces
