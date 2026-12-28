"""MC-COMPACT-001 CP-01: structural parity and pure supplied-snapshot proofs.

The packet's token numbers are synthetic evidence, never production counts.
Trigger decisions, span selection, persistence and activation are CP-02+ work.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from agent_contracts.compaction_spec import (
    COMPACTION_CONTRACTS,
    CompactionCandidate,
    CompactionContract,
    CompactionOutcome,
    CompactionRequest,
    CompactionValidationError,
    ContextCompactionState,
    ExtractiveSummary,
    compaction_registry,
    compaction_validator,
    validate_compaction_candidate,
    validate_compaction_request,
)
from agent_contracts.context_spec import ContextBuildRequest, context_validator
from jsonschema import Draft202012Validator
from pydantic import BaseModel, JsonValue, ValidationError
from pydantic_core import from_json
from referencing.exceptions import Unresolvable

FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures/compaction_v1.json").read_text(encoding="utf-8")
)
MODELS: dict[CompactionContract, type[BaseModel]] = {
    "compaction-request": CompactionRequest,
    "compaction-candidate": CompactionCandidate,
    "extractive-summary": ExtractiveSummary,
    "compaction-outcome": CompactionOutcome,
    "context-compaction-state": ContextCompactionState,
}
EXAMPLES = {
    "compaction-request": FIXTURES["algorithm_cases"][1]["request"],
    "compaction-candidate": FIXTURES["valid_examples"]["compaction-outcome"]["candidate"],
    "extractive-summary": FIXTURES["valid_examples"]["extractive-summary"],
    "compaction-outcome": FIXTURES["valid_examples"]["compaction-outcome"],
    "context-compaction-state": FIXTURES["valid_examples"]["active_state"],
}
PathParts = tuple[str | int, ...]


def _replace(payload: JsonValue, path: PathParts, value: JsonValue) -> JsonValue:
    if not path:
        return value
    parent = payload
    for key in path[:-1]:
        parent = (
            cast(list[JsonValue], parent)[key]
            if isinstance(key, int)
            else cast(dict[str, JsonValue], parent)[key]
        )
    key = path[-1]
    if isinstance(key, int):
        cast(list[JsonValue], parent)[key] = value
    else:
        cast(dict[str, JsonValue], parent)[key] = value
    return payload


def _nodes(
    schema: dict[str, JsonValue],
    example: JsonValue,
    path: PathParts = (),
) -> Iterator[tuple[PathParts, dict[str, JsonValue], JsonValue]]:
    if "$ref" in schema:
        yield path, schema, example
        return
    if "anyOf" in schema:
        branches = cast(list[dict[str, JsonValue]], schema["anyOf"])
        schema = next((s for s in branches if s.get("type") != "null"), branches[0])
        if "$ref" in schema:
            yield path, schema, example
            return
        if example is None:
            return
    yield path, schema, example
    if schema.get("type") == "object":
        for key, child in cast(dict[str, dict[str, JsonValue]], schema["properties"]).items():
            yield from _nodes(child, cast(dict[str, JsonValue], example)[key], (*path, key))
    if schema.get("type") == "array" and example:
        yield from _nodes(
            cast(dict[str, JsonValue], schema["items"]),
            cast(list[JsonValue], example)[0],
            (*path, 0),
        )


@pytest.mark.parametrize("name", COMPACTION_CONTRACTS)
def test_schemas_round_trip_offline(name: CompactionContract) -> None:
    validator = compaction_validator(name)
    Draft202012Validator.check_schema(validator.schema)
    payload = EXAMPLES[name]
    validator.validate(payload)
    dto = MODELS[name].model_validate_json(json.dumps(payload))
    assert dto.model_dump(mode="json") == payload
    validator.validate(json.loads(dto.model_dump_json()))
    assert MODELS[name].model_validate(dto.model_dump()) == dto


def test_registry_never_fetches_unregistered_references() -> None:
    with pytest.raises(Unresolvable):
        compaction_registry().resolver().lookup("https://unprovided.invalid/schema.json")
    # Outcome -> candidate -> request -> model profile must resolve transitively.
    payload = copy.deepcopy(EXAMPLES["compaction-outcome"])
    payload["candidate"]["projected_context"]["profile"]["context_window_tokens"] = True
    assert not compaction_validator("compaction-outcome").is_valid(payload)
    with pytest.raises(ValidationError):
        CompactionOutcome.model_validate_json(json.dumps(payload))


@pytest.mark.parametrize("case", FIXTURES["schema_negative_cases"], ids=lambda c: c["id"])
def test_packet_schema_negative_cases(case: dict[str, JsonValue]) -> None:
    name = cast(CompactionContract, case["schema"])
    assert not compaction_validator(name).is_valid(case["instance"])
    with pytest.raises(ValidationError):
        MODELS[name].model_validate_json(json.dumps(case["instance"]))


def _invalid_cases() -> Iterator[tuple[CompactionContract, PathParts, JsonValue]]:
    for name in COMPACTION_CONTRACTS:
        for path, schema, example in _nodes(
            cast(dict[str, JsonValue], compaction_validator(name).schema),
            EXAMPLES[name],
        ):
            kind = schema.get("type")
            invalid: list[JsonValue] = []
            if "$ref" in schema:
                # Owners retain exhaustive field/type/boundary tests. This
                # parent must reject malformed objects at each reference edge.
                invalid.extend([None, [], "object", {"authorized": True}])
            elif kind == "object":
                invalid.append({**cast(dict[str, JsonValue], example), "authorized": True})
                for key in cast(list[str], schema["required"]):
                    invalid.append(
                        {k: v for k, v in cast(dict[str, JsonValue], example).items() if k != key}
                    )
            elif kind == "integer":
                invalid.extend(
                    [
                        True,
                        False,
                        "1",
                        1.5,
                        cast(int, schema["minimum"]) - 1,
                        cast(int, schema["maximum"]) + 1,
                    ]
                )
            elif kind == "string":
                invalid.extend([True, 1, {}, []])
                if schema.get("format") == "uuid":
                    invalid.extend(
                        ["invalid", "1" * 32, "１１１１１１１１-1111-4111-8111-111111111111"]
                    )
                if schema.get("format") == "date-time":
                    invalid.extend(["2026-02-30T00:00:00Z", "2026-01-01", "2026-01-01T00:00:00"])
                if "minLength" in schema:
                    invalid.append("")
                if "maxLength" in schema:
                    invalid.append("x" * (cast(int, schema["maxLength"]) + 1))
            elif kind == "boolean":
                invalid.extend([0, 1, "true", None])
            elif kind == "array":
                invalid.extend([None, {}, "array"])
                if schema.get("minItems", 0):
                    invalid.append([])
                maximum = cast(int, schema["maxItems"])
                first = cast(list[JsonValue], example)[0] if example else "fixture:excess"
                invalid.append(
                    [
                        {**first, "segment_id": f"fixture:{index}"}
                        if isinstance(first, dict)
                        else f"fixture:{index}"
                        for index in range(maximum + 1)
                    ]
                )
                if schema.get("uniqueItems") and example:
                    first = cast(list[JsonValue], example)[0]
                    invalid.append([first, first])
            if "const" in schema or "enum" in schema:
                invalid.extend(["unknown", True, None])
            for value in invalid:
                # Nullable branches and true=1 semantics are decided by canonical JSON Schema.
                payload = _replace(copy.deepcopy(EXAMPLES[name]), path, value)
                if not compaction_validator(name).is_valid(payload):
                    yield name, path, value


@pytest.mark.parametrize("name,path,value", list(_invalid_cases()))
def test_structural_rejection_parity(
    name: CompactionContract,
    path: PathParts,
    value: JsonValue,
) -> None:
    payload = _replace(copy.deepcopy(EXAMPLES[name]), path, value)
    assert not compaction_validator(name).is_valid(payload)
    with pytest.raises(ValidationError):
        MODELS[name].model_validate_json(json.dumps(payload))


@pytest.mark.parametrize(
    "name,field,owner",
    [
        ("compaction-request", "context", ContextBuildRequest),
        ("compaction-candidate", "projected_context", ContextBuildRequest),
        ("compaction-outcome", "candidate", CompactionCandidate),
    ],
)
def test_references_bind_the_tested_canonical_owner(name, field, owner) -> None:
    schema = compaction_validator(name).schema["properties"][field]
    expected = (
        context_validator("context-build-request").schema["$id"]
        if owner is ContextBuildRequest
        else compaction_validator("compaction-candidate").schema["$id"]
    )
    if "anyOf" in schema:
        assert schema["anyOf"] == [{"$ref": expected}, {"type": "null"}]
        assert MODELS[name].model_fields[field].annotation == owner | None
    else:
        assert schema == {"$ref": expected}
        assert MODELS[name].model_fields[field].annotation is owner


def _integers() -> Iterator[tuple[CompactionContract, PathParts, int]]:
    for name in COMPACTION_CONTRACTS:
        for path, schema, _ in _nodes(
            cast(dict[str, JsonValue], compaction_validator(name).schema),
            EXAMPLES[name],
        ):
            if schema.get("type") == "integer":
                yield name, path, cast(int, schema["minimum"])
                yield name, path, cast(int, schema["maximum"])


@pytest.mark.parametrize("name,path,value", list(_integers()))
def test_json_integer_boundaries(name: CompactionContract, path: PathParts, value: int) -> None:
    for number in (value, float(value)):
        payload = _replace(copy.deepcopy(EXAMPLES[name]), path, number)
        compaction_validator(name).validate(payload)
        dto = MODELS[name].model_validate_json(json.dumps(payload))
        compaction_validator(name).validate(json.loads(dto.model_dump_json()))


SEMANTIC_CASES = [
    c
    for c in FIXTURES["algorithm_cases"]
    if c["candidate"] is not None or c["id"] in {"CMP-V12", "CMP-V15", "CMP-V22"}
]


@pytest.mark.parametrize("case", SEMANTIC_CASES, ids=lambda c: c["id"])
def test_packet_cp01_semantic_proofs(case: dict[str, JsonValue]) -> None:
    request = CompactionRequest.model_validate_json(json.dumps(case["request"]))
    expected = cast(dict[str, JsonValue], case["expected"])
    candidate = (
        CompactionCandidate.model_validate_json(json.dumps(case["candidate"]))
        if case["candidate"] is not None
        else None
    )
    if expected["kind"] == "candidate_ready":
        assert candidate is not None
        validate_compaction_candidate(request, candidate)
    else:
        with pytest.raises(CompactionValidationError) as caught:
            if candidate is None:
                validate_compaction_request(request)
            else:
                validate_compaction_candidate(request, candidate)
        assert caught.value.reason == expected["reason"]
        assert str(caught.value) == expected["reason"]


def _pair() -> tuple[dict[str, JsonValue], dict[str, JsonValue]]:
    return copy.deepcopy(EXAMPLES["compaction-request"]), copy.deepcopy(
        EXAMPLES["compaction-candidate"]
    )


@pytest.mark.parametrize(
    "mutation",
    [
        "quote",
        "offset",
        "missing_digest",
        "extra_digest",
        "duplicate_digest",
        "missing_goal",
        "unknown_source",
        "duplicate_item",
        "expired",
        "policy",
        "boundary",
        "highlight_group",
    ],
)
def test_request_semantic_rejections(mutation: str) -> None:
    request, _ = _pair()
    reason = "source_invalid"
    if mutation == "quote":
        request["continuity"][0]["span"]["quote"] = "synthetic-secret-marker"
    elif mutation == "offset":
        request["continuity"][0]["span"]["end"] = 999999
    elif mutation == "missing_digest":
        request["source_digests"].pop()
    elif mutation == "extra_digest":
        request["source_digests"].append({"segment_id": "unknown", "content_hash": "a" * 64})
    elif mutation == "duplicate_digest":
        request["source_digests"].append({**request["source_digests"][0], "content_hash": "b" * 64})
    elif mutation == "missing_goal":
        request["continuity"][0]["category"] = "decision"
    elif mutation == "unknown_source":
        request["continuity"][0]["span"]["segment_id"] = "unknown"
    elif mutation == "duplicate_item":
        request["continuity"][1]["item_id"] = request["continuity"][0]["item_id"]
    elif mutation == "expired":
        request["source_valid_until"] = request["evaluated_at"]
    elif mutation == "policy":
        request["policy"]["target_permille"] = request["policy"]["trigger_permille"]
        reason = "candidate_invalid"
    elif mutation == "boundary":
        request["boundary"]["safe"] = False
        reason = "candidate_invalid"
    else:
        request["annotations"][0]["group_id"] = "g-other"
    dto = CompactionRequest.model_validate_json(json.dumps(request))
    with pytest.raises(CompactionValidationError, match=f"^{reason}$"):
        validate_compaction_request(dto)


@pytest.mark.parametrize(
    "mutation",
    [
        "missing_transform",
        "extra_output",
        "keep_content",
        "keep_role",
        "protected",
        "tail",
        "unannotated",
        "archive",
        "parent_hash",
        "summary_quote",
        "omission",
        "coverage_id",
        "coverage_position",
        "coverage_location",
        "ledger",
        "scope",
        "execution_refs",
        "measurement_profile",
        "measurement_allowance",
        "measurement_target",
        "duplicate_output",
    ],
)
def test_candidate_proofs_reject_forgery(mutation: str) -> None:
    request, candidate = _pair()
    output = candidate["projected_context"]["segments"][2]
    summary = json.loads(output["content"])
    if mutation == "missing_transform":
        candidate["transforms"].pop()
    elif mutation == "extra_output":
        candidate["projected_context"]["segments"].append(
            {
                **candidate["projected_context"]["segments"][-1],
                "segment_id": "extra",
                "order": 6,
            }
        )
    elif mutation == "keep_content":
        candidate["projected_context"]["segments"][0]["content"] += " altered"
    elif mutation == "keep_role":
        candidate["projected_context"]["segments"][3]["kind"] = "system_policy"
    elif mutation == "protected":
        request["context"]["segments"][2]["retention"] = "mandatory"
    elif mutation == "tail":
        request["policy"]["tail_groups"] = 4
    elif mutation == "unannotated":
        request["annotations"] = []
    elif mutation == "archive":
        summary["archive_ref"] = "forged"
    elif mutation == "parent_hash":
        summary["parent_refs"][0]["content_hash"] = "a" * 64
    elif mutation == "summary_quote":
        summary["excerpts"][0]["quote"] += " altered"
    elif mutation == "omission":
        summary["omitted_ranges"][0]["end"] -= 1
    elif mutation == "coverage_id":
        candidate["coverage"][0]["item_id"] = "invented"
    elif mutation == "coverage_position":
        candidate["coverage"][2]["excerpt_index"] = 1
    elif mutation == "coverage_location":
        candidate["coverage"][2]["location"] = "kept"
    elif mutation == "ledger":
        candidate["continuity"][0]["category"] = "decision"
    elif mutation == "scope":
        candidate["projected_context"]["scope"]["tenant_id"] = (
            "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        )
    elif mutation == "execution_refs":
        candidate["execution_refs"] = []
    elif mutation == "measurement_profile":
        candidate["measurement"]["profile_revision"] = "invented"
    elif mutation == "measurement_allowance":
        candidate["measurement"]["input_allowance_tokens"] += 1
    elif mutation == "measurement_target":
        candidate["measurement"]["target_tokens"] += 1
    else:
        candidate["transforms"][3]["output_segment_ids"] = [output["segment_id"]]
    output["content"] = json.dumps(summary)
    with pytest.raises(CompactionValidationError, match="^candidate_invalid$"):
        validate_compaction_candidate(
            CompactionRequest.model_validate_json(json.dumps(request)),
            CompactionCandidate.model_validate_json(json.dumps(candidate)),
        )


def test_coverage_cannot_use_same_quote_from_wrong_source_position() -> None:
    request, candidate = _pair()
    # The goal quote really exists twice; a text-search-only proof would accept it.
    task = request["context"]["segments"][1]
    task["content"] += " " + request["continuity"][0]["span"]["quote"]
    request["source_digests"][1]["content_hash"] = hashlib.sha256(
        task["content"].encode()
    ).hexdigest()
    candidate["source_digests"] = copy.deepcopy(request["source_digests"])
    candidate["projected_context"]["segments"][1] = copy.deepcopy(task)
    candidate["coverage"][0]["target_segment_id"] = "other"
    with pytest.raises(CompactionValidationError, match="^candidate_invalid$"):
        validate_compaction_candidate(
            CompactionRequest.model_validate_json(json.dumps(request)),
            CompactionCandidate.model_validate_json(json.dumps(candidate)),
        )


@pytest.mark.parametrize("codepoint", [0xD800, 0xDC00])
def test_unicode_ingress_rejects_lone_surrogates(codepoint: int) -> None:
    surrogate = chr(codepoint)
    request, _ = _pair()
    request["continuity"][0]["span"]["quote"] = surrogate
    encoded = json.dumps(request)
    with pytest.raises(ValueError):
        from_json(encoded)
    with pytest.raises(ValidationError):
        CompactionRequest.model_validate_json(encoded)
    dto = CompactionRequest.model_validate_json(json.dumps(EXAMPLES["compaction-request"]))
    python_input = dto.model_dump()
    python_input["context"]["segments"][0]["content"] = surrogate
    with pytest.raises((ValidationError, ValueError)):
        CompactionRequest.model_validate(python_input)


@pytest.mark.parametrize("name", COMPACTION_CONTRACTS)
def test_repr_and_displayed_errors_hide_sensitive_text(name: CompactionContract) -> None:
    payload = copy.deepcopy(EXAMPLES[name])
    marker = "sensitive-synthetic-marker"
    if name == "compaction-request":
        payload["context"]["segments"][0]["content"] = marker
    elif name == "compaction-candidate":
        payload["projected_context"]["segments"][0]["content"] = marker
    elif name == "extractive-summary":
        payload["excerpts"][0]["quote"] = marker
    elif name == "compaction-outcome":
        payload["candidate"]["projected_context"]["segments"][0]["content"] = marker
    else:
        payload["active_artifact"]["candidate_digest"] = "a" * 64
    dto = MODELS[name].model_validate_json(json.dumps(payload))
    assert marker not in repr(dto)
    payload["forbidden"] = {marker: True}
    with pytest.raises(ValidationError) as caught:
        MODELS[name].model_validate_json(json.dumps(payload))
    assert marker not in str(caught.value)


@pytest.mark.parametrize("key", ["initial_state", "active_state"])
def test_both_packet_checkpoint_shapes_are_structurally_valid(key: str) -> None:
    payload = FIXTURES["valid_examples"][key]
    compaction_validator("context-compaction-state").validate(payload)
    ContextCompactionState.model_validate_json(json.dumps(payload))


@pytest.mark.parametrize("kind", ["skipped", "rejected"])
@pytest.mark.parametrize(
    "reason",
    [
        "below_trigger",
        "unsafe_boundary",
        "cooldown",
        "attempt_limit",
        "activation_limit",
        "no_safe_change",
        "insufficient_savings",
        "mandatory_overflow",
        "source_invalid",
        "candidate_invalid",
        "budget_unknown",
    ],
)
def test_non_candidate_outcomes_require_reason_and_null_candidate(kind: str, reason: str) -> None:
    payload = {**EXAMPLES["compaction-outcome"], "kind": kind, "reason": reason, "candidate": None}
    compaction_validator("compaction-outcome").validate(payload)
    assert CompactionOutcome.model_validate_json(json.dumps(payload)).reason == reason


@pytest.mark.parametrize("kind", ["skipped", "rejected"])
def test_non_candidate_outcomes_reject_missing_reason_or_a_candidate(kind: str) -> None:
    payload = {**EXAMPLES["compaction-outcome"], "kind": kind, "reason": "below_trigger", "candidate": None}
    for invalid in (
        {**payload, "reason": None},
        {**payload, "candidate": EXAMPLES["compaction-candidate"]},
    ):
        assert not compaction_validator("compaction-outcome").is_valid(invalid)
        with pytest.raises(ValidationError):
            CompactionOutcome.model_validate_json(json.dumps(invalid))


def test_strict_python_does_not_coerce_floats_or_booleans() -> None:
    dto = CompactionRequest.model_validate_json(json.dumps(EXAMPLES["compaction-request"]))
    for value in (1.0, True, "1"):
        payload = dto.model_dump()
        payload["expected_head"]["context_revision"] = value
        with pytest.raises(ValidationError):
            CompactionRequest.model_validate(payload)


def test_semantic_utf8_cap_is_distinct_from_schema_character_limit() -> None:
    request, _ = _pair()
    source = request["context"]["segments"][3]
    source["content"] = "🧪" * 65537
    request["source_digests"][3]["content_hash"] = hashlib.sha256(
        source["content"].encode()
    ).hexdigest()
    compaction_validator("compaction-request").validate(request)
    dto = CompactionRequest.model_validate_json(json.dumps(request))
    with pytest.raises(CompactionValidationError, match="^source_invalid$"):
        validate_compaction_request(dto)


def test_all_keep_projection_cannot_claim_a_compaction() -> None:
    request, candidate = _pair()
    candidate["projected_context"] = copy.deepcopy(request["context"])
    candidate["transforms"][2] = {
        "source_group_id": "g-log",
        "action": "KEEP",
        "target_group_id": "g-log",
        "source_segment_ids": ["log"],
        "output_segment_ids": ["log"],
        "spans": [],
        "archive_ref": None,
    }
    for item, entry in zip(request["continuity"], candidate["coverage"], strict=True):
        entry.update(
            location="kept", target_segment_id=item["span"]["segment_id"], excerpt_index=None
        )
    with pytest.raises(CompactionValidationError, match="^no_safe_change$"):
        validate_compaction_candidate(
            CompactionRequest.model_validate_json(json.dumps(request)),
            CompactionCandidate.model_validate_json(json.dumps(candidate)),
        )
