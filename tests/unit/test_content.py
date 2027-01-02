import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from kb.ingest.content import MAX_BYTES, Skip, chunk, parse


def test_markdown_title_from_first_heading():
    assert parse("x.md", b"intro\n# Leave policy\nText").title == "Leave policy"


def test_title_falls_back_to_filename():
    assert parse("travel notes.txt", b"hello").title == "travel notes"


def test_txt_ignores_hash_lines():
    assert parse("notes.txt", b"# not a title\nbody").title == "notes"


@pytest.mark.parametrize(
    "text,title",
    [
        ("# Title #\nbody", "Title"),
        ("# Title ##  \nbody", "Title"),
        ("# C#\nbody", "C#"),
        ("## Second level\n# First\nbody", "First"),
        ("#hashtag\n# Real\nbody", "Real"),
        ("```\n# in code\n```\n# Real\nbody", "Real"),
        ("~~~\n# in code\n~~~\n# Real\nbody", "Real"),
        ("````\n```\n# in code\n````\n# Real", "Real"),
        ("```\n# never closed\nbody", "doc"),
        ("#\nbody", "doc"),
        ("# #\nbody", "doc"),
        ("   # Indented\nbody", "Indented"),
        ("    # code block\nbody", "doc"),
        ("# first\n# second", "first"),
    ],
)
def test_markdown_title_rules(text, title):
    assert parse("doc.md", text.encode()).title == title


def test_extension_is_case_insensitive_and_markdown_is_supported():
    assert parse("A.MD", b"# T\nx").title == "T"
    assert parse("a.markdown", b"# T\nx").title == "T"


@pytest.mark.parametrize(
    "name,data,reason",
    [
        ("a.odt", b"PK", "unsupported_type"),
        ("noext", b"hello", "unsupported_type"),
        (".md", b"hello", "unsupported_type"),
        ("a.txt", b"\xff\xfe\x00bad", "not_text"),
        ("a.txt", b"has\x00nul", "not_text"),
        ("a.txt", b"\xed\xa0\x80", "not_text"),
        ("a.md", b"  \n ", "empty"),
        ("a.md", b"\xef\xbb\xbf \n", "empty"),
        ("a.txt", b"x" * (MAX_BYTES + 1), "too_large"),
        ("a.odt", b"x" * (MAX_BYTES + 1), "unsupported_type"),
        ("a.pdf", b"x" * (MAX_BYTES + 1), "too_large"),
        ("a.txt", b"\x00" * (MAX_BYTES + 1), "too_large"),
    ],
)
def test_skips(name, data, reason):
    with pytest.raises(Skip) as e:
        parse(name, data)
    assert e.value.reason == reason


def test_skip_message_is_only_the_reason():
    with pytest.raises(Skip) as e:
        parse("secret-name.txt", b"secret\x00")
    assert str(e.value) == "not_text"


def test_exactly_max_bytes_is_accepted():
    assert parse("a.txt", b"x" * MAX_BYTES).text == "x" * MAX_BYTES


def test_byte_order_mark_is_stripped():
    parsed = parse("a.md", b"\xef\xbb\xbf# Title\nbody")
    assert parsed.title == "Title"
    assert parsed.text == "# Title\nbody"


def test_two_long_paragraphs_split_at_the_break():
    a, b = "a" * 700, "b" * 700
    assert chunk(f"{a}\n\n{b}") == [a, b]


def test_short_paragraphs_are_packed_together():
    assert chunk("one\n\ntwo\n\n\n\nthree") == ["one\n\ntwo\n\nthree"]


def test_crlf_paragraphs_split():
    a, b = "a" * 700, "b" * 700
    assert chunk(f"{a}\r\n\r\n{b}") == [a, b]


def test_long_paragraph_splits_at_whitespace():
    text = " ".join(["word"] * 500)
    chunks = chunk(text, 100)
    assert len(chunks) > 1
    assert all(len(c) <= 100 and c.split() == ["word"] * len(c.split()) for c in chunks)


def test_long_word_splits_mid_word():
    assert chunk("x" * 25, 10) == ["x" * 10, "x" * 10, "x" * 5]


def test_blank_text_gives_no_chunks():
    assert chunk(" \n\n\t ") == []


def test_chunking_is_deterministic():
    text = "para one\n\n" + "w " * 1000
    assert chunk(text) == chunk(text)


def test_max_chars_must_be_positive():
    with pytest.raises(ValueError):
        chunk("x", 0)


@given(st.text(max_size=5000), st.integers(min_value=1, max_value=50))
def test_small_limits_lose_nothing(text, limit):
    chunks = chunk(text, limit)
    assert all(c.strip() and len(c) <= limit for c in chunks)
    assert "".join("".join(chunks).split()) == "".join(text.split())


@given(st.text(max_size=5000))
def test_chunks_lose_nothing_but_whitespace(text):
    chunks = chunk(text)
    assert all(0 < len(c) <= 1200 and c.strip() for c in chunks)
    assert "".join("".join(chunks).split()) == "".join(text.split())


def test_title_is_capped_at_200_characters():
    assert parse("a.md", b"# " + b"t" * 500).title == "t" * 200
    assert parse("a.md", b"# " + b"t" * 200).title == "t" * 200
    assert parse("n" * 500 + ".txt", b"hello").title == "n" * 200


def timed(fn):
    start = time.monotonic()
    result = fn()
    assert time.monotonic() - start < 5
    return result


def test_heading_with_many_interior_spaces_is_fast():
    data = b"# a" + b" " * 200_000 + b"b"
    assert timed(lambda: parse("a.md", data)).title == "a"


