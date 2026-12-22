"""Pure source integrity checks shared by index and publication consumers.

Inputs come from schema-validated immutable artifacts and trusted SQL snapshots.
These checks grant no authority: callers still own session/ACL/lease checks,
object reads, SQL bindings, index verification and transaction boundaries.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import cast

from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import validate_processing
from pydantic import JsonValue

_IDENTITY = ("tenant_id", "workspace_id", "base_id", "document_id", "document_version_id")


def validate_parse_manifest(manifest: Mapping[str, JsonValue], identity: Mapping[str, str]) -> None:
    coverage = cast(dict[str, JsonValue], manifest["coverage"])
    members = cast(list[JsonValue], manifest["chunks"])
    if any(manifest[key] != identity[key] for key in _IDENTITY):
        raise ValueError("source_identity_mismatch")
    if (
        coverage["complete"] is not True
        or coverage["missing_units"]
        or coverage["expected_units"] != coverage["covered_units"]
    ):
        raise ValueError("source_coverage_incomplete")
    if hashlib.sha256(canonical_intake(members)).hexdigest() != manifest["chunk_membership_sha256"]:
        raise ValueError("source_membership_digest_mismatch")


def validate_normalized_source(
    manifest: Mapping[str, JsonValue], normalized: Mapping[str, JsonValue]
) -> None:
    if (
        any(normalized[key] != manifest[key] for key in _IDENTITY)
        or normalized["processing_profile_sha256"] != manifest["processing_profile_sha256"]
        or normalized["text_sha256"] != manifest["normalized_text_sha256"]
        or hashlib.sha256(cast(str, normalized["text"]).encode()).hexdigest()
        != normalized["text_sha256"]
    ):
        raise ValueError("source_normalized_binding_mismatch")


def validate_source_chunks(
    manifest: Mapping[str, JsonValue],
    normalized: Mapping[str, JsonValue],
    chunks: Sequence[Mapping[str, JsonValue]],
) -> None:
    members = cast(list[dict[str, JsonValue]], manifest["chunks"])
    text = cast(str, normalized["text"])
    if not 1 <= len(chunks) <= 10000 or len(chunks) != len(members):
        raise ValueError("source_chunk_set_mismatch")
    for ordinal, (chunk, member) in enumerate(zip(chunks, members, strict=True)):
        metadata = cast(dict[str, JsonValue], chunk["metadata"])
        validate_processing("ChunkMetadata", metadata)
        if (
            chunk["id"],
            chunk["ordinal"],
            ordinal,
            metadata["locators"],
            metadata["content_hash"],
        ) != (
            member["chunk_id"],
            member["ordinal"],
            member["ordinal"],
            member["locators"],
            member["content_hash"],
        ) or hashlib.sha256(cast(str, chunk["content"]).encode()).hexdigest() != member[
            "content_hash"
        ]:
            raise ValueError("source_chunk_set_mismatch")
        span = cast(dict[str, JsonValue], cast(list[JsonValue], member["locators"])[0])
        if span["kind"] != "normalized_span":
            raise ValueError("source_span_mismatch")
        start, end = cast(int, span["start"]), cast(int, span["end"])
        if not 0 <= start < end <= len(text) or text[start:end] != chunk["content"]:
            raise ValueError("source_span_mismatch")
