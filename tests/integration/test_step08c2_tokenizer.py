"""Real offline E5 tokenization, no inference/PG/MinIO/ingest issuer.

Assets must be explicitly provisioned before this qualification suite; missing
assets FAIL, never skip or silently download. Pure adapter/core qualification is
not the C2 worker/storage integration gate.
"""

import hashlib
import os
from dataclasses import replace
from pathlib import Path

import pytest
from jobs_worker.knowledge.chunking import ChunkOptions, passage_input, plan_chunks
from jobs_worker.knowledge.markdown_adapter import analyze_markdown
from jobs_worker.knowledge.text_adapters import TOKENIZER_ASSETS, LocalE5Tokenizer, UnicodeGraphemes
from jobs_worker.knowledge.text_core import (
    PreparationCancelled,
    Span,
    TextBlock,
    TextPreparationError,
    decode_text,
)
from platform_common.e5_identity import EMBEDDING_REVISION


@pytest.fixture(scope="module")
def tokenizer_assets():
    return Path(
        os.environ.get(
            "C2_E5_TOKENIZER_DIR",
            str(
                Path(__file__).resolve().parents[2]
                / "artifacts/step08c2-assets"
                / EMBEDDING_REVISION
            ),
        )
    )


@pytest.fixture(scope="module")
def counter(tokenizer_assets):
    return LocalE5Tokenizer(tokenizer_assets)


@pytest.fixture(scope="module")
def graphemes():
    return UnicodeGraphemes()


@pytest.mark.parametrize("expected", [511, 512, 513])
@pytest.mark.parametrize("context", ["", "a"])
def test_real_exact_prefix_context_special_tokens_boundaries(counter, graphemes, expected, context):
    # At this pin each space-separated 'a' is one token. Two prefix + two special.
    words = expected - 4 - bool(context)
    text = " ".join(["a"] * words)
    raw = decode_text(text.encode())
    document = replace(
        raw, blocks=(TextBlock(Span(0, len(text)), heading_path=(context,) if context else ()),)
    )
    assert counter.count(passage_input(text, context), special_tokens=True) == expected
    assert counter.count(passage_input(text, context), special_tokens=False) == expected - 2
    chunks = plan_chunks(document, counter, graphemes, ChunkOptions(512, 0))
    if expected <= 512:
        assert len(chunks) == 1
        assert chunks[0].token_count == expected
    else:
        assert len(chunks) > 1
    assert "".join(c.cited_text(document) for c in chunks) == text
    assert all(c.token_count <= 512 for c in chunks)


@pytest.mark.parametrize("format", ["txt", "md"])
def test_unicode_long_paragraph_short_tail_and_exact_spans(counter, graphemes, format):
    source = "  Tiếng Việt\t👩‍💻\r\n" + ("same a 👨‍👩‍👧‍👦 " * 800) + "\nEND"
    document = decode_text(source.encode())
    if format == "md":
        document = analyze_markdown(document)
    chunks = plan_chunks(document, counter, graphemes, ChunkOptions(384, 48))
    assert chunks[-1].cited_text(document).endswith("END")
    ends = {0, *graphemes.ends(document.text, 0, len(document.text))}
    coverage = [False] * len(document.text)
    previous = 0
    for chunk in chunks:
        assert chunk.span.start in ends and chunk.span.end in ends
        assert chunk.span.end > previous
        assert chunk.token_count == counter.count(
            chunk.embedding_input(document), special_tokens=True
        )
        assert chunk.token_count <= 384
        if chunk.span.start < previous:
            assert (
                counter.count(document.text[chunk.span.start : previous], special_tokens=False)
                <= 48
            )
        coverage[chunk.span.start : chunk.span.end] = [True] * (chunk.span.end - chunk.span.start)
        previous = chunk.span.end
    assert all(coverage)
    assert chunks == plan_chunks(document, counter, graphemes, ChunkOptions(384, 48))


def test_context_is_not_cited_evidence(counter, graphemes):
    document = analyze_markdown(decode_text(b"# Header\n\nEvidence only\n"))
    chunks = plan_chunks(document, counter, graphemes, ChunkOptions(384, 0))
    body = next(c for c in chunks if "Evidence" in c.cited_text(document))
    assert body.cited_text(document) == "Evidence only\n"
    assert body.embedding_input(document) == "passage: Header\nEvidence only\n"
    assert (
        hashlib.sha256(body.cited_text(document).encode()).digest()
        != hashlib.sha256(body.embedding_input(document).encode()).digest()
    )


