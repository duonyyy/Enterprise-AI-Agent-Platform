"""Canonical parse artifacts and exact semantic replay before SQL activation."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import parse_processing, validate_processing
from platform_common.execution import LeaseIdentity
from pydantic import JsonValue

from .chunking import ChunkOptions, GraphemeSegmenter, TextChunk, TokenCounter, plan_chunks
from .markdown_adapter import analyze_markdown
from .office_artifacts import OfficeLocatorIndex, office_artifact, office_coverage
from .office_native import NativeOffice
from .pdf_artifacts import native_artifact, native_locators
from .pdf_native import NativePdf
from .pdf_ocr import PreparedPdfOcr, ocr_artifact
from .text_core import Checkpoint, PreparedText, Span, decode_text, no_checkpoint, validate_text

Payload = dict[str, JsonValue]


class ProcessingArtifactSource(Protocol):
    """Trusted SQL projection port; the pure serializer imports no SQL adapter."""

    @property
    def artifact_values(self) -> Mapping[str, object]: ...

    @property
    def prefix(self) -> str: ...


class ProcessingIntegrityError(ValueError):
    """Safe reason only, no content or validator payload."""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True)
class ArtifactPointer:
    key: str
    sha256: str
    size_bytes: int

    def payload(self) -> Payload:
        return {"key": self.key, "sha256": self.sha256, "size_bytes": self.size_bytes}


def pointer(prefix: str, data: bytes) -> ArtifactPointer:
    if not data or len(data) > 33554432:
        raise ProcessingIntegrityError("processing_artifact_limit")
    checksum = digest(data)
    return ArtifactPointer(prefix + "/" + checksum + ".json", checksum, len(data))


def attempt_prefix(snapshot: ProcessingArtifactSource, lease: LeaseIdentity) -> str:
    r = snapshot.artifact_values
    if (
        (lease.tenant_id, lease.workspace_id, lease.job_id, lease.run_id)
        != (
            str(r["tenant_id"]),
            str(r["workspace_id"]),
            str(r["runtime_job_id"]),
            None,
        )
        or lease.attempt < 1
        or str(UUID(lease.lease_token)) != lease.lease_token
    ):
        raise ProcessingIntegrityError("processing_attempt_binding")
    return f"{snapshot.prefix}/processing/{r['processing_profile_sha256']}/jobs/{lease.job_id}/attempts/{lease.lease_token}"


@dataclass(frozen=True, slots=True)
class ChunkRow:
    id: UUID
    ordinal: int
    content: str
    token_count: int
    metadata: Payload


@dataclass(frozen=True, slots=True)
class ParseArtifacts:
    normalized: bytes
    manifest: bytes
    chunks: tuple[ChunkRow, ...]
    native: bytes | None = None


def build_artifacts(
    snapshot: ProcessingArtifactSource,
    lease: LeaseIdentity,
    document: PreparedText,
    chunks: tuple[TextChunk, ...],
    pdf: NativePdf | None = None,
    *,
    checkpoint: Checkpoint = no_checkpoint,
    office: NativeOffice | None = None,
    pdf_ocr: PreparedPdfOcr | None = None,
) -> ParseArtifacts:
    checkpoint()
    validate_text(document)
    office_index = OfficeLocatorIndex(office) if office else None
    text_sha256 = document.text_sha256
    r = snapshot.artifact_values
    scope: Payload = {
        k: str(r[k])
        for k in ("tenant_id", "workspace_id", "base_id", "document_id", "document_version_id")
    }
    identity: list[JsonValue] = [
        scope[k]
        for k in ("tenant_id", "workspace_id", "base_id", "document_id", "document_version_id")
    ]
    profile_hash = str(r["processing_profile_sha256"])
    blocks: list[JsonValue] = []

    def locator(span: Span) -> Payload:
        return {
            "kind": "normalized_span",
            "artifact_sha256": text_sha256,
            "start": span.start,
            "end": span.end,
        }

    for ordinal, block in enumerate(document.blocks):
        checkpoint()
        block_id = str(
            uuid5(
                NAMESPACE_URL,
                canonical_intake(
                    [
                        "knowledge-block-v1",
                        *identity,
                        profile_hash,
                        ordinal,
                        block.kind,
                        block.span.start,
                        block.span.end,
                    ]
                ).decode(),
            )
        )
        value: Payload = {
            "block_id": block_id,
            "ordinal": ordinal,
            "kind": block.kind,
            "heading_path": list(block.heading_path),
            "span": locator(block.span),
            "native_locators": pdf_ocr.locators(block.span)
            if pdf_ocr
            else native_locators(pdf, document, block.span)
            if pdf
            else office_index.locators(block.span)
            if office_index
            else [],
        }
        if block.lines is not None:
            value["normalized_lines"] = list(block.lines)
        if block.table_rows:
            value["table_rows"] = [locator(span) for span in block.table_rows]
        blocks.append(value)
    plan = cast(Payload, r["admission_plan"])
    format_name = str(plan["extension"]).removeprefix(".")
    if (format_name == "pdf") != (pdf is not None or pdf_ocr is not None) or (
        pdf is not None and pdf_ocr is not None
    ):
        raise ProcessingIntegrityError("processing_format_mismatch")
    if (format_name in ("docx", "pptx")) != (office is not None):
        raise ProcessingIntegrityError("processing_format_mismatch")
    if office is not None and (
        office.format != format_name
        or office.document != document
        or office.missing
        or office.original_sha256 != str(r["checksum_sha256"]).strip()
    ):
        raise ProcessingIntegrityError("office_coverage_incomplete")
    if pdf is not None and pdf.original_sha256 != str(r["checksum_sha256"]).strip():
        raise ProcessingIntegrityError("processing_original_mismatch")
    if pdf_ocr is not None and (
        pdf_ocr.document != document
        or pdf_ocr.pdf.original_sha256 != str(r["checksum_sha256"]).strip()
        or cast(Payload, r["processing_profile"])["ocr"] is None
    ):
        raise ProcessingIntegrityError("ocr_coverage_incomplete")
    native = (
        ocr_artifact(scope, profile_hash, pdf_ocr)
        if pdf_ocr
        else native_artifact(scope, profile_hash, pdf)
        if pdf
        else office_artifact(scope, profile_hash, office)
        if office
        else None
    )
    native_ref = pointer(attempt_prefix(snapshot, lease), native) if native else None
    normalized: Payload = {
        "schema_version": "1.0",
        **scope,
        "format": format_name,
        "normalization_revision": "nfc-lf-v1",
        "text": document.text,
        "text_sha256": text_sha256,
        "blocks": blocks,
        "processing_profile_sha256": profile_hash,
        "transformations": list(document.transformations),
    }
    validate_processing("NormalizedArtifact", normalized)
    normalized_bytes = canonical_intake(normalized)
    ref = pointer(attempt_prefix(snapshot, lease), normalized_bytes)
    members: list[JsonValue] = []
    rows: list[ChunkRow] = []
    for ordinal, chunk in enumerate(chunks):
        checkpoint()
        content = chunk.cited_text(document)
        content_hash, embedding_hash = (
            digest(content.encode()),
            digest(chunk.embedding_input(document).encode()),
        )
        chunk_id = uuid5(
            NAMESPACE_URL,
            canonical_intake(
                [
                    "knowledge-chunk-v1",
                    *identity,
                    profile_hash,
                    ordinal,
                    content_hash,
                ]
            ).decode(),
        )
        locators: list[JsonValue] = [locator(chunk.span)]
        if pdf:
            locators.extend(native_locators(pdf, document, chunk.span))
        if pdf_ocr:
            locators.extend(pdf_ocr.locators(chunk.span))
        if office_index:
            locators.extend(office_index.locators(chunk.span))
        member: Payload = {
            "chunk_id": str(chunk_id),
            "ordinal": ordinal,
            "content_hash": content_hash,
            "embedding_input_hash": embedding_hash,
            "token_count": chunk.token_count,
            "locators": locators,
        }
        validate_processing("ChunkMember", member)
        members.append(member)
        metadata: Payload = {
            "schema_version": "1.0",
            "content_hash": content_hash,
            "embedding_input_hash": embedding_hash,
            "locators": locators,
            "heading_path": cast(list[JsonValue], chunk.context.split("\n"))
            if chunk.context
            else [],
            "normalized_text_sha256": text_sha256,
            "processing_profile_sha256": profile_hash,
        }
        validate_processing("ChunkMetadata", metadata)
        rows.append(ChunkRow(chunk_id, ordinal, content, chunk.token_count, metadata))
    units: list[JsonValue] = [cast(Payload, b)["block_id"] for b in blocks]
    if pdf:
        units = [f"page:{p.number}" for p in pdf.assessment.pages]
    if pdf_ocr:
        units = [f"page:{p.number}" for p in pdf_ocr.pdf.assessment.pages]
        units.extend(
            f"page:{r.region.page.number}:region:{r.region.ordinal}"
            for r in pdf_ocr.pdf.required_regions
        )
    manifest: Payload = {
        "schema_version": "1.0",
        **scope,
        "format": format_name,
        "profile": cast(Payload, r["processing_profile"]),
        "processing_profile_sha256": profile_hash,
        "normalized_text_sha256": text_sha256,
        "original": {
            "key": str(r["object_key"]),
            "sha256": str(r["checksum_sha256"]).strip(),
            "size_bytes": cast(int, r["file_size_bytes"]),
        },
        "normalized": ref.payload(),
        "native": native_ref.payload() if native_ref else None,
        "coverage": office_coverage(office)
        if office
        else {
            "expected_units": units,
            "covered_units": units,
            "missing_units": [],
            "complete": True,
        },
        "chunks": members,
        "chunk_membership_sha256": digest(canonical_intake(members)),
        "stage": "parse_chunk",
    }
    validate_processing("ParseManifest", manifest)
    return ParseArtifacts(normalized_bytes, canonical_intake(manifest), tuple(rows), native)


def validate_artifacts(
    snapshot: ProcessingArtifactSource,
    lease: LeaseIdentity,
    normalized: bytes,
    manifest: bytes,
    counter: TokenCounter,
    graphemes: GraphemeSegmenter,
    original: bytes,
    pdf: NativePdf | None = None,
    native: bytes | None = None,
    *,
    checkpoint: Checkpoint = no_checkpoint,
    prepared_text: PreparedText | None = None,
    office: NativeOffice | None = None,
    pdf_ocr: PreparedPdfOcr | None = None,
) -> ParseArtifacts:
    checkpoint()
    parse_processing("NormalizedArtifact", normalized, limit_bytes=33554432)
    parse_processing("ParseManifest", manifest, limit_bytes=33554432)
    try:
        if digest(original) != str(snapshot.artifact_values["checksum_sha256"]).strip():
            raise ProcessingIntegrityError("processing_original_mismatch")
        extension = cast(Payload, snapshot.artifact_values["admission_plan"])["extension"]
        if extension in (".docx", ".pptx"):
            if (
                office is None
                or office.document is None
                or office.missing
                or pdf is not None
                or prepared_text is not None
            ):
                raise ProcessingIntegrityError("office_coverage_incomplete")
            document = office.document
        elif extension == ".pdf":
            if prepared_text is not None:
                raise ProcessingIntegrityError("processing_format_mismatch")
            if pdf_ocr is not None:
                if pdf is not None or pdf_ocr.document is None:
                    raise ProcessingIntegrityError("ocr_coverage_incomplete")
                document = pdf_ocr.document
            elif pdf is None or pdf.text is None or pdf.assessment.route != "text_covered":
                raise ProcessingIntegrityError("pdf_coverage_incomplete")
            else:
                document = pdf.text
        else:
            if pdf is not None or native is not None:
                raise ProcessingIntegrityError("processing_format_mismatch")
            document = prepared_text if prepared_text is not None else decode_text(original)
        if extension == ".md" and prepared_text is None:
            document = analyze_markdown(document)
        # Exact independent recount/coverage/identity checks. No count-only replay
        # or trusting token_count supplied by an execution adapter.
        planned = plan_chunks(
            document, counter, graphemes, ChunkOptions(384, 48), checkpoint=checkpoint
        )
        expected = build_artifacts(
            snapshot,
            lease,
            document,
            planned,
            pdf,
            checkpoint=checkpoint,
            office=office,
            pdf_ocr=pdf_ocr,
        )
        if (
            expected.normalized != normalized
            or expected.manifest != manifest
            or expected.native != native
        ):
            raise ProcessingIntegrityError("parse_artifact_semantics")
        return expected
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProcessingIntegrityError("parse_artifact_semantics") from None
