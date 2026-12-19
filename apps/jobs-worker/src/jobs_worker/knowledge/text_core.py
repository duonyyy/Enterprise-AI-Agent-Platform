"""Lossless normalized-text analysis, independent of storage and authority.

Offsets address NFC/LF Unicode codepoints only, never original byte positions.
No artifact serializer or scope/profile/chunk identity is invented here.
"""

from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

BlockKind = Literal["text", "heading", "list", "table", "code"]


class TextPreparationError(ValueError):
    """Safe reason code only; document text must never enter diagnostics."""


class PreparationCancelled(RuntimeError):
    """The caller's cancellation/deadline checkpoint rejected more work."""


def no_checkpoint() -> None:
    """Pure synchronous callers may have no cancellation source."""


Checkpoint = Callable[[], None]


@dataclass(frozen=True, slots=True)
class TextLimits:
    """Local safety ceilings, not a qualified production processing profile."""

    max_bytes: int = 5 * 1_048_576
    max_codepoints: int = 2_000_000
    max_blocks: int = 50_000

    def __post_init__(self) -> None:
        if min(self.max_bytes, self.max_codepoints, self.max_blocks) <= 0:
            raise ValueError("text_limits_invalid")


DEFAULT_TEXT_LIMITS = TextLimits()


@dataclass(frozen=True, slots=True)
class Span:
    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end <= self.start:
            raise ValueError("text_span_invalid")


@dataclass(frozen=True, slots=True)
class TextBlock:
    span: Span
    kind: BlockKind = "text"
    heading_path: tuple[str, ...] = ()
    # Actual normalized source line ranges, 0-based half-open. No raw-byte claim.
    lines: tuple[int, int] | None = None
    table_rows: tuple[Span, ...] = ()


@dataclass(frozen=True, slots=True)
class PreparedText:
    text: str
    transformations: tuple[str, ...]
    blocks: tuple[TextBlock, ...]

    @property
    def text_sha256(self) -> str:
        """Digest of text bytes; deliberately NOT a whole JSON artifact digest."""
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def decode_text(
    original: bytes,
    *,
    limits: TextLimits = DEFAULT_TEXT_LIMITS,
    checkpoint: Checkpoint = no_checkpoint,
) -> PreparedText:
    checkpoint()
    if not original or len(original) > limits.max_bytes:
        raise TextPreparationError("text_bytes_limit_or_empty")
    try:
        raw = original.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        # Do not attach the exception's raw byte preview to an outer error chain.
        raise TextPreparationError("text_invalid_utf8") from None
    if "\x00" in raw or any(0xD800 <= ord(value) <= 0xDFFF for value in raw):
        raise TextPreparationError("text_invalid_codepoint")
    if len(raw) > limits.max_codepoints:
        raise TextPreparationError("text_codepoint_limit")
    changes: list[str] = []
    if raw.startswith("\ufeff"):
        raw = raw[1:]
        changes.append("leading_utf8_bom_removed")
    checkpoint()
    lf = raw.replace("\r\n", "\n").replace("\r", "\n")
    if lf != raw:
        changes.append("newlines_to_lf")
    text = unicodedata.normalize("NFC", lf)
    if text != lf:
        changes.append("unicode_to_nfc")
    if len(text) > limits.max_codepoints or len(text.encode()) > limits.max_bytes:
        raise TextPreparationError("text_normalized_limit")
    # Whitespace-only files have no evidence. Never strip useful edge whitespace.
    if not text.strip():
        raise TextPreparationError("text_empty_evidence")
    checkpoint()
    blocks: list[TextBlock] = []
    start = 0
    for line in text.splitlines(keepends=True):
        checkpoint()
        end = start + len(line)
        if line.isspace() and blocks:
            previous = blocks[-1]
            blocks[-1] = TextBlock(Span(previous.span.start, end))
        else:
            blocks.append(TextBlock(Span(start, end)))
        if len(blocks) > limits.max_blocks:
            raise TextPreparationError("text_block_limit")
        start = end
    result = PreparedText(text, tuple(changes), tuple(blocks))
    validate_text(result, limits=limits)
    return result


def validate_text(document: PreparedText, *, limits: TextLimits = DEFAULT_TEXT_LIMITS) -> None:
    """Every codepoint is owned exactly once; no missing text or fake gaps."""
    if (
        "\x00" in document.text
        or "\r" in document.text
        or any(0xD800 <= ord(value) <= 0xDFFF for value in document.text)
        or unicodedata.normalize("NFC", document.text) != document.text
    ):
        raise TextPreparationError("text_normalization_invalid")
    if (
        not document.text.strip()
        or len(document.text) > limits.max_codepoints
        or len(document.text.encode()) > limits.max_bytes
        or not document.blocks
        or len(document.blocks) > limits.max_blocks
    ):
        raise TextPreparationError("text_document_limit")
    position = 0
    for block in document.blocks:
        if block.span.start != position or block.span.end > len(document.text):
            raise TextPreparationError("text_block_coverage")
        row_end = block.span.start
        for row in block.table_rows:
            if row.start < row_end or row.end > block.span.end:
                raise TextPreparationError("text_table_mapping")
            row_end = row.end
        position = block.span.end
    if position != len(document.text):
        raise TextPreparationError("text_block_coverage")
