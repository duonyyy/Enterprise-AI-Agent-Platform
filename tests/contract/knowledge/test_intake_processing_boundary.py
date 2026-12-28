"""Canonical 08-B consumer negatives; no unapproved processing schema promotion."""

import hashlib
from dataclasses import replace
from uuid import uuid4

import pytest
from agent_contracts.knowledge_intake import (
    IntakeBinding,
    IntakeBindingError,
    canonical_intake,
    validate_intake_binding,
)
from control_api.modules.knowledge.dto.validation import metadata_plan
from jsonschema import ValidationError
from platform_common.parser_sandbox import (
    DisabledParserSandbox,
    ParserLimits,
    ParserSandboxUnavailable,
    validate_parser_output,
)


@pytest.fixture
def packet():
    ids = {
        name: uuid4()
        for name in (
            "tenant_id",
            "workspace_id",
            "base_id",
            "document_id",
            "document_version_id",
            "runtime_job_id",
            "ingestion_job_id",
            "uploader_id",
        )
    }
    original_hash = hashlib.sha256(b"synthetic").hexdigest()
    metadata = {
        "title": "Fixture",
        "filename": "note.txt",
        "declared_mime": "text/plain",
        "size_bytes": 9,
        "checksum_sha256": original_hash,
    }
    plan = metadata_plan(metadata)
    profile_hash = hashlib.sha256(canonical_intake(plan)).hexdigest()
    identity = {name: str(value) for name, value in ids.items()}
    binding = IntakeBinding(
        **ids,
        original_sha256=original_hash,
        profile_sha256=profile_hash,
        intake_sha256="0" * 64,
        intake_size_bytes=1,
    )
    intake = {
        "schema_version": "1.0",
        **identity,
        "metadata": metadata,
        "admission_plan": plan,
        "profile_sha256": profile_hash,
        "original": {
            "key": f"{binding.version_prefix}/original/{original_hash}",
            "sha256": original_hash,
            "size_bytes": 9,
        },
        "authority_ref": None,
    }
    encoded = canonical_intake(intake)
    digest = hashlib.sha256(encoded).hexdigest()
    binding = replace(binding, intake_sha256=digest, intake_size_bytes=len(encoded))
    payload = {
        "schema_version": "1.0",
        **identity,
        "intake": {
            "key": f"{binding.version_prefix}/intake/{digest}.json",
            "sha256": digest,
            "size_bytes": len(encoded),
        },
        "original_sha256": original_hash,
        "profile_sha256": profile_hash,
        "authority_ref": None,
    }
    return payload, intake, binding


def test_current_producer_layout_and_null_authority_are_integrity_only(packet):
    payload, intake, binding = packet
    assert payload["authority_ref"] is None
    validate_intake_binding(payload, intake, binding)


@pytest.mark.parametrize(
    "field",
    [
        "tenant_id",
        "workspace_id",
        "base_id",
        "document_id",
        "document_version_id",
        "runtime_job_id",
        "ingestion_job_id",
        "uploader_id",
        "original_sha256",
        "profile_sha256",
    ],
)
def test_payload_cannot_replace_sql_identity_or_pins(packet, field):
    payload, intake, binding = packet
    payload[field] = "a" * 64 if field.endswith("sha256") else str(uuid4())
    with pytest.raises(IntakeBindingError):
        validate_intake_binding(payload, intake, binding)


@pytest.mark.parametrize(
    "key",
    [
        "../intake.json",
        "s3://other/key",
        "https://evil.example/a",
        "tenants/%2f/../a",
        "C:\\a",
        "",
        "a?secret=1",
    ],
)
def test_noncanonical_artifact_references_fail(packet, key):
    payload, intake, binding = packet
    payload["intake"]["key"] = key
    with pytest.raises((IntakeBindingError, ValidationError)):
        validate_intake_binding(payload, intake, binding)


@pytest.mark.parametrize(
    "mutation",
    [
        "unknown",
        "null_scope",
        "bad_hash",
        "bad_size",
        "wrong_ref_hash",
        "plan_change",
        "unknown_intake",
        "authority_uuid",
    ],
)
def test_schema_and_semantic_negatives(packet, mutation):
    payload, intake, binding = packet
    if mutation == "unknown":
        payload["is_approved"] = True
    elif mutation == "null_scope":
        payload["workspace_id"] = None
    elif mutation == "bad_hash":
        payload["profile_sha256"] = "bad"
    elif mutation == "bad_size":
        payload["intake"]["size_bytes"] += 1
    elif mutation == "wrong_ref_hash":
        payload["intake"]["sha256"] = "a" * 64
    elif mutation == "plan_change":
        intake["admission_plan"]["plan_id"] = "different-profile"
    elif mutation == "unknown_intake":
        intake["permissions"] = ["write"]
    elif mutation == "authority_uuid":
        payload["authority_ref"] = str(uuid4())
    with pytest.raises((IntakeBindingError, ValidationError)):
        validate_intake_binding(payload, intake, binding)


@pytest.mark.anyio
async def test_binary_sandbox_is_disabled_without_host_execution():
    limits = ParserLimits(10, 10, 256 * 1024**2, 16 * 1024**2, 1024, 8)
    with pytest.raises(ParserSandboxUnavailable):
        await DisabledParserSandbox().extract(b"synthetic", limits)


def test_output_hard_limit_and_hash_are_independent_checks():
    output = b"synthetic"
    digest = hashlib.sha256(output).hexdigest()
    validate_parser_output(output, limit_bytes=len(output), expected_sha256=digest)
    for value, limit, sha in ((output, 8, digest), (output, 9, "a" * 64), (b"", 9, digest)):
        with pytest.raises(ValueError):
            validate_parser_output(value, limit_bytes=limit, expected_sha256=sha)
    with pytest.raises(ValueError):
        ParserLimits(0, 1, 1, 1, 1, 1)
