"""Exact SQL/object bindings for compatible v1 and approved v2 intake.

Integrity and scope are not execution authority. The v2 URN is a selector;
consumers still require authenticated grants, current IAM/session and fencing.
"""

import hashlib
import json
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from pydantic import JsonValue

from agent_contracts.knowledge import validate_knowledge
from agent_contracts.knowledge_processing import validate_processing


class IntakeBindingError(ValueError):
    """Intake bytes do not match the authoritative SQL identity."""


@dataclass(frozen=True, slots=True)
class IntakeBinding:
    """Expected values loaded from SQL under trusted scope, never from payload."""

    tenant_id: UUID
    workspace_id: UUID
    base_id: UUID
    document_id: UUID
    document_version_id: UUID
    runtime_job_id: UUID
    ingestion_job_id: UUID
    uploader_id: UUID
    original_sha256: str
    profile_sha256: str
    intake_sha256: str
    intake_size_bytes: int

    @property
    def version_prefix(self) -> str:
        return (
            f"tenants/{self.tenant_id}/workspaces/{self.workspace_id}/knowledge/"
            f"{self.base_id}/{self.document_id}/{self.document_version_id}"
        )


def canonical_intake(value: JsonValue) -> bytes:
    """Match the 08-B producer's JSON encoding, not a new hash convention."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def validate_intake_binding(
    payload: dict[str, JsonValue], intake: dict[str, JsonValue], binding: IntakeBinding
) -> None:
    """Validate both canonical boundaries and exact SQL/hash/ref/plan bindings.

    Callers must verify object readback bytes against SQL before decoding, and
    must separately authorize execution. A UUID or ArtifactRef is no credential.
    """
    if payload.get("schema_version") == "2.0":
        validate_processing("IngestionPayloadV2", payload)
        validate_processing("IntakeArtifactV2", intake)
        if payload["authority_ref"] != "urn:eap:ingest-grant:v1:" + str(binding.runtime_job_id):
            raise IntakeBindingError("Intake authority selector mismatch")
    else:
        validate_knowledge("IngestionPayload", payload)
        validate_knowledge("IntakeArtifact", intake)
    for field in (
        "tenant_id",
        "workspace_id",
        "base_id",
        "document_id",
        "document_version_id",
        "runtime_job_id",
        "ingestion_job_id",
        "uploader_id",
    ):
        expected = str(getattr(binding, field))
        if payload[field] != expected or intake[field] != expected:
            raise IntakeBindingError("Intake identity mismatch")
    if (
        payload["original_sha256"] != binding.original_sha256
        or payload["profile_sha256"] != binding.profile_sha256
        or intake["profile_sha256"] != binding.profile_sha256
        or hashlib.sha256(canonical_intake(intake["admission_plan"])).hexdigest()
        != binding.profile_sha256
        or payload["authority_ref"] != intake["authority_ref"]
    ):
        raise IntakeBindingError("Intake digest or pin mismatch")
    ref = cast(dict[str, JsonValue], payload["intake"])
    original = cast(dict[str, JsonValue], intake["original"])
    metadata = cast(dict[str, JsonValue], intake["metadata"])
    serialized = canonical_intake(intake)
    if (
        ref["key"] != f"{binding.version_prefix}/intake/{binding.intake_sha256}.json"
        or ref["sha256"] != binding.intake_sha256
        or ref["size_bytes"] != binding.intake_size_bytes
        or len(serialized) != binding.intake_size_bytes
        or hashlib.sha256(serialized).hexdigest() != binding.intake_sha256
        or original["key"] != f"{binding.version_prefix}/original/{binding.original_sha256}"
        or original["sha256"] != binding.original_sha256
        or metadata["checksum_sha256"] != binding.original_sha256
        or original["size_bytes"] != metadata["size_bytes"]
    ):
        raise IntakeBindingError("Intake artifact reference mismatch")
