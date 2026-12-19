"""Strict typed decoding of the fixed, offline TXT/Markdown runner."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Literal

from platform_common.parser_sandbox import ParserLimits
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .chunking import TextChunk
from .container_journal import ContainerJournal
from .native_container import OwnedContainerTransport
from .text_core import PreparedText, Span, TextBlock, TextPreparationError, validate_text
from .text_execution import TextFormat, TextPreparation

TEXT_LIMITS = ParserLimits(15, 15, 512 * 1048576, 16 * 1048576, 32 * 1048576, 32)
# Hash of the approved execution settings; source/image identity is pinned separately.
TEXT_CONFIG_SHA256 = "0b4f7043bc1fb7e3014e2b164dd9d30aad8b73f3993f537ff458d0e6a7d88b98"
_ERRORS = frozenset(
    {
        "text_bytes_limit_or_empty",
        "text_invalid_utf8",
        "text_invalid_codepoint",
        "text_codepoint_limit",
        "text_normalized_limit",
        "text_empty_evidence",
        "text_block_limit",
        "text_document_limit",
        "text_normalization_invalid",
        "text_block_coverage",
        "text_table_mapping",
        "embedding_limit",
        "embedding_empty_segment",
        "chunk_work_limit",
        "chunk_count_limit",
        "grapheme_mapping_invalid",
        "text_output_limit",
        "text_format_invalid",
        "tokenizer_revision_mismatch",
        "tokenizer_assets_unavailable",
        "tokenizer_asset_mismatch",
        "tokenizer_dependency_unavailable",
        "tokenizer_dependency_mismatch",
        "tokenizer_load_failed",
        "tokenizer_input_invalid",
        "tokenizer_count_invalid",
        "grapheme_dependency_unavailable",
        "grapheme_dependency_mismatch",
        "markdown_dependency_unavailable",
        "markdown_dependency_mismatch",
    }
)
_Index = Annotated[int, Field(strict=True, ge=0, le=2000000)]
_Pair = tuple[_Index, _Index]


class TextSandboxError(RuntimeError):
    """Only allowlisted reason codes, never document previews or native stderr."""


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class _Block(_Wire):
    span: _Pair
    kind: Literal["text", "heading", "list", "table", "code"]
    heading_path: Annotated[tuple[str, ...], Field(max_length=32)]
    lines: _Pair | None
    table_rows: Annotated[tuple[_Pair, ...], Field(max_length=50000)]


class _Chunk(_Wire):
    span: _Pair
    context: str
    token_count: Annotated[int, Field(strict=True, ge=1, le=512)]


class _Document(_Wire):
    revision: Annotated[int, Field(strict=True, ge=1, le=1)]
    format: TextFormat
    original_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    unicode_data_version: str
    dependencies: dict[str, str]
    text: Annotated[str, Field(min_length=1, max_length=2000000)]
    transformations: tuple[
        Literal["leading_utf8_bom_removed", "newlines_to_lf", "unicode_to_nfc"], ...
    ]
    blocks: Annotated[tuple[_Block, ...], Field(min_length=1, max_length=50000)]
    chunks: Annotated[tuple[_Chunk, ...], Field(min_length=1, max_length=20000)]


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise TextSandboxError("text_output_invalid")
        result[key] = value
    return result


def decode_preparation(
    output: bytes, *, original_sha256: str, format: TextFormat
) -> TextPreparation:
    if not output or len(output) > TEXT_LIMITS.output_bytes:
        raise TextSandboxError("text_output_limit")
    try:
        record = json.loads(output, object_pairs_hook=_pairs)
        if isinstance(record, dict) and set(record) == {"error"}:
            reason = record["error"]
            raise TextSandboxError(
                reason if isinstance(reason, str) and reason in _ERRORS else "text_output_invalid"
            )
        wire = _Document.model_validate_json(output)
        if (
            wire.original_sha256 != original_sha256
            or wire.format != format
            or wire.unicode_data_version != unicodedata.unidata_version
            or wire.dependencies
            != {k: version(k) for k in ("markdown-it-py", "regex", "tokenizers", "transformers")}
        ):
            raise TextSandboxError("text_output_binding_mismatch")
        document = PreparedText(
            wire.text,
            wire.transformations,
            tuple(
                TextBlock(
                    Span(*b.span),
                    b.kind,
                    b.heading_path,
                    b.lines,
                    tuple(Span(*s) for s in b.table_rows),
                )
                for b in wire.blocks
            ),
        )
        validate_text(document)
        chunks = tuple(TextChunk(Span(*c.span), c.context, c.token_count) for c in wire.chunks)
        if any(c.span.end > len(document.text) for c in chunks):
            raise TextSandboxError("text_output_invalid")
        return TextPreparation(document, chunks)
    except (ValueError, TypeError, RecursionError, ValidationError, TextPreparationError):
        raise TextSandboxError("text_output_invalid") from None


class TextSandbox(OwnedContainerTransport):
    def __init__(
        self, docker_executable: Path, *, image_id: str, context: str, journal_path: Path
    ) -> None:
        if (
            not docker_executable.is_absolute()
            or not docker_executable.is_file()
            or re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None
            or context not in ("default", "desktop-linux")
        ):
            raise TextSandboxError("text_sandbox_configuration_invalid")
        super().__init__(
            docker_executable,
            context=context,
            image_id=image_id,
            owner_label="eap.c2.owner",
            error=TextSandboxError,
            reason_prefix="text",
            journal=ContainerJournal(journal_path, image_id=image_id, name_prefix="eap-c2"),
        )
        self._semaphore = asyncio.Semaphore(1)

    @property
    def has_durable_cleanup(self) -> bool:
        return self._journal is not None

    @property
    def image_id(self) -> str:
        return self._image_id

    async def check_ready(self) -> bool:
        if self._quarantined:
            return False
        try:
            async with asyncio.timeout(10):
                status, identity = await self._command(
                    ("image", "inspect", "--format", "{{.Id}}", self._image_id)
                )
                return status == 0 and identity.decode("ascii").strip() == self._image_id
        except (TimeoutError, UnicodeDecodeError, TextSandboxError):
            return False

    async def prepare(self, original: bytes, format: TextFormat) -> TextPreparation:
        if format not in ("txt", "md") or not 1 <= len(original) <= 5 * 1048576:
            raise TextSandboxError("text_input_limit")
        limits = ParserLimits(
            10 if format == "txt" else 15,
            *tuple(
                getattr(TEXT_LIMITS, n)
                for n in ("cpu_seconds", "memory_bytes", "temp_bytes", "output_bytes", "pids")
            ),
        )
        async with self._semaphore:
            output = await self.run_fixed(
                format.encode() + b"\n" + original,
                limits,
                name_prefix="eap-c2",
                reason_prefix="text",
            )
            task = asyncio.create_task(
                asyncio.to_thread(
                    decode_preparation,
                    output,
                    original_sha256=hashlib.sha256(original).hexdigest(),
                    format=format,
                )
            )
            cancelled = False
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
                except TextSandboxError:
                    if not cancelled:
                        raise
            if cancelled:
                await asyncio.gather(task, return_exceptions=True)
                raise asyncio.CancelledError
            return task.result()
