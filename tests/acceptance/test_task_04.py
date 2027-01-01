"""Acceptance tests for Task 4: parsing and chunking."""

import pytest

from kb.ingest.content import MAX_BYTES, Skip, chunk, parse


def words(text):
    return text.split()


def test_AT_4_1_markdown_and_text_give_a_title_and_chunks_that_lose_no_words():
    """Content processing: Markdown and text files produce a title and chunks."""
    para = " ".join(f"word{i}" for i in range(300))
    md = f"# Leave policy\n\n{para}\n\nSecond paragraph here.\n".encode()
    parsed = parse("policy.md", md)
    assert parsed.title == "Leave policy"
    chunks = chunk(parsed.text)
    assert len(chunks) > 1
    assert words(" ".join(chunks)) == words(parsed.text)

    txt = parse("travel notes.TXT", b"Book trains early.\n\nKeep receipts.")
    assert txt.title == "travel notes"
    assert words(" ".join(chunk(txt.text))) == words(txt.text)


@pytest.mark.parametrize(
    "name,data,reason",
    [
        ("big.txt", b"x" * (MAX_BYTES + 1), "too_large"),
        ("bin.txt", b"\xff\xfe\x00binary", "not_text"),
        ("nul.md", b"has\x00nul", "not_text"),
        ("empty.md", b"  \n\t\n", "empty"),
        ("drawing.dwg", b"%PDF-1.7", "unsupported_type"),
    ],
)
def test_AT_4_2_unusable_files_give_a_stated_reason(name, data, reason):
    """Content processing: oversized, binary, empty and unsupported files each give a reason."""
    with pytest.raises(Skip) as skipped:
        parse(name, data)
    assert skipped.value.reason == reason