def test_front_matter_title_with_many_interior_spaces_is_fast():
    data = b"---\ntitle: a" + b" " * 200_000 + b"b\n---\nbody"
    assert timed(lambda: parse("a.md", data)).title == "a b"


@pytest.mark.parametrize(
    "text",
    [
        "x" * 10_000_000,
        "word " * 2_000_000,
        "a\n" * 5_000_000,
        "a" + "\n" * 10_000_000 + "b",
    ],
    ids=["no-spaces", "words", "short-lines", "blank-lines"],
)
def test_huge_inputs_are_chunked_quickly(text):
    chunks = timed(lambda: chunk(text))
    assert all(0 < len(c) <= 1200 for c in chunks)
    assert len("".join("".join(chunks).split())) == len("".join(text.split()))


def test_front_matter_gives_the_title():
    data = b"---\ntitle: Finance\n---\n\nWelcome"
    assert parse("_index.md", data).title == "Finance"
    assert "title:" not in parse("_index.md", data).text


def test_other_front_matter_stays_searchable():
    parsed = parse("a.md", b"---\nClient: Acme\ntitle: Offer\ntags: [x, y]\n---\n# Heading\n")
    assert parsed.title == "Offer"
    assert parsed.text == "Client: Acme\ntags: [x, y]\n\n# Heading\n"


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_front_matter_with_either_line_ending_and_a_byte_order_mark(ending):
    data = ending.join(["---", 'title: "Urlopy:  zasady"', "---", "Treść"]).encode("utf-8-sig")
    parsed = parse("a.md", data)
    assert (parsed.title, parsed.text) == ("Urlopy: zasady", "Treść")


@pytest.mark.parametrize(
    "line,title",
    [
        ("title: 2026", "2026"),
        ("title:\tPlan: part 2  ", "Plan: part 2"),
        ("title: 'Quoted'", "Quoted"),
        ("title: \"Not closed'", "\"Not closed'"),
        ("title: > 5 people", "> 5 people"),
        ("title: First\ntitle: Second", "First"),
    ],
)
def test_front_matter_title_is_the_rest_of_its_line(line, title):
    assert parse("a.md", f"---\n{line}\n---\n# Heading\n".encode()).title == title


def test_front_matter_need_not_be_valid_yaml():
    parsed = parse("a.md", b"---\ntitle: Offer\nnote: a: b\n---\nbody")
    assert (parsed.title, parsed.text) == ("Offer", "note: a: b\n\nbody")


def test_file_with_only_front_matter_is_indexed_if_more_than_the_title_is_left():
    parsed = parse("a.md", b"---\ntitle: Offer\nClient: Acme\n---\n")
    assert (parsed.title, parsed.text.strip()) == ("Offer", "Client: Acme")
    with pytest.raises(Skip) as e:
        parse("a.md", b"---\ntitle: Offer\n---\n")
    assert e.value.reason == "empty"


@pytest.mark.parametrize(
    "block",
    [
        "title:",
        "title: ''",
        "author: Ana",
        "book:\n  title: Nested",
        "title: >\n  Long\n  title",
        "title: |-\n  Long",
        "title: >+\n  Long",
    ],
)
def test_front_matter_without_a_usable_title_stays_as_it_is(block):
    text = f"---\n{block}\n---\n# Heading\n"
    parsed = parse("a.md", text.encode())
    assert (parsed.title, parsed.text) == ("Heading", text)


@pytest.mark.parametrize(
    "text",
    [
        "---\ntitle: a\nbody",  # never closed
        "---\njust a sentence\n---\nbody",
        "---\n---\nbody",
        "\n---\ntitle: a\n---\nbody",  # not at the very top
        "----\ntitle: a\n----\nbody",
    ],
)
def test_anything_else_between_lines_is_ordinary_text(text):
    parsed = parse("doc.md", text.encode())
    assert (parsed.title, parsed.text) == ("doc", text)


def test_plain_text_has_no_front_matter():
    text = "---\ntitle: a\n---\nbody"
    parsed = parse("doc.txt", text.encode())
    assert (parsed.title, parsed.text) == ("doc", text)


def test_text_and_title_are_stored_with_composed_accents():
    parsed = parse("a.md", "# Wartos\u0301c\u0301\n\nz\u0307o\u0301\u0142w".encode())
    assert parsed.title == "Wartość"
    assert parsed.text == "# Wartość\n\nżółw"


def test_lines_stay_whole_when_splitting_by_line():
    rows = [f"Item number {i} | {i * 10} | 2026-01-31" for i in range(200)]
    chunks = chunk("\n".join(rows), by_line=True)
    assert len(chunks) > 1 and all(len(c) <= 1200 for c in chunks)
    assert [line for c in chunks for line in c.split("\n")] == rows


def test_a_line_over_the_limit_is_split_at_a_space():
    row = " | ".join(["cell"] * 30)
    chunks = chunk(f"first\n{row}\nlast", 50, by_line=True)
    assert chunks[0] == "first" and all(len(c) <= 50 for c in chunks)
    assert " ".join(" ".join(chunks).split()) == f"first {row} last"


@given(st.text(alphabet="ab \n", max_size=500), st.integers(min_value=1, max_value=50))
def test_splitting_by_line_loses_nothing(text, limit):
    chunks = chunk(text, limit, by_line=True)
    assert all(c.strip() and len(c) <= limit for c in chunks)
    assert "".join("".join(chunks).split()) == "".join(text.split())