def test_markdown_whitespace_gaps_do_not_become_empty_embedding_passages(counter, graphemes):
    document = analyze_markdown(decode_text(b"\n\n# A\n\nbody\n\nlast\n\n"))
    chunks = plan_chunks(document, counter, graphemes, ChunkOptions(384, 0))
    assert all(c.cited_text(document).strip() for c in chunks)
    assert "".join(c.cited_text(document) for c in chunks) == document.text


def test_single_grapheme_or_context_over_budget_fails_without_truncation(counter, graphemes):
    document = decode_text(("a" + "\u0301" * 3000).encode())
    assert len(list(graphemes.ends(document.text, 0, len(document.text)))) == 1
    with pytest.raises(TextPreparationError, match="embedding_limit"):
        plan_chunks(document, counter, graphemes, ChunkOptions(384, 0))
    document = decode_text(b"body")
    document = replace(document, blocks=(TextBlock(Span(0, 4), heading_path=("a " * 600,)),))
    with pytest.raises(TextPreparationError, match="embedding_limit"):
        plan_chunks(document, counter, graphemes, ChunkOptions(384, 0))


def test_missing_wrong_revision_tampered_assets_fail_closed(tmp_path):
    with pytest.raises(TextPreparationError, match="revision_mismatch"):
        LocalE5Tokenizer(tmp_path)
    snapshot = tmp_path / EMBEDDING_REVISION
    snapshot.mkdir()
    with pytest.raises(TextPreparationError, match="assets_unavailable"):
        LocalE5Tokenizer(snapshot)
    (snapshot / "tokenizer.json").write_bytes(b"{}")
    with pytest.raises(TextPreparationError, match="asset_mismatch"):
        LocalE5Tokenizer(snapshot)


@pytest.mark.parametrize("asset", list(TOKENIZER_ASSETS))
def test_every_local_asset_is_hash_verified_before_loading(tmp_path, tokenizer_assets, asset):
    snapshot = tmp_path / EMBEDDING_REVISION
    snapshot.mkdir()
    for name in TOKENIZER_ASSETS:
        data = (tokenizer_assets / name).read_bytes()
        if name == asset:
            data = bytes([data[0] ^ 1]) + data[1:]
        (snapshot / name).write_bytes(data)
    with pytest.raises(TextPreparationError, match="asset_mismatch"):
        LocalE5Tokenizer(snapshot)


def test_offline_matches_transformers_tokenizer(counter, tokenizer_assets, monkeypatch):
    import socket

    from transformers import AutoTokenizer

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network")

    monkeypatch.setattr(socket, "socket", forbidden)
    reference = AutoTokenizer.from_pretrained(
        str(tokenizer_assets), local_files_only=True, trust_remote_code=False
    )
    for text in [
        "passage: a a",
        "passage: Tiếng Việt\t👩‍💻\n",
        "passage: <s> & <mask>",
        "passage: a " * 600,
    ]:
        assert counter.count(text, special_tokens=True) == len(
            reference(text, truncation=False, padding=False)["input_ids"]
        )


def test_cold_tokenizer_load_is_offline(tokenizer_assets, monkeypatch):
    import socket

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network")

    monkeypatch.setattr(socket, "socket", forbidden)
    tokenizer = LocalE5Tokenizer(tokenizer_assets)
    assert tokenizer.count("passage: a a", special_tokens=True) == 6


def test_bounded_calls_chunks_and_cooperative_cancel(counter, graphemes):
    document = decode_text(("a " * 5000).encode())
    with pytest.raises(TextPreparationError, match="work_limit"):
        plan_chunks(document, counter, graphemes, ChunkOptions(384, 0, max_tokenizer_calls=1))
    with pytest.raises(TextPreparationError, match="count_limit"):
        plan_chunks(document, counter, graphemes, ChunkOptions(384, 0, max_chunks=1))
    calls = 0

    def cancel():
        nonlocal calls
        calls += 1
        if calls > 100:
            raise PreparationCancelled("cancelled")

    with pytest.raises(PreparationCancelled):
        plan_chunks(document, counter, graphemes, ChunkOptions(384, 0), checkpoint=cancel)
    assert calls == 101


@pytest.mark.parametrize("target,overlap", [(513, 0), (0, 0), (384, 49), (48, 48)])
def test_invalid_options_cannot_raise_token_cap(target, overlap):
    with pytest.raises(ValueError):
        ChunkOptions(target, overlap)
