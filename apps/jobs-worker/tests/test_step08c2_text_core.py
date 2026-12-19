"""Pure core goldens and fail-closed input tests; no database claims."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from jobs_worker.knowledge.markdown_adapter import analyze_markdown
from jobs_worker.knowledge.text_core import (
    PreparationCancelled,
    Span,
    TextBlock,
    TextLimits,
    TextPreparationError,
    decode_text,
    validate_text,
)

GOLDENS = json.loads(
    (Path(__file__).resolve().parents[3] / "tests/fixtures/step08c2/normalization.json").read_text(
        encoding="utf-8"
    )
)


@pytest.mark.parametrize("gold", GOLDENS, ids=[g["id"] for g in GOLDENS])
def test_normalized_bytes_and_full_source_coverage(gold):
    document = decode_text(gold["original"].encode())
    assert document.text.encode() == gold["expected"].encode()
    assert document.transformations == tuple(gold["transformations"])
    assert document.text_sha256 == hashlib.sha256(gold["expected"].encode()).hexdigest()
    assert (
        "".join(document.text[b.span.start : b.span.end] for b in document.blocks)
        == gold["expected"]
    )
    assert document.blocks[0].span.start == 0
    assert document.blocks[-1].span.end == len(gold["expected"])


@pytest.mark.parametrize(
    "data", [b"", b" \t\r\n", b"\xef\xbb\xbf", b"CANARY\xff", b"\x00", b"\xed\xa0\x80"]
)
def test_invalid_and_empty_evidence_rejected_without_content_in_error(data):
    with pytest.raises(TextPreparationError) as error:
        decode_text(data)
    assert "CANARY" not in str(error.value)
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__ or error.value.__context__ is None


@pytest.mark.parametrize(
    "limit,data",
    [
        (TextLimits(max_bytes=3), b"abcd"),
        (TextLimits(max_codepoints=2), b"abc"),
        (TextLimits(max_blocks=1), b"a\nb"),
    ],
)
def test_limits_reject_whole_file_without_clipping(limit, data):
    with pytest.raises(TextPreparationError, match="limit"):
        decode_text(data, limits=limit)


def test_exact_byte_and_codepoint_limit_is_accepted():
    document = decode_text("Việt".encode(), limits=TextLimits(max_bytes=6, max_codepoints=4))
    assert document.text == "Việt"


@pytest.mark.parametrize("spans", [[(1, 3)], [(0, 2), (1, 3)], [(0, 2)], [(0, 4)]])
def test_missing_overlapping_or_out_of_bounds_spans_denied(spans):
    document = decode_text(b"abc")
    with pytest.raises(TextPreparationError, match="coverage"):
        validate_text(replace(document, blocks=tuple(TextBlock(Span(*s)) for s in spans)))


def test_cancel_checkpoint_propagates_in_normalization_and_markdown():
    def cancel():
        raise PreparationCancelled("cancelled")

    with pytest.raises(PreparationCancelled):
        decode_text(b"abc", checkpoint=cancel)
    with pytest.raises(PreparationCancelled):
        analyze_markdown(decode_text(b"# Title"), checkpoint=cancel)


@pytest.mark.parametrize("invalid", ["a\x00b", "a\rb", "a\ud800b", "a\u0301"])
def test_forged_internal_text_still_requires_normalized_invariants(invalid):
    document = decode_text(b"abc")
    with pytest.raises(TextPreparationError, match="normalization_invalid"):
        validate_text(replace(document, text=invalid))


def test_markdown_structure_and_exact_native_row_maps_preserve_all_syntax():
    text = (
        "# Chính sách\n\n- một\n  - hai\n\n"
        "| A | B |\n|---|---|\n| 1 | 2 |\n\n"
        "```python\nprint('data')\n```\n"
        "<script>CANARY()</script>\n\n![ảnh](https://invalid.example/a.png)\n"
    )
    document = analyze_markdown(decode_text(text.encode()))
    assert document.text == text
    parts = [(b.kind, text[b.span.start : b.span.end]) for b in document.blocks]
    meaningful = [(kind, value) for kind, value in parts if value.strip()]
    assert meaningful == [
        ("heading", "# Chính sách\n"),
        ("list", "- một\n"),
        ("list", "  - hai\n"),
        ("table", "| A | B |\n|---|---|\n| 1 | 2 |\n"),
        ("code", "```python\nprint('data')\n```\n"),
        ("text", "<script>CANARY()</script>\n"),
        ("text", "![ảnh](https://invalid.example/a.png)\n"),
    ]
    table = next(b for b in document.blocks if b.kind == "table")
    assert [text[s.start : s.end] for s in table.table_rows] == ["| A | B |\n", "| 1 | 2 |\n"]
    assert all(b.heading_path == ("Chính sách",) for b in document.blocks)
    assert "".join(value for _, value in parts) == text
    assert table.lines == (5, 8)


def test_markdown_heading_paths_setext_code_and_repeated_substrings():
    text = "A\n===\n\nsame\n\n## B\n\nsame\n\n    # inert\n\n# C\n"
    document = analyze_markdown(decode_text(text.encode()))
    repeated = [b for b in document.blocks if text[b.span.start : b.span.end] == "same\n"]
    assert [(b.span.start, b.span.end) for b in repeated] == [(7, 12), (19, 24)]
    assert [b.heading_path for b in repeated] == [("A",), ("A", "B")]
    assert next(b for b in document.blocks if b.kind == "code").heading_path == ("A", "B")
    assert document.blocks[-1].heading_path == ("C",)


def test_markdown_never_opens_network_or_renders_untrusted_html(monkeypatch):
    import socket

    from markdown_it import MarkdownIt

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network/render")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(MarkdownIt, "render", forbidden)
    source = "<script>CANARY()</script>\n\n[link](http://169.254.169.254/) ![alt](https://example.invalid/x)\n"
    assert analyze_markdown(decode_text(source.encode())).text == source
