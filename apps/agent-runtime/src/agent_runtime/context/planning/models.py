"""Immutable values for MC-CORE-001. No scope or provenance value grants authority."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol
from uuid import UUID

ContextErrorCode = Literal[
    "CONTEXT_INPUT_INVALID",
    "CONTEXT_PROFILE_UNAVAILABLE",
    "CONTEXT_INVALID_BUDGET",
    "CONTEXT_COUNTER_UNSUPPORTED",
    "CONTEXT_BUDGET_EXCEEDED",
]


@dataclass(frozen=True, slots=True)
class ModelContextProfile:
    profile_ref: str
    profile_revision: str
    profile_kind: str
    provider_ref: str
    model_ref: str
    context_window_tokens: int
    input_token_limit: int | None
    max_output_tokens: int
    renderer_revision: str
    measurement_basis: str
    evidence_ref: str


@dataclass(frozen=True, slots=True)
class ContextScope:
    tenant_id: UUID
    workspace_id: UUID
    user_id: UUID


@dataclass(frozen=True, slots=True)
class ContextSegment:
    segment_id: str
    group_id: str
    order: int
    kind: str
    source_ref: str
    source_revision: str
    retention: str
    priority: int
    content: str = field(repr=False)
    tool_call_ref: str | None


@dataclass(frozen=True, slots=True)
class ContextSnapshot:
    """Structurally validated input copied at the DTO boundary, never an ACL proof."""

    request_id: UUID
    scope: ContextScope
    snapshot_ref: str
    policy_revision: str
    agent_version_ref: str
    run_ref: str
    profile: ModelContextProfile | None
    mode: str
    output_reserve_tokens: int
    safety_margin_tokens: int
    segments: tuple[ContextSegment, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class ContextGroup:
    group_id: str
    retention: str
    priority: int
    first_order: int


@dataclass(frozen=True, slots=True)
class ContextCandidate:
    """Full ordered candidate, including declarations; count all framing/settings.

    The local port must preserve kinds/source classification and must not promote
    data to instructions. It receives no capability to execute tools or authorize.
    """

    profile: ModelContextProfile
    mode: str
    output_reserve_tokens: int
    safety_margin_tokens: int
    segments: tuple[ContextSegment, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class InputMeasurement:
    input_tokens: int
    basis: str
    profile_revision: str
    renderer_revision: str


@dataclass(frozen=True, slots=True)
class ContextFailure:
    request_id: UUID
    code: ContextErrorCode


@dataclass(frozen=True, slots=True)
class ContextPlan:
    request_id: UUID
    snapshot_ref: str
    policy_revision: str
    profile_ref: str
    profile_revision: str
    renderer_revision: str
    selected_segment_ids: tuple[str, ...]
    omitted_segment_ids: tuple[str, ...]
    selected_group_ids: tuple[str, ...]
    omitted_group_ids: tuple[str, ...]
    input_allowance_tokens: int
    output_reserve_tokens: int
    safety_margin_tokens: int
    measurement: InputMeasurement


class CounterUnsupportedError(Exception):
    """The local adapter cannot render/count this complete candidate safely."""


class LocalRendererCounter(Protocol):
    def measure(self, candidate: ContextCandidate) -> InputMeasurement | None:
        """Render/count the whole ordered candidate, declarations and settings.

        Must be deterministic, local and side-effect free. Return None or raise
        CounterUnsupportedError for unavailable/unsupported counting. Do not use
        a provider API, heuristic fallback, clock, random source or storage.
        """
        ...
