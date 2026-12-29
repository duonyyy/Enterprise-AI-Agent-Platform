"""Approved canonical schema and plaintext semantics; no grant authentication fixture."""

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from agent_contracts.knowledge_processing import (
    ProcessingContractError,
    parse_processing,
    processing_schema,
    validate_grant_claims,
    validate_processing,
)
from jsonschema import Draft202012Validator

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
SCOPE = (
    "tenant_id",
    "workspace_id",
    "base_id",
    "document_id",
    "document_version_id",
    "ingestion_job_id",
    "runtime_job_id",
    "user_id",
)
DIGESTS = (
    "original_sha256",
    "intake_sha256",
    "payload_sha256",
    "admission_plan_sha256",
    "processing_profile_sha256",
)


def aad():
    return {
        **{k: f"00000000-0000-4000-8000-{n:012d}" for n, k in enumerate(SCOPE, 1)},
        **{k: str(n) * 64 for n, k in enumerate(DIGESTS, 1)},
        "purpose": "knowledge_parse_chunk",
        "revision": "1.0",
        "key_id": "test-key-ref",
        "deletion_epoch": 0,
    }


def grant():
    return {
        **aad(),
        "issuer": "test-issuer",
        "subject": "test-subject",
        "parent_session_id": "session-selector",
        "parent_rotation_version": 1,
        "allowed_actions": ["parse_chunk"],
        "granted_at": NOW.isoformat(),
        "authority_expires_at": (NOW + timedelta(seconds=900)).isoformat(),
    }


