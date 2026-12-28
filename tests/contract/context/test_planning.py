"""Structural parity on actual JSON; planner/authority semantics belong to later work."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest
from agent_contracts.context_spec import (
    CONTEXT_CONTRACTS,
    ContextBuildError,
    ContextBuildRequest,
    ContextBuildResult,
    ContextContract,
    ModelContextProfile,
    context_registry,
    context_validator,
)
from jsonschema import Draft202012Validator
from pydantic import BaseModel, JsonValue, ValidationError
from pydantic_core import from_json
from referencing.exceptions import Unresolvable

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = json.loads((Path(__file__).parent / "fixtures/context_core_v1.json").read_text())
MODELS: dict[ContextContract, type[BaseModel]] = {
    "model-context-profile": ModelContextProfile,
    "context-build-request": ContextBuildRequest,
    "context-build-result": ContextBuildResult,
    "context-build-error": ContextBuildError,
}
EXAMPLES: dict[ContextContract, dict[str, JsonValue]] = {
    "model-context-profile": FIXTURES["requests"][0]["payload"]["profile"],
    "context-build-request": FIXTURES["requests"][0]["payload"],
    "context-build-result": FIXTURES["result"],
    "context-build-error": FIXTURES["error"],
}
PathParts = tuple[str | int, ...]


def _at(payload: JsonValue, path: PathParts) -> JsonValue:
    for part in path:
        payload = (
            cast(list[JsonValue], payload)[part]
            if isinstance(part, int)
            else cast(dict[str, JsonValue], payload)[part]
        )
    return payload


def _replace(payload: JsonValue, path: PathParts, value: JsonValue) -> JsonValue:
    if not path:
        return value
    parent = _at(payload, path[:-1])
    key = path[-1]
    if isinstance(key, int):
        cast(list[JsonValue], parent)[key] = value
    else:
        cast(dict[str, JsonValue], parent)[key] = value
    return payload


def _nodes(
    schema: dict[str, JsonValue], path: PathParts = ()
) -> Iterator[tuple[PathParts, dict[str, JsonValue]]]:
    if "$ref" in schema:
        # The referenced owner has its own complete field matrix. Exercise the
        # reference edge here rather than repeating every nested owner field.
        yield path, schema
        return
    yield path, schema
    if schema.get("type") == "object":
        for key, child in cast(dict[str, dict[str, JsonValue]], schema["properties"]).items():
            yield from _nodes(child, (*path, key))
    elif schema.get("type") == "array" and schema.get("minItems", 0):
        yield from _nodes(cast(dict[str, JsonValue], schema["items"]), (*path, 0))


def _invalid_values(schema: dict[str, JsonValue], original: JsonValue) -> list[JsonValue]:
    invalid: list[JsonValue] = []
    if "$ref" in schema:
        return [None, [], "object", {"authorized": True}]
    if "const" in schema or "enum" in schema:
        return [None, True, 1, "unknown", "0.1-draft"]
    if "anyOf" in schema:
        branch = cast(list[dict[str, JsonValue]], schema["anyOf"])[0]
        invalid = [value for value in _invalid_values(branch, original) if value is not None]
        return invalid + [[], {}]
    kind = schema.get("type")
    if kind == "object":
        invalid.extend([None, [], "object"])
        invalid.append({**cast(dict[str, JsonValue], original), "authorized": True})
        for key in cast(list[str], schema["required"]):
            missing = copy.deepcopy(cast(dict[str, JsonValue], original))
            del missing[key]
            invalid.append(missing)
    elif kind == "array":
        invalid.extend([None, {}, "array"])
        minimum = cast(int, schema.get("minItems", 0))
        if minimum:
            invalid.append(cast(list[JsonValue], original)[: minimum - 1])
        maximum = cast(int, schema["maxItems"])
        sample = cast(list[JsonValue], original)
        element = sample[0] if sample else "fixture:omitted"
        # Isolate maxItems from uniqueItems: every excess element is distinct.
        invalid.append(
            [
                {**element, "segment_id": f"fixture:{index}"}
                if isinstance(element, dict)
                else f"fixture:{index}"
                for index in range(maximum + 1)
            ]
        )
        if schema.get("uniqueItems"):
            invalid.append([element, element])
    elif kind == "integer":
        invalid.extend([None, True, False, "1", 1.5, -1])
        invalid.extend([cast(int, schema["minimum"]) - 1, cast(int, schema["maximum"]) + 1])
    elif kind == "string":
        invalid.extend([True, 1, [], {}])
        if schema.get("format") == "uuid":
            invalid.extend(
                [
                    None,
                    "invalid",
                    "11111111111141118111111111111111",
                    "urn:uuid:11111111-1111-4111-8111-111111111111",
                    "{11111111-1111-4111-8111-111111111111}",
                ]
            )
        else:
            invalid.extend(["", "x" * (cast(int, schema["maxLength"]) + 1)])
    # Preserve distinct JSON types (true versus 1), but run identical wire values
    # only once when an explicit probe also equals a derived boundary value.
    return list({json.dumps(value, sort_keys=True): value for value in invalid}.values())


def _rejection_cases() -> Iterator[object]:
    for name, example in EXAMPLES.items():
        for path, schema in _nodes(cast(dict[str, JsonValue], context_validator(name).schema)):
            for index, invalid in enumerate(_invalid_values(schema, _at(example, path))):
                label = ".".join(map(str, path)) or "root"
                yield pytest.param(name, path, invalid, id=f"{name}:{label}:{index}")


@pytest.mark.parametrize("name", CONTEXT_CONTRACTS)
def test_schema_is_versioned_valid_and_resolves_offline(name: ContextContract) -> None:
    validator = context_validator(name)
    schema = cast(dict[str, JsonValue], validator.schema)
    Draft202012Validator.check_schema(validator.schema)
    filename = name + ".v1.schema.json"
    assert schema["$id"] == "https://enterprise.vinai.vn/contracts/" + filename
    assert _at(schema, ("properties", "schema_version", "const")) == "1.0"
    assert validator.schema == json.loads((ROOT / "contracts/jsonschema" / filename).read_text())
    for alias in (filename, schema["$id"]):
        Draft202012Validator(
            {"$ref": alias}, registry=context_registry(), format_checker=validator.format_checker
        ).validate(EXAMPLES[name])
    with pytest.raises(Unresolvable):
        context_registry().resolver().lookup("https://unprovided.invalid/schema.json")


@pytest.mark.parametrize("name", CONTEXT_CONTRACTS)
def test_valid_examples_round_trip_through_json(name: ContextContract) -> None:
    encoded = json.dumps(EXAMPLES[name])
    context_validator(name).validate(json.loads(encoded))
    dto = MODELS[name].model_validate_json(encoded)
    assert dto.model_dump(mode="json") == EXAMPLES[name]
    context_validator(name).validate(json.loads(dto.model_dump_json()))
    assert MODELS[name].model_validate(dto.model_dump()).model_dump() == dto.model_dump()


def test_request_profile_uses_the_canonical_owner_model() -> None:
    schema = context_validator("context-build-request").schema
    assert schema["properties"]["profile"] == {
        "$ref": context_validator("model-context-profile").schema["$id"]
    }
    assert ContextBuildRequest.model_fields["profile"].annotation is ModelContextProfile


@pytest.mark.parametrize("case", FIXTURES["requests"], ids=lambda case: case["id"])
def test_packet_requests_are_structurally_valid(case: dict[str, JsonValue]) -> None:
    # Even vectors expecting semantic errors remain structurally valid in R1-A.
    context_validator("context-build-request").validate(case["payload"])
    ContextBuildRequest.model_validate_json(json.dumps(case["payload"]))


@pytest.mark.parametrize("case", FIXTURES["rejected_requests"], ids=lambda case: case["id"])
def test_packet_negative_examples_are_rejected(case: dict[str, JsonValue]) -> None:
    assert not context_validator("context-build-request").is_valid(case["payload"])
    with pytest.raises(ValidationError):
        ContextBuildRequest.model_validate_json(json.dumps(case["payload"]))


@pytest.mark.parametrize("name,path,invalid", list(_rejection_cases()))
def test_schema_and_dto_reject_invalid_json(
    name: ContextContract, path: PathParts, invalid: JsonValue
) -> None:
    payload = _replace(copy.deepcopy(EXAMPLES[name]), path, invalid)
    encoded = json.dumps(payload)
    assert not context_validator(name).is_valid(json.loads(encoded))
    with pytest.raises(ValidationError):
        MODELS[name].model_validate_json(encoded)


def _integer_boundaries() -> Iterator[tuple[ContextContract, PathParts, float]]:
    for name in EXAMPLES:
        for path, schema in _nodes(cast(dict[str, JsonValue], context_validator(name).schema)):
            if "anyOf" in schema:
                schema = cast(list[dict[str, JsonValue]], schema["anyOf"])[0]
            if schema.get("type") == "integer":
                for value in (schema["minimum"], schema["maximum"]):
                    for number in (cast(int, value), float(cast(int, value))):
                        yield name, path, number


@pytest.mark.parametrize("name,path,number", list(_integer_boundaries()))
def test_json_integer_boundaries_match_schema(
    name: ContextContract, path: PathParts, number: float
) -> None:
    payload = _replace(copy.deepcopy(EXAMPLES[name]), path, number)
    encoded = json.dumps(payload)
    context_validator(name).validate(json.loads(encoded))
    dto = MODELS[name].model_validate_json(encoded)
    assert _at(dto.model_dump(mode="json"), path) == number


def _accepted_values() -> Iterator[tuple[ContextContract, PathParts, JsonValue]]:
    for name, example in EXAMPLES.items():
        for path, schema in _nodes(cast(dict[str, JsonValue], context_validator(name).schema)):
            if "enum" in schema:
                for value in cast(list[JsonValue], schema["enum"]):
                    yield name, path, value
            if "anyOf" in schema:
                branch = cast(list[dict[str, JsonValue]], schema["anyOf"])[0]
                yield name, path, None
                if branch.get("type") == "string":
                    yield name, path, "fixture:tool-call"
            if schema.get("format") == "uuid":
                yield name, path, "ABCDEFAB-CDEF-ABCD-EFAB-CDEFABCDEFAB"
                yield name, path, "00000000-0000-0000-0000-000000000000"
            if schema.get("type") == "string" and "maxLength" in schema:
                yield name, path, "x" * cast(int, schema["maxLength"])
            if schema.get("type") == "array":
                sample = cast(list[JsonValue], _at(example, path))
                element = sample[0] if sample else "fixture:omitted"
                yield (
                    name,
                    path,
                    [
                        {**element, "segment_id": f"fixture:{index}"}
                        if isinstance(element, dict)
                        else f"fixture:{index}"
                        for index in range(cast(int, schema["maxItems"]))
                    ],
                )


@pytest.mark.parametrize("name,path,value", list(_accepted_values()))
def test_declared_values_and_size_boundaries_are_accepted(
    name: ContextContract, path: PathParts, value: JsonValue
) -> None:
    payload = _replace(copy.deepcopy(EXAMPLES[name]), path, value)
    encoded = json.dumps(payload)
    context_validator(name).validate(json.loads(encoded))
    dto = MODELS[name].model_validate_json(encoded)
    context_validator(name).validate(json.loads(dto.model_dump_json()))


def test_json_exponent_integer_is_accepted_without_accepting_python_float() -> None:
    payload = copy.deepcopy(EXAMPLES["context-build-request"])
    encoded = json.dumps(payload).replace(
        '"output_reserve_tokens": 1024', '"output_reserve_tokens": 1.024e3'
    )
    context_validator("context-build-request").validate(json.loads(encoded))
    dto = ContextBuildRequest.model_validate_json(encoded)
    assert dto.output_reserve_tokens == 1024
    python_payload = dto.model_dump()
    python_payload["output_reserve_tokens"] = 1024.0
    with pytest.raises(ValidationError):
        ContextBuildRequest.model_validate(python_payload)


@pytest.mark.parametrize("name", ["context-build-result", "context-build-error"])
@pytest.mark.parametrize("key", ["prompt", "content", "secret_ref", "access_token", "authorized"])
def test_outputs_forbid_content_and_authority_fields(name: ContextContract, key: str) -> None:
    payload = {**EXAMPLES[name], key: "synthetic-forbidden"}
    assert not context_validator(name).is_valid(payload)
    with pytest.raises(ValidationError):
        MODELS[name].model_validate_json(json.dumps(payload))


def test_request_repr_and_error_text_do_not_echo_content() -> None:
    payload = copy.deepcopy(EXAMPLES["context-build-request"])
    _replace(payload, ("segments", 0, "content"), "sensitive-synthetic-marker")
    dto = ContextBuildRequest.model_validate_json(json.dumps(payload))
    assert "sensitive-synthetic-marker" not in repr(dto)
    _replace(payload, ("segments", 0, "content"), {"sensitive-synthetic-marker": True})
    with pytest.raises(ValidationError) as caught:
        ContextBuildRequest.model_validate_json(json.dumps(payload))
    assert "sensitive-synthetic-marker" not in str(caught.value)


UUID_PATHS: tuple[tuple[ContextContract, PathParts], ...] = (
    ("context-build-request", ("request_id",)),
    ("context-build-request", ("scope", "tenant_id")),
    ("context-build-request", ("scope", "workspace_id")),
    ("context-build-request", ("scope", "user_id")),
    ("context-build-result", ("request_id",)),
    ("context-build-error", ("request_id",)),
)


@pytest.mark.parametrize("name,path", UUID_PATHS)
@pytest.mark.parametrize("digit", ["１", "١", "𝟙"])
def test_uuid_rejects_unicode_decimal_digits(
    name: ContextContract, path: PathParts, digit: str
) -> None:
    # Python UUID/FormatChecker accept Unicode decimal digits; the JSON UUID
    # wire format is ASCII hexadecimal, matching Pydantic's UUID parser.
    invalid = "11111111-1111-4111-8111-111111111111".replace("1", digit)
    payload = _replace(copy.deepcopy(EXAMPLES[name]), path, invalid)
    encoded = json.dumps(payload)
    assert not context_validator(name).is_valid(json.loads(encoded))
    with pytest.raises(ValidationError):
        MODELS[name].model_validate_json(encoded)


@pytest.mark.parametrize("field", ["omitted_segment_ids", "omitted_group_ids"])
@pytest.mark.parametrize("invalid", [True, 1, None, "", "x" * 161, {}, []])
def test_omitted_id_array_items_follow_the_contract(field: str, invalid: JsonValue) -> None:
    # The examples have empty omitted arrays; exercising only populated arrays
    # would leave these item constraints untested.
    payload = {**EXAMPLES["context-build-result"], field: [invalid]}
    encoded = json.dumps(payload)
    assert not context_validator("context-build-result").is_valid(json.loads(encoded))
    with pytest.raises(ValidationError):
        ContextBuildResult.model_validate_json(encoded)


@pytest.mark.parametrize("content", ["Tiếng Việt 👩🏽‍💻", "😀" * 262144])
def test_unicode_text_is_preserved_with_character_limits(content: str) -> None:
    # maxLength is in characters; UTF-8 byte caps are intentionally R1-B work.
    payload = _replace(
        copy.deepcopy(EXAMPLES["context-build-request"]), ("segments", 0, "content"), content
    )
    encoded = json.dumps(payload)
    context_validator("context-build-request").validate(json.loads(encoded))
    dto = ContextBuildRequest.model_validate_json(encoded)
    assert dto.segments[0].content == content


@pytest.mark.parametrize("surrogate", ["\\ud800", "\\udc00"])
def test_unpaired_surrogates_are_rejected_before_contract_validation(surrogate: str) -> None:
    # json.loads is permissive about lone surrogate escapes. The actual DTO
    # boundary uses Pydantic's Unicode JSON parser, not json.loads as ingress.
    encoded = json.dumps(EXAMPLES["context-build-request"]).replace(
        '"Synthetic test content for policy"', '"' + surrogate + '"'
    )
    with pytest.raises(ValueError):
        from_json(encoded)
    with pytest.raises(ValidationError):
        ContextBuildRequest.model_validate_json(encoded)
