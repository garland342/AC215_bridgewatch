import pytest
from ingest import chunk_document, closes_fence, split_lines, split_sections, tokenizer


@pytest.mark.parametrize("fence,language", [("```", "python"), ("~~~", "python")])
def test_large_code_example_keeps_every_line_and_balanced_fences(fence, language):
    lines = [f"print({number})" for number in range(700)]
    example = f"{fence}{language}\n" + "\n".join(lines) + f"\n{fence}"
    chunks = [body for _, body in chunk_document("# Example\n\n" + example) if "print(" in body]
    assert len(chunks) > 1
    actual = []
    for chunk in chunks:
        chunk_lines = chunk.splitlines()
        opening = chunk_lines.index(fence + language)
        assert chunk_lines[-1] == fence
        assert sum(line.startswith(fence) for line in chunk_lines) == 2
        assert len(tokenizer().encode(chunk)) <= 700
        actual.extend(chunk_lines[opening + 1:-1])
    assert actual == lines


def test_short_example_stays_whole():
    example = "```python\n# Not a heading\nprint('hello')\n```"
    chunks = list(chunk_document("# Heading\n\n" + example))
    assert sum(example in body for _, body in chunks) == 1


def test_shorter_nested_fence_does_not_close_outer_fence():
    text = "# Parent\n\n````markdown\n```python\n# Not a section\n```\n````\n\n## Real section\nText"
    sections = list(split_sections(text))
    assert [section for section, _ in sections] == ["Parent", "Parent > Real section"]
    assert "# Not a section" in sections[0][1]


def test_heading_context_handles_skipped_levels():
    sections = list(split_sections("# Root\n\n### Deep\nText\n\n## Peer\nOther"))
    assert [section for section, _ in sections] == ["Root", "Root > Deep", "Root > Peer"]


def test_long_unicode_line_is_lossless_and_bounded():
    text = "🧪日本語 " * 1000
    pieces = split_lines(text, 100)
    assert "".join(pieces) == text
    assert all(len(tokenizer().encode(piece)) <= 100 for piece in pieces)
    assert all("\ufffd" not in piece for piece in pieces)


def test_oversized_prose_list_is_bounded():
    text = "# Changes\n\n" + "\n".join(f"- Change number {i}: a useful update." for i in range(1000))
    chunks = list(chunk_document(text))
    assert len(chunks) > 1
    assert all(len(tokenizer().encode(body)) <= 700 for _, body in chunks)
    for i in range(1000):
        assert sum(f"- Change number {i}: a useful update." in body.splitlines() for _, body in chunks) == 1


def test_minified_code_line_remains_reconstructible_from_ordered_chunks():
    line = "print('x');" * 2000
    chunks = [body for _, body in chunk_document("# Example\n\n```python\n" + line + "\n```") if "```python" in body]
    parts = [body.split("```python\n", 1)[1].removesuffix("\n```") for body in chunks]
    assert "".join(parts) == line
    assert all(len(tokenizer().encode(body)) <= 700 for body in chunks)


def test_large_unclosed_fence_fails_clearly():
    with pytest.raises(ValueError, match="unclosed"):
        list(chunk_document("# Example\n\n```python\n" + "print('x')\n" * 700))


def test_fence_requires_matching_character_and_sufficient_length():
    assert closes_fence("````", "```")
    assert not closes_fence("```", "````")
    assert not closes_fence("~~~", "```")
