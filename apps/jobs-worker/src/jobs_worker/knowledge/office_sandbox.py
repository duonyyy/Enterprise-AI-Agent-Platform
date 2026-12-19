"""Strict Office wire boundary over the existing owned-container transport."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
from dataclasses import fields
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Literal

from platform_common.parser_sandbox import ParserLimits
from pydantic import Field, ValidationError

from .chunking import TextChunk
from .container_journal import ContainerJournal
from .native_container import OwnedContainerTransport
from .office_execution import OfficePreparation
from .office_native import NativeOffice, OfficeFormat, OfficeUnit, UnitKind
from .text_core import PreparedText, Span, TextBlock, validate_text
from .text_sandbox import _ERRORS, _Block, _Chunk, _Wire

OFFICE_LIMITS = ParserLimits(120, 120, 1024 * 1048576, 256 * 1048576, 32 * 1048576, 32)
OFFICE_CONFIG_SHA256 = "5a97a3aede8671bb66e9c594fdff7d4ad5608bf871b7496a7bae45f449e8a9d5"
_Index = Annotated[int, Field(strict=True, ge=0, le=50000)]
_Shape = Annotated[int, Field(strict=True, ge=1, le=4294967295)]


class OfficeSandboxError(RuntimeError):
    """No native stderr or source text in errors."""


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("office_output_invalid")
        result[key] = value
    return result


class _Unit(_Wire):
    unit_id: Annotated[str, Field(pattern=r"^office:[0-9]{1,5}$")]
    kind: UnitKind
    part: Annotated[str, Field(min_length=1, max_length=1024)]
    text: Annotated[str, Field(max_length=2000000)]
    paragraph: _Index | None
    table: _Index | None
    row: _Index | None
    column: _Index | None
    row_span: Annotated[int, Field(strict=True, ge=1, le=50000)]
    column_span: Annotated[int, Field(strict=True, ge=1, le=50000)]
    header: bool
    slide: Annotated[int, Field(strict=True, ge=1, le=200)] | None
    slide_id: _Shape | None
    shape_id: _Shape | None
    group_path: Annotated[tuple[_Shape, ...], Field(max_length=16)]
    hidden: bool
    start: Annotated[int, Field(strict=True, ge=0, le=2000000)] | None
    end: Annotated[int, Field(strict=True, ge=1, le=2000000)] | None
    outcome: Literal["covered", "blank", "unsupported"]
    reason: Annotated[str, Field(pattern=r"^office_[a-z_]{1,100}$")] | None


class _OfficeWire(_Wire):
    revision: Annotated[int, Field(strict=True, ge=1, le=1)]
    format: OfficeFormat
    original_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    unicode_data_version: str
    dependencies: dict[str, str]
    text: Annotated[str, Field(min_length=1, max_length=2000000)] | None
    transformations: tuple[Literal["newlines_to_lf", "unicode_to_nfc"], ...]
    blocks: Annotated[tuple[_Block, ...], Field(max_length=50000)]
    chunks: Annotated[tuple[_Chunk, ...], Field(max_length=20000)]
    units: Annotated[tuple[_Unit, ...], Field(min_length=1, max_length=50000)]


def decode_office(
    output: bytes, *, original_sha256: str, format: OfficeFormat
) -> OfficePreparation:
    if not output or len(output) > OFFICE_LIMITS.output_bytes:
        raise OfficeSandboxError("office_output_limit")
    try:
        record = json.loads(output, object_pairs_hook=_pairs)
        if isinstance(record, dict) and set(record) == {"error"}:
            # Fixed runner emits only fixed policy codes. The host never echoes
            # arbitrary child output, even if the child was compromised.
            reason = record["error"]
            allowed = _ERRORS | OFFICE_ERRORS
            raise OfficeSandboxError(
                reason if isinstance(reason, str) and reason in allowed else "office_output_invalid"
            )
        wire = _OfficeWire.model_validate_json(output)
        if (
            wire.original_sha256 != original_sha256
            or wire.format != format
            or wire.unicode_data_version != unicodedata.unidata_version
            or wire.dependencies
            != {k: version(k) for k in ("markdown-it-py", "regex", "tokenizers", "transformers")}
        ):
            raise OfficeSandboxError("office_output_binding_mismatch")
        units = tuple(
            OfficeUnit(**{f.name: getattr(u, f.name) for f in fields(OfficeUnit)})
            for u in wire.units
        )
        if any(u.unit_id != f"office:{i}" for i, u in enumerate(units)):
            raise OfficeSandboxError("office_unit_identity_invalid")
        document = None
        if wire.text is not None:
            if any(u.outcome == "unsupported" for u in units):
                raise OfficeSandboxError("office_coverage_incomplete")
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
        elif wire.blocks or wire.chunks:
            raise OfficeSandboxError("office_coverage_incomplete")
        for unit in units:
            if format == "docx" and (
                unit.kind not in ("docx_paragraph", "docx_table_cell", "unsupported")
                or unit.slide is not None
                or unit.slide_id is not None
                or unit.shape_id is not None
                or unit.group_path
                or unit.hidden
            ):
                raise OfficeSandboxError("office_unit_binding_invalid")
            if format == "pptx" and (
                unit.kind.startswith("docx")
                or (unit.kind != "unsupported" and (unit.slide is None or unit.slide_id is None))
                or ((unit.slide is None) != (unit.slide_id is None))
            ):
                raise OfficeSandboxError("office_unit_binding_invalid")
            if unit.outcome == "unsupported":
                if unit.reason is None or unit.start is not None or unit.end is not None:
                    raise OfficeSandboxError("office_unit_span_invalid")
            elif unit.reason is not None:
                raise OfficeSandboxError("office_unit_span_invalid")
            if (unit.start is None) != (unit.end is None):
                raise OfficeSandboxError("office_unit_span_invalid")
            if (
                unit.start is not None
                and unit.end is not None
                and (
                    document is None
                    or not 0 <= unit.start < unit.end <= len(document.text)
                    or document.text[unit.start : unit.end]
                    != unicodedata.normalize(
                        "NFC", unit.text.replace("\r\n", "\n").replace("\r", "\n")
                    )
                )
            ):
                raise OfficeSandboxError("office_unit_span_invalid")
            if document is not None and unit.text and unit.kind != "slide" and unit.start is None:
                raise OfficeSandboxError("office_unit_span_invalid")
        if document is not None:
            expected = "\n".join(
                unicodedata.normalize("NFC", u.text.replace("\r\n", "\n").replace("\r", "\n"))
                for u in units
                if u.kind != "slide"
            )
            if expected != document.text:
                raise OfficeSandboxError("office_unit_coverage_invalid")
        chunks = tuple(TextChunk(Span(*c.span), c.context, c.token_count) for c in wire.chunks)
        if document is not None and (
            not chunks or any(c.span.end > len(document.text) for c in chunks)
        ):
            raise OfficeSandboxError("office_output_invalid")
        return OfficePreparation(NativeOffice(format, original_sha256, units, document), chunks)
    except (ValueError, TypeError, RecursionError, ValidationError):
        raise OfficeSandboxError("office_output_invalid") from None


OFFICE_ERRORS = frozenset(
    {
        "archive_input_limit",
        "archive_end_invalid",
        "archive_directory_invalid",
        "archive_name_invalid",
        "archive_extra_invalid",
        "archive_extra_unsupported",
        "archive_overlap_or_gap",
        "archive_local_mismatch",
        "archive_stream_mismatch",
        "archive_stream_invalid",
        "archive_descriptor_mismatch",
        "archive_path_invalid",
        "archive_path_collision",
        "archive_entry_limit",
        "archive_entry_type_unsupported",
        "archive_header_invalid",
        "archive_expansion_limit",
        "archive_embedded_content_unsupported",
        "archive_chunk_limit",
        "archive_entry_unfinished",
        "archive_no_active_entry",
        "archive_incomplete",
        "relationship_external_or_mode_unsupported",
        "relationship_target_invalid",
        "relationship_root_escape",
        "relationship_target_missing",
        "office_xml_feature_unsupported",
        "office_xml_limit",
        "office_xml_text_limit",
        "office_xml_invalid",
        "office_content_types_invalid",
        "office_content_types_unsupported",
        "office_content_type_missing",
        "office_part_membership_invalid",
        "office_relationship_owner_invalid",
        "office_relationship_invalid",
        "office_relationship_unsupported",
        "office_relationship_type_unsupported",
        "office_relationship_reference_invalid",
        "office_native_index_invalid",
        "office_native_boolean_invalid",
        "office_unit_limit",
        "office_text_limit",
        "office_empty_evidence",
        "office_style_reference_invalid",
        "office_numbering_reference_invalid",
        "office_table_grid_invalid",
        "office_table_grid_unsupported",
        "office_table_merge_invalid",
        "office_cell_text_missing",
        "office_group_limit",
        "office_shape_limit",
        "office_shape_identity_invalid",
        "office_slide_limit",
        "office_slide_membership_invalid",
        "office_slide_identity_invalid",
        "office_slide_invalid",
        "office_notes_invalid",
        "office_layout_invalid",
        "office_document_invalid",
        "office_main_part_invalid",
        "office_input_limit",
        "office_output_limit",
    }
)


class OfficeSandbox(OwnedContainerTransport):
    def __init__(
        self, docker_executable: Path, *, image_id: str, context: str, journal_path: Path
    ) -> None:
        if (
            not docker_executable.is_absolute()
            or not docker_executable.is_file()
            or re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None
            or context not in ("default", "desktop-linux")
        ):
            raise OfficeSandboxError("office_sandbox_configuration_invalid")
        super().__init__(
            docker_executable,
            context=context,
            image_id=image_id,
            owner_label="eap.c3.owner",
            error=OfficeSandboxError,
            reason_prefix="office",
            journal=ContainerJournal(journal_path, image_id=image_id, name_prefix="eap-c3"),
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
        except (TimeoutError, UnicodeDecodeError, OfficeSandboxError):
            return False

    async def prepare(self, original: bytes, format: OfficeFormat) -> OfficePreparation:
        if (
            format not in ("docx", "pptx")
            or not 1 <= len(original) <= (10 if format == "docx" else 25) * 1048576
        ):
            raise OfficeSandboxError("office_input_limit")
        async with self._semaphore:
            output = await self.run_fixed(
                format.encode() + b"\n" + original,
                OFFICE_LIMITS,
                name_prefix="eap-c3",
                reason_prefix="office",
            )
            task = asyncio.create_task(
                asyncio.to_thread(
                    decode_office,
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
                except OfficeSandboxError:
                    if not cancelled:
                        raise
            if cancelled:
                await asyncio.gather(task, return_exceptions=True)
                raise asyncio.CancelledError
            return task.result()
