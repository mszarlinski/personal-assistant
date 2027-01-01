"""Turn file bytes into a title and text, and text into chunks."""

import re
from dataclasses import dataclass
from pathlib import PurePath

from kb.connectors.base import MAX_BYTES

MAX_TITLE = 200
SUPPORTED = {".md", ".markdown", ".txt"}

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
HEADING = re.compile(r"^ {0,3}#(?:[ \t]+(.*))?$")
PARAGRAPH_BREAK = re.compile(r"\n\s*\n")


class Skip(Exception):
    """The file is not indexed. `reason` is one of unsupported_type, too_large, not_text, empty."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Parsed:
    title: str
    text: str


def parse(filename: str, data: bytes) -> Parsed:
    name = PurePath(filename)
    suffix = name.suffix.lower()
    if suffix not in SUPPORTED:
        raise Skip("unsupported_type")
    if len(data) > MAX_BYTES:
        raise Skip("too_large")
    try:
        text = data.decode("utf-8-sig")  # strict: rejects bad UTF-8 and lone surrogates
    except UnicodeDecodeError:
        raise Skip("not_text") from None
    if "\x00" in text:
        raise Skip("not_text")
    if not text.strip():
        raise Skip("empty")
    title = markdown_title(text) if suffix != ".txt" else ""
    return Parsed((title or name.stem)[:MAX_TITLE].strip(), text)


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


def chunk(text: str, max_chars: int = 1200) -> list[str]:
    """Pack whole paragraphs into chunks of at most max_chars; split longer ones."""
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
            chunks.extend(split_long(paragraph, max_chars))
        elif current and len(current) + 2 + len(paragraph) <= max_chars:
            current += "\n\n" + paragraph
        else:
            if current:
                chunks.append(current)
            current = paragraph
    if current:
        chunks.append(current)
    return chunks


def split_long(paragraph: str, max_chars: int) -> list[str]:
    """Split a stripped paragraph at the last whitespace within the limit, else mid-word."""
    pieces = []
    start = 0
    while len(paragraph) - start > max_chars:
        cut = next(
            (i for i in range(start + max_chars, start, -1) if paragraph[i].isspace()),
            start + max_chars,
        )
        pieces.append(paragraph[start:cut].rstrip())
        start = cut
        while paragraph[start].isspace():  # the rest of a stripped paragraph is never all blank
            start += 1
    pieces.append(paragraph[start:])
    return pieces