def definition_digest(definitions):
    canonical = json.dumps(definitions, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def pre_tokenizer_upgrade_definitions():
    definitions = copy.deepcopy(processing_schema()["$defs"])
    dependencies = definitions["ProfilePin"]["properties"]["dependencies"]
    legacy, _patched = dependencies.pop("oneOf")
    dependencies["properties"].update(legacy["properties"])
    return definitions


def test_promoted_schema_preserves_all_approved_definition_shapes():
    root = processing_schema()
    Draft202012Validator.check_schema(root)
    assert root["$id"] == "urn:eap:knowledge-processing:v1"
    assert len(root["$defs"]) == 31
    # Pin the approved tokenizer delta and independently verify the previous shape.
    assert definition_digest(root["$defs"]) == (
        "f711e94bb5ef2822bbf82e61e96819042430babdc04678bf4b737876a369774b"
    )
    assert definition_digest(pre_tokenizer_upgrade_definitions()) == (
        "7bc17e8e9982647e8011c5f77adc595802664e7e27dc9a2b551d4d9426ff6ca2"
    )


@pytest.mark.parametrize(
    ("transformers", "tokenizers", "valid"),
    [
        ("5.10.2", "0.22.2", True),
        ("5.25.0", "0.23.3", True),
        ("5.10.2", "0.23.3", False),
        ("5.25.0", "0.22.2", False),
    ],
)
def test_profile_pin_requires_a_matching_tokenizer_version_pair(transformers, tokenizers, valid):
    dependencies = processing_schema()["$defs"]["ProfilePin"]["properties"]["dependencies"]
    validator = Draft202012Validator(dependencies)
    versions = {
        "transformers": transformers,
        "tokenizers": tokenizers,
        "markdown-it-py": "4.2.0",
        "regex": "2026.9.29",
    }
    assert validator.is_valid(versions) is valid


def pre_ocr_definitions():
    definitions = pre_tokenizer_upgrade_definitions()
    for name in (
        "PdfOcrLocator",
        "OcrWordObservation",
        "OcrRegionObservation",
        "PdfOcrPiece",
        "PdfOcrNativeArtifact",
    ):
        definitions.pop(name)
    definitions["ProcessingError"]["properties"].pop("pdf_ocr_native")
    for name, field in (
        ("Block", "native_locators"),
        ("ChunkMember", "locators"),
        ("ChunkMetadata", "locators"),
    ):
        items = definitions[name]["properties"][field]["items"]["oneOf"]
        items.remove({"$ref": "#/$defs/PdfOcrLocator"})
    return definitions


def test_c5_additions_preserve_exact_c2_c3_c4_contracts():
    assert (
        hashlib.sha256(
            json.dumps(
                pre_ocr_definitions(), sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        ).hexdigest()
        == "bf36f1f1b4eb01aedb6c68de75c19157de7884a9a9cd9c446108ae5444eea3b9"
    )


def test_c3_additions_preserve_exact_previously_qualified_contracts():
    definitions = pre_ocr_definitions()
    for name in ("OfficeLocator", "OfficeNativeUnit", "OfficeNativeArtifact"):
        definitions.pop(name)
    for name in ("NormalizedArtifact", "ParseManifest"):
        definitions[name]["properties"]["format"]["enum"] = ["txt", "md", "pdf"]
        definitions[name]["allOf"][0]["if"]["properties"]["format"] = {"const": "pdf"}
    definitions["ProcessingError"]["properties"].pop("office_native")
    definitions["Block"]["properties"]["native_locators"]["items"] = {"$ref": "#/$defs/PdfLocator"}

    def remove_office(value):
        if isinstance(value, dict):
            if isinstance(value.get("oneOf"), list):
                value["oneOf"] = [
                    v for v in value["oneOf"] if v != {"$ref": "#/$defs/OfficeLocator"}
                ]
            for child in value.values():
                remove_office(child)
        elif isinstance(value, list):
            for child in value:
                remove_office(child)

    remove_office(definitions)
    assert (
        hashlib.sha256(
            json.dumps(
                definitions, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        ).hexdigest()
        == "9bbb30857ac88ad350c3ea0da861fd574ff42ef2924971d3b060d2c768a54b7c"
    )


def test_valid_claim_shape_binding_and_exact_900s_limit():
    validate_grant_claims(grant(), aad(), now=NOW)
    validate_grant_claims(grant(), aad(), now=NOW + timedelta(seconds=899, microseconds=999999))
    encoded = json.dumps(grant()).encode()
    assert parse_processing("IngestGrant", encoded, limit_bytes=len(encoded)) == grant()


@pytest.mark.parametrize("field", (*SCOPE, *DIGESTS, "key_id", "deletion_epoch"))
def test_every_expected_binding_mismatch_is_rejected(field):
    claims = grant()
    claims[field] = (
        1
        if field == "deletion_epoch"
        else (
            "0" * 64
            if field in DIGESTS
            else "another-key"
            if field == "key_id"
            else "10000000-0000-4000-8000-000000000000"
        )
    )
    with pytest.raises(ProcessingContractError, match="ingest_grant_binding_mismatch"):
        validate_grant_claims(claims, aad(), now=NOW)


@pytest.mark.parametrize("field", tuple(grant()))
def test_missing_required_scope_or_authority_claim_is_denied(field):
    claims = grant()
    del claims[field]
    with pytest.raises(ProcessingContractError, match="processing_schema_invalid"):
        validate_grant_claims(claims, aad(), now=NOW)


@pytest.mark.parametrize(
    "field,value",
    [
        ("purpose", "runtime_execution"),
        ("revision", "2.0"),
        ("allowed_actions", ["parse_chunk", "publish"]),
        ("parent_rotation_version", 0),
        ("deletion_epoch", True),
        ("original_sha256", "short"),
        ("authority_expires_at", "2026-02-30T12:00:00Z"),
        ("granted_at", "2026-12-15T12:00:00"),
        ("user_id", "CANARY-secret"),
        ("run_id", "00000000-0000-4000-8000-000000000001"),
    ],
)
def test_scope_purpose_actions_dates_and_extra_fields_fail_closed_without_secret(field, value):
    claims = grant()
    claims[field] = value
    with pytest.raises(ProcessingContractError) as caught:
        validate_grant_claims(claims, aad(), now=NOW)
    assert str(caught.value) == "processing_schema_invalid"
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("seconds", [-1, 900, 901])
def test_future_grant_and_expired_boundaries_denied(seconds):
    with pytest.raises(ProcessingContractError, match="ingest_grant_time_invalid"):
        validate_grant_claims(grant(), aad(), now=NOW + timedelta(seconds=seconds))


def test_expiry_above_900_or_before_granted_is_denied():
    for delta in (901, 0, -1):
        claims = grant()
        claims["authority_expires_at"] = (NOW + timedelta(seconds=delta)).isoformat()
        with pytest.raises(ProcessingContractError, match="ingest_grant_time_invalid"):
            validate_grant_claims(claims, aad(), now=NOW)
    with pytest.raises(ProcessingContractError, match="ingest_grant_clock_invalid"):
        validate_grant_claims(grant(), aad(), now=NOW.replace(tzinfo=None))


@pytest.mark.parametrize(
    "content,code",
    [
        (b'{"x":1,"x":2}', "processing_duplicate_key"),
        (b'{"x":{"y":1,"y":2}}', "processing_duplicate_key"),
        (b'{"x":NaN}', "processing_nonfinite_json"),
        (b'{"x":Infinity}', "processing_nonfinite_json"),
        (b'{"x":1e999}', "processing_nonfinite_json"),
        (b'{"x":-1e999}', "processing_nonfinite_json"),
        (b"[]", "processing_object_required"),
        (b"{CANARY}", "processing_json_invalid"),
        (b"\xff", "processing_json_invalid"),
        (b'{"x":', "processing_json_invalid"),
        (b"[null", "processing_json_invalid"),
        (b"", "processing_bytes_limit"),
    ],
)
def test_untrusted_json_never_keeps_raw_input_in_error(content, code):
    with pytest.raises(ProcessingContractError) as caught:
        parse_processing("IngestGrant", content, limit_bytes=100)
    assert str(caught.value) == code
    assert caught.value.__cause__ is None


def test_size_and_definition_lookup_do_not_bypass_validation():
    encoded = json.dumps(grant()).encode()
    for limit in (0, -1, len(encoded) - 1):
        with pytest.raises(ProcessingContractError, match="processing_bytes_limit"):
            parse_processing("IngestGrant", encoded, limit_bytes=limit)
    with pytest.raises(ProcessingContractError, match="processing_definition_unknown"):
        validate_processing("IngestGrant/CANARY", grant())
