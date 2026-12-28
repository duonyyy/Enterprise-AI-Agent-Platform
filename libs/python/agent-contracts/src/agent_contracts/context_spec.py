"""Internal context snapshots, not authorization or production profile evidence.

Callers resolve scope/provenance from trusted backend state and recheck access.
Only structural validation lives here; group semantics and token planning do not.
Requests contain sensitive transient text and must not be logged or published.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, ClassVar, Literal, Self
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationInfo,
    model_validator,
)
from referencing import Registry, Resource

from agent_contracts._schema_resources import read_schema

ContextContract = Literal[
    "model-context-profile", "context-build-request", "context-build-result", "context-build-error"
]
CONTEXT_CONTRACTS: tuple[ContextContract, ...] = (
    "model-context-profile",
    "context-build-request",
    "context-build-result",
    "context-build-error",
)
_FORMATS = FormatChecker()


@lru_cache(maxsize=1)
def context_registry() -> Registry:
    """Load versioned resources through the shared loader, with no network retrieval."""
    registry = Registry()
    for name in CONTEXT_CONTRACTS:
        filename = name + ".v1.schema.json"
        schema = read_schema(filename, missing_message="Required context contract unavailable")
        Draft202012Validator.check_schema(schema)
        resource = Resource.from_contents(schema)
        registry = registry.with_resource(filename, resource)
        registry = registry.with_resource(str(schema["$id"]), resource)
    return registry


@lru_cache(maxsize=4)
def context_validator(contract: ContextContract) -> Draft202012Validator:
    """Return the format-aware validator for one internal v1 contract."""
    if contract not in CONTEXT_CONTRACTS:
        raise ValueError("Unknown context contract")
    registry = context_registry()
    return Draft202012Validator(
        registry.contents(contract + ".v1.schema.json"), registry=registry, format_checker=_FORMATS
    )


def _uuid_format(value: object) -> object:
    # UUID parsing alone also accepts undashed strings and URNs; JSON Schema does not.
    if isinstance(value, str) and not _FORMATS.conforms(value, "uuid"):
        raise ValueError("Invalid UUID format")
    return value


def _json_integer(value: object, info: ValidationInfo) -> object:
    # JSON Schema integer denotes a mathematical integer (including JSON 1.0/1e0).
    # Preserve strict Python input and reject booleans, numeric strings and fractions.
    if info.mode == "json" and isinstance(value, float) and value.is_integer():
        return int(value)
    return value


ContextUUID = Annotated[UUID, BeforeValidator(_uuid_format)]
ContextRef = Annotated[str, Field(min_length=1, max_length=160)]
PositiveTokens = Annotated[int, Field(ge=1, le=2147483647), BeforeValidator(_json_integer)]
MeasurementBasis = Literal["test_exact", "provider_exact", "validated_upper_bound"]


class _ContextDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class _CanonicalContextDTO(_ContextDTO):
    _contract: ClassVar[ContextContract]

    @model_validator(mode="after")
    def canonical(self) -> Self:
        # Canonical constraints such as uniqueItems stay owned by the JSON Schema.
        errors = context_validator(self._contract).iter_errors(self.model_dump(mode="json"))
        if next(errors, None) is not None:
            raise ValueError("Payload violates canonical context contract")
        return self


class ModelContextProfile(_CanonicalContextDTO):
    _contract = "model-context-profile"
    schema_version: Literal["1.0"]
    profile_ref: ContextRef
    profile_revision: ContextRef
    profile_kind: Literal["test", "provider"]
    provider_ref: ContextRef
    model_ref: ContextRef
    context_window_tokens: Annotated[
        int, Field(ge=3, le=2147483647), BeforeValidator(_json_integer)
    ]
    input_token_limit: PositiveTokens | None
    max_output_tokens: PositiveTokens
    renderer_revision: ContextRef
    measurement_basis: MeasurementBasis
    evidence_ref: ContextRef


class ContextScope(_ContextDTO):
    """A backend-resolved identity snapshot; validation does not grant access."""

    tenant_id: ContextUUID
    workspace_id: ContextUUID
    user_id: ContextUUID


class ContextSegment(_ContextDTO):
    segment_id: ContextRef
    group_id: ContextRef
    order: Annotated[int, Field(ge=0, le=255), BeforeValidator(_json_integer)]
    kind: Literal[
        "system_policy",
        "agent_instruction",
        "tool_declaration",
        "user_message",
        "assistant_message",
        "retrieved_data",
        "tool_result",
        "summary_data",
        "memory_data",
    ]
    source_ref: ContextRef
    source_revision: ContextRef
    retention: Literal["mandatory", "optional"]
    priority: Annotated[int, Field(ge=0, le=1000), BeforeValidator(_json_integer)]
    content: str = Field(min_length=1, max_length=262144, repr=False)
    tool_call_ref: ContextRef | None


class ContextBuildRequest(_CanonicalContextDTO):
    _contract = "context-build-request"
    schema_version: Literal["1.0"]
    request_id: ContextUUID
    scope: ContextScope
    snapshot_ref: ContextRef
    policy_revision: ContextRef
    agent_version_ref: ContextRef
    run_ref: ContextRef
    profile: ModelContextProfile
    mode: Literal["text_tools"]
    output_reserve_tokens: PositiveTokens
    safety_margin_tokens: PositiveTokens
    segments: list[ContextSegment] = Field(min_length=2, max_length=256, repr=False)


class InputMeasurement(_ContextDTO):
    input_tokens: Annotated[int, Field(ge=0, le=2147483647), BeforeValidator(_json_integer)]
    basis: MeasurementBasis
    profile_revision: ContextRef
    renderer_revision: ContextRef


class ContextBuildResult(_CanonicalContextDTO):
    """Metadata only; no rendered prompt or credential payload."""

    _contract = "context-build-result"
    schema_version: Literal["1.0"]
    request_id: ContextUUID
    snapshot_ref: ContextRef
    policy_revision: ContextRef
    profile_ref: ContextRef
    profile_revision: ContextRef
    renderer_revision: ContextRef
    selected_segment_ids: list[ContextRef] = Field(min_length=2, max_length=256)
    omitted_segment_ids: list[ContextRef] = Field(max_length=256)
    selected_group_ids: list[ContextRef] = Field(min_length=1, max_length=256)
    omitted_group_ids: list[ContextRef] = Field(max_length=256)
    input_allowance_tokens: PositiveTokens
    output_reserve_tokens: PositiveTokens
    safety_margin_tokens: PositiveTokens
    measurement: InputMeasurement


class ContextBuildError(_CanonicalContextDTO):
    """Internal code, not a public HTTP response or Runtime status."""

    _contract = "context-build-error"
    schema_version: Literal["1.0"]
    request_id: ContextUUID
    code: Literal[
        "CONTEXT_INPUT_INVALID",
        "CONTEXT_PROFILE_UNAVAILABLE",
        "CONTEXT_INVALID_BUDGET",
        "CONTEXT_COUNTER_UNSUPPORTED",
        "CONTEXT_BUDGET_EXCEEDED",
    ]
