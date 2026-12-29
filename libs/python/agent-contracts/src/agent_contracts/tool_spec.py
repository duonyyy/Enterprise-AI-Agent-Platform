"""Closed G10 profiles. Only the intent schema is a model input boundary."""

import json
from functools import lru_cache
from typing import Any, Literal

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ConfigDict, Field

from ._schema_resources import read_schema
from .manifest import canonicalize_json

type Document = dict[str, Any]
type GrantRole = Literal["owner", "admin", "developer", "operator"]


class ToolDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CreateTool(ToolDTO):
    toolKey: str = Field(pattern=r"^[a-z0-9_-]{1,64}$")
    displayName: str = Field(min_length=1, max_length=128)
    kind: Literal["builtin", "http"]


class ToolSummary(CreateTool):
    id: str


class CreateGrant(ToolDTO):
    principalKind: Literal["role"]
    principalKey: GrantRole
    allowedOperation: Literal["invoke"]


class VersionSummary(ToolDTO):
    id: str
    version: int = Field(ge=1, le=2147483647)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class VersionMetadata(VersionSummary):
    risk: Literal["read", "write", "high_impact"]


class GrantSummary(ToolDTO):
    id: str
    role: GrantRole
    operation: Literal["invoke"]


@lru_cache
def _validator(name: str) -> Draft202012Validator:
    filename = {
        "spec": "tool-spec.v2.schema.json",
        "result": "tool-result.v1.schema.json",
    }.get(name, "tool-call.v1.schema.json")
    schema = read_schema(filename, missing_message="Missing tool contract")
    if name not in ("spec", "result"):
        schema["$ref"] = "#/$defs/" + name
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _unique(pairs: list[tuple[str, Any]]) -> Document:
    result: Document = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_number(_: str) -> None:
    raise ValueError("integer required")


def parse_tool_body(raw: bytes) -> Document:
    if len(raw) > 65536:
        raise OverflowError("tool body too large")
    try:
        data = json.loads(
            raw.decode("utf8"),
            object_pairs_hook=_unique,
            parse_float=_reject_number,
            parse_constant=_reject_number,
        )
        if isinstance(data, dict):
            canonicalize_json(data)
            return data
    except (ValueError, RecursionError):
        pass
    raise ValueError("invalid tool body")


def validate_tool_spec(spec: Document) -> None:
    if len(canonicalize_json(spec)) > 65536 or not _validator("spec").is_valid(spec):
        raise ValueError("invalid tool spec")
    for profile in (spec["inputSchema"], spec["outputSchema"]):
        if len(canonicalize_json(profile)) > 16384:
            raise ValueError("schema too large")
        Draft202012Validator.check_schema(profile)
        if not set(profile["required"]).issubset(profile["properties"]):
            raise ValueError("unknown required property")
        for leaf in profile["properties"].values():
            if leaf.get("minimum", -(2**53 - 1)) > leaf.get("maximum", 2**53 - 1):
                raise ValueError("invalid range")
            if leaf.get("minLength", 0) > leaf.get("maxLength", 256):
                raise ValueError("invalid length")
            validator = Draft202012Validator(leaf)
            if any(not validator.is_valid(item) for item in leaf.get("enum", [])):
                raise ValueError("invalid enum")


def validate_intent(intent: Document, spec: Document) -> None:
    validate_tool_spec(spec)
    if not _validator("ToolIntent").is_valid(intent) or intent["toolKey"] != spec["toolKey"]:
        raise ValueError("invalid tool intent")
    if not Draft202012Validator(spec["inputSchema"]).is_valid(intent["arguments"]):
        raise ValueError("invalid arguments")


def validate_invocation(invocation: Document) -> None:
    if not _validator("TrustedInvocation").is_valid(invocation):
        raise ValueError("invalid invocation")


def validate_result(result: Document) -> None:
    if not _validator("result").is_valid(result):
        raise ValueError("invalid tool result")
