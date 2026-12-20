"""Bounded text-only chunk planning; no SQL, identity or processing success.

Caller supplies exact tokenizer and grapheme adapters. All chunks are contiguous
normalized source spans. Context is separate and never changes cited text.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol

from platform_common.e5_identity import MAX_EMBEDDING_TOKENS, MAX_TEXT_BYTES

from .text_core import (
    Checkpoint,
    PreparedText,
    Span,
    TextPreparationError,
    no_checkpoint,
    validate_text,
)


class TokenCounter(Protocol):
    def count(self, text: str, *, special_tokens: bool) -> int: ...


class GraphemeSegmenter(Protocol):
    def ends(self, text: str, start: int, end: int) -> Iterator[int]: ...


@dataclass(frozen=True, slots=True)
class ChunkOptions:
    """Explicit caller choice for experiments; not an approved ProfilePin."""

    target_tokens: int
    overlap_tokens: int
    max_chunks: int = 20_000
    max_tokenizer_calls: int = 200_000
    probe_codepoints: int = 4096

    def __post_init__(self) -> None:
        if (
            not 1 <= self.target_tokens <= MAX_EMBEDDING_TOKENS
            or not 0 <= self.overlap_tokens <= 48
            or self.overlap_tokens >= self.target_tokens
            or min(self.max_chunks, self.max_tokenizer_calls, self.probe_codepoints) <= 0
            or self.probe_codepoints > 4096
        ):
            raise ValueError("chunk_options_invalid")


@dataclass(frozen=True, slots=True)
class TextChunk:
    span: Span
    context: str
    token_count: int

    def cited_text(self, document: PreparedText) -> str:
        return document.text[self.span.start : self.span.end]

    def embedding_input(self, document: PreparedText) -> str:
        return passage_input(self.cited_text(document), self.context)


def passage_input(text: str, context: str = "") -> str:
    return "passage: " + (context + "\n" if context else "") + text


def plan_chunks(
    document: PreparedText,
    counter: TokenCounter,
    graphemes: GraphemeSegmenter,
    options: ChunkOptions,
    *,
    checkpoint: Checkpoint = no_checkpoint,
) -> tuple[TextChunk, ...]:
    validate_text(document)
    checkpoint()
    chunks: list[TextChunk] = []
    calls = 0

    def count(text: str, *, special_tokens: bool) -> int:
        nonlocal calls
        checkpoint()
        calls += 1
        if calls > options.max_tokenizer_calls:
            raise TextPreparationError("chunk_work_limit")
        result = counter.count(text, special_tokens=special_tokens)
        if result < 0:
            raise TextPreparationError("tokenizer_count_invalid")
        checkpoint()
        return result

    # Whitespace gaps belong to adjacent cited text, not empty E5 passages.
    # Native blocks stay unchanged; these are normalized spans only.
    regions: list[tuple[Span, str]] = []
    for block in document.blocks:
        checkpoint()
        if not document.text[block.span.start : block.span.end].strip():
            if regions:
                previous, context = regions[-1]
                regions[-1] = (Span(previous.start, block.span.end), context)
            continue
        first = block.span.start if regions else 0
        regions.append((Span(first, block.span.end), "\n".join(block.heading_path)))
    for region, context in regions:
        start = region.start
        while start < region.end:
            checkpoint()
            boundaries: list[int] = []
            # Bound the probe allocation. Do not cut a single large grapheme.
            for end in graphemes.ends(document.text, start, region.end):
                checkpoint()
                boundaries.append(end)
                if end - start >= options.probe_codepoints:
                    break
            if not boundaries:
                raise TextPreparationError("grapheme_mapping_invalid")
            choice = len(boundaries) - 1
            while True:
                end = boundaries[choice]
                source = document.text[start:end]
                embedding = passage_input(source, context)
                # Same byte ceiling as existing E5 passage API, including context.
                body = (context + "\n" if context else "") + source
                fits_bytes = len(body.encode()) <= MAX_TEXT_BYTES
                tokens = count(embedding, special_tokens=True) if fits_bytes else 513
                if fits_bytes and tokens <= options.target_tokens:
                    break
                if choice == 0:
                    # A large context or one grapheme cannot fit: no truncation.
                    raise TextPreparationError("embedding_limit")
                choice //= 2
            if not source.strip():
                raise TextPreparationError("embedding_empty_segment")
            chunks.append(TextChunk(Span(start, end), context, tokens))
            if len(chunks) > options.max_chunks:
                raise TextPreparationError("chunk_count_limit")
            next_start = end
            # Overlap only inside the same native block. It must make progress.
            if options.overlap_tokens and end < region.end:
                for candidate in reversed([start] + boundaries[:choice]):
                    if candidate <= start:
                        break
                    suffix = document.text[candidate:end]
                    if count(suffix, special_tokens=False) <= options.overlap_tokens:
                        next_start = candidate
                    else:
                        break
            start = next_start
    return tuple(chunks)
