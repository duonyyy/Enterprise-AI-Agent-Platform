"""Internal compaction contracts and pure proofs over caller-supplied snapshots.

Validation grants no authority, measures no tokens and performs no I/O to sources.
Only trusted loaders may supply these snapshots; activation requires later gates.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import datetime
from functools import lru_cache
from typing import Annotated, ClassVar, Literal, Self

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, model_validator
from referencing import Registry, Resource

from agent_contracts._schema_resources import read_schema
from agent_contracts.context_spec import (
    ContextBuildRequest,
    ContextRef,
    ContextSegment,
    ContextUUID,
    MeasurementBasis,
    _json_integer,
    context_registry,
)

CompactionContract = Literal[
    "compaction-request",
    "compaction-candidate",
    "extractive-summary",
    "compaction-outcome",
    "context-compaction-state",
]
COMPACTION_CONTRACTS: tuple[CompactionContract, ...] = (
    "compaction-request",
    "compaction-candidate",
    "extractive-summary",
    "compaction-outcome",
    "context-compaction-state",
)
CompactionReason = Literal[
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
]
Integer = Annotated[int, BeforeValidator(_json_integer)]


@lru_cache(maxsize=1)
def compaction_registry() -> Registry:
    """Extend R1-A's offline registry, including the transitive model profile."""
    registry = context_registry()
    for name in COMPACTION_CONTRACTS:
        filename = name + ".v1.schema.json"
        schema = read_schema(filename, missing_message="Required compaction contract unavailable")
        Draft202012Validator.check_schema(schema)
        resource = Resource.from_contents(schema)
        registry = registry.with_resource(filename, resource)
        registry = registry.with_resource(str(schema["$id"]), resource)
    return registry


@lru_cache(maxsize=5)
def compaction_validator(contract: CompactionContract) -> Draft202012Validator:
    """Structural validation only; use the pure semantic functions for proofs."""
    if contract not in COMPACTION_CONTRACTS:
        raise ValueError("Unknown compaction contract")
    registry = compaction_registry()
    return Draft202012Validator(
        registry.contents(contract + ".v1.schema.json"),
        registry=registry,
        format_checker=FormatChecker(),
    )


class _DTO(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class _CanonicalDTO(_DTO):
    _contract: ClassVar[CompactionContract]

    @model_validator(mode="after")
    def canonical(self) -> Self:
        payload = self.model_dump(mode="json")
        if next(compaction_validator(self._contract).iter_errors(payload), None) is not None:
            raise ValueError("Payload violates canonical compaction contract")
        # Python ingress must reject unpaired surrogates too, without echoing text.
        try:
            self.model_dump_json().encode("utf-8")
            _check_unicode(payload)
        except (UnicodeError, ValueError) as error:
            raise ValueError("Invalid Unicode text") from error
        return self


def _check_unicode(value: object) -> None:
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, child in value.items():
            _check_unicode(key)
            _check_unicode(child)
    elif isinstance(value, list):
        for child in value:
            _check_unicode(child)


class ExpectedHead(_DTO):
    checkpoint_ref: ContextRef
    context_revision: Integer
    lease_ref: ContextRef


class CompactionPolicy(_DTO):
    revision: ContextRef
    trigger_permille: Integer
    target_permille: Integer
    min_savings_tokens: Integer
    min_savings_permille: Integer
    tail_groups: Integer
    cooldown_groups: Integer
    max_attempts_per_snapshot: Integer
    max_activations_per_run: Integer
    candidate_max_bytes: Integer
    max_attempts_per_run: Integer


class CompactionBoundary(_DTO):
    safe: bool
    blocked_reason: (
        Literal[
            "not_running",
            "waiting_approval",
            "pending_effect",
            "pending_checkpoint_writes",
            "cancel_requested",
            "lease_invalid",
            "terminal",
        ]
        | None
    )
    has_prior_compaction: bool
    new_complete_groups_since_last: Integer
    attempts_for_snapshot: Integer
    activations_for_run: Integer
    attempts_for_run: Integer


class SourceRange(_DTO):
    segment_id: ContextRef
    start: Integer
    end: Integer


class SourceSpan(SourceRange):
    quote: str = Field(repr=False)


class ContinuityItem(_DTO):
    item_id: ContextRef
    category: Literal[
        "goal",
        "constraint",
        "decision",
        "failed_test",
        "failed_attempt",
        "open_issue",
        "next_action",
        "evidence",
    ]
    span: SourceSpan = Field(repr=False)


class GroupAnnotation(_DTO):
    group_id: ContextRef
    extraction_allowed: bool
    archive_ref: ContextRef | None
    highlights: list[SourceSpan] = Field(repr=False)


class SourceDigest(_DTO):
    segment_id: ContextRef
    content_hash: str = Field(repr=False)


class ParentRef(SourceDigest):
    source_ref: ContextRef
    source_revision: ContextRef


class ExecutionRef(_DTO):
    kind: Literal["checkpoint", "tool_operation", "approval", "artifact"]
    ref: ContextRef
    revision: ContextRef


class CompactionRequest(_CanonicalDTO):
    _contract = "compaction-request"
    schema_version: Literal["1.0"]
    request_id: ContextUUID
    context: ContextBuildRequest = Field(repr=False)
    expected_head: ExpectedHead
    authority_revision: ContextRef
    evaluated_at: str
    source_valid_until: str
    policy: CompactionPolicy
    boundary: CompactionBoundary
    continuity: list[ContinuityItem] = Field(repr=False)
    annotations: list[GroupAnnotation] = Field(repr=False)
    source_digests: list[SourceDigest] = Field(repr=False)
    execution_refs: list[ExecutionRef]


class ExtractiveSummary(_CanonicalDTO):
    _contract = "extractive-summary"
    schema_version: Literal["1.0"]
    kind: Literal["extractive"]
    parent_refs: list[ParentRef] = Field(repr=False)
    excerpts: list[SourceSpan] = Field(repr=False)
    archive_ref: ContextRef
    omitted_ranges: list[SourceRange]
    omission_notice: Literal["Partial excerpts; original source remains at archive_ref."]


class GroupTransform(_DTO):
    source_group_id: ContextRef
    action: Literal["KEEP", "EXTRACT", "DROP_DUPLICATE"]
    target_group_id: ContextRef | None
    source_segment_ids: list[ContextRef]
    output_segment_ids: list[ContextRef]
    spans: list[SourceSpan] = Field(repr=False)
    archive_ref: ContextRef | None


class CoverageEntry(_DTO):
    item_id: ContextRef
    location: Literal["kept", "excerpt"]
    target_segment_id: ContextRef
    excerpt_index: Integer | None


class CompactionMeasurement(_DTO):
    before_tokens: Integer
    after_tokens: Integer
    input_allowance_tokens: Integer
    target_tokens: Integer
    basis: MeasurementBasis
    profile_revision: ContextRef
    renderer_revision: ContextRef


class CompactionCandidate(_CanonicalDTO):
    _contract = "compaction-candidate"
    schema_version: Literal["1.0"]
    request_id: ContextUUID
    transform_revision: Literal["extractive-v1"]
    parent_context_ref: ContextRef
    expected_head: ExpectedHead
    authority_revision: ContextRef
    projected_context: ContextBuildRequest = Field(repr=False)
    source_digests: list[SourceDigest] = Field(repr=False)
    continuity: list[ContinuityItem] = Field(repr=False)
    execution_refs: list[ExecutionRef]
    transforms: list[GroupTransform] = Field(repr=False)
    coverage: list[CoverageEntry]
    measurement: CompactionMeasurement


class CompactionOutcome(_CanonicalDTO):
    _contract = "compaction-outcome"
    schema_version: Literal["1.0"]
    request_id: ContextUUID
    kind: Literal["skipped", "rejected", "candidate_ready"]
    reason: CompactionReason | None
    candidate: CompactionCandidate | None = Field(repr=False)


class CompactionArtifactRef(_DTO):
    object_ref: ContextRef
    object_version: ContextRef
    candidate_digest: str = Field(repr=False)
    expires_at: str


class ActivationReceipt(_DTO):
    request_id: ContextUUID
    candidate_digest: str = Field(repr=False)
    context_revision: Integer
    artifact: CompactionArtifactRef


class AttemptReceipt(_DTO):
    request_id: ContextUUID
    snapshot_ref: ContextRef
    input_digest: str = Field(repr=False)


class ContextCompactionState(_CanonicalDTO):
    _contract = "context-compaction-state"
    schema_version: Literal["1.0"]
    context_revision: Integer
    active_artifact: CompactionArtifactRef | None
    activation_count: Integer
    activation_receipts: list[ActivationReceipt]
    attempt_receipts: list[AttemptReceipt]


class CompactionValidationError(ValueError):
    """Safe specified reason only; never attach source text or a payload."""

    def __init__(self, reason: CompactionReason) -> None:
        self.reason = reason
        super().__init__(reason)


def _require(condition: bool, reason: CompactionReason = "candidate_invalid") -> None:
    if not condition:
        raise CompactionValidationError(reason)


def _groups(segments: list[ContextSegment]) -> dict[str, list[ContextSegment]]:
    groups: dict[str, list[ContextSegment]] = defaultdict(list)
    for segment in segments:
        groups[segment.group_id].append(segment)
    return dict(groups)


def _segments(context: ContextBuildRequest, reason: CompactionReason) -> dict[str, ContextSegment]:
    segments = context.segments
    result = {s.segment_id: s for s in segments}
    _require(len(result) == len(segments), reason)
    _require([s.order for s in segments] == sorted({s.order for s in segments}), reason)
    return result


def _protocol_closed(segments: list[ContextSegment]) -> bool:
    # Contracts cannot depend on the Runtime app's planner helper. Validate the
    # same R1-A text_tools closure here; never repair or execute a Tool call.
    seen: set[str] = set()
    pending: ContextSegment | None = None
    for segment in segments:
        ref = segment.tool_call_ref
        if segment.kind == "tool_result" and ref is None:
            return False
        if ref is None:
            continue
        if segment.kind == "assistant_message":
            if pending is not None or ref in seen:
                return False
            seen.add(ref)
            pending = segment
        elif segment.kind == "tool_result":
            if (
                pending is None
                or pending.tool_call_ref != ref
                or pending.group_id != segment.group_id
            ):
                return False
            pending = None
        else:
            return False
    return pending is None


def _span(span: SourceSpan, sources: dict[str, ContextSegment], reason: CompactionReason) -> None:
    source = sources.get(span.segment_id)
    _require(source is not None, reason)
    assert source is not None
    _require(0 <= span.start < span.end <= len(source.content), reason)
    _require(source.content[span.start : span.end] == span.quote, reason)


def validate_compaction_request(request: CompactionRequest) -> None:
    """Prove supplied source hashes/spans and policy consistency, without planning."""
    reason: CompactionReason = "source_invalid"
    # frozen=True does not freeze nested lists; validate a detached boundary copy.
    try:
        request = CompactionRequest.model_validate_json(request.model_dump_json())
    except ValueError:
        raise CompactionValidationError(reason) from None
    sources = _segments(request.context, reason)
    digests = {s.segment_id: s.content_hash for s in request.source_digests}
    _require(
        len(digests) == len(request.source_digests) and digests.keys() == sources.keys(), reason
    )
    total = 0
    declarations = 0
    for sid, source in sources.items():
        try:
            encoded = source.content.encode("utf-8")
        except UnicodeError:
            raise CompactionValidationError(reason) from None
        _require(hashlib.sha256(encoded).hexdigest() == digests[sid], reason)
        _require(len(encoded) <= 262144, reason)
        total += len(encoded)
        if source.kind == "tool_declaration":
            declarations += len(encoded)
    _require(total <= 1048576 and declarations <= 131072, reason)
    ids = [item.item_id for item in request.continuity]
    _require(len(ids) == len(set(ids)), reason)
    _require(any(item.category == "goal" for item in request.continuity), reason)
    for item in request.continuity:
        _span(item.span, sources, reason)
    groups = _groups(request.context.segments)
    _require(_protocol_closed(request.context.segments), reason)
    for group in groups.values():
        _require(len({(s.retention, s.priority) for s in group}) == 1, reason)
    annotations = request.annotations
    _require(len({a.group_id for a in annotations}) == len(annotations), reason)
    _require(sum(len(a.highlights) for a in annotations) <= 512, reason)
    for annotation in annotations:
        _require(annotation.group_id in groups, reason)
        for span in annotation.highlights:
            _span(span, sources, reason)
            _require(sources[span.segment_id].group_id == annotation.group_id, reason)
    _require(
        datetime.fromisoformat(request.source_valid_until.upper())
        > datetime.fromisoformat(request.evaluated_at.upper()),
        reason,
    )
    _require(request.policy.target_permille < request.policy.trigger_permille)
    _require(request.boundary.safe == (request.boundary.blocked_reason is None))


def _protected(group: list[ContextSegment]) -> bool:
    return any(
        s.retention == "mandatory"
        or s.tool_call_ref is not None
        or s.kind
        in {
            "system_policy",
            "agent_instruction",
            "tool_declaration",
            "user_message",
            "tool_result",
            "summary_data",
        }
        for s in group
    )


def _summary(
    transform: GroupTransform,
    output: ContextSegment,
    sources: dict[str, ContextSegment],
) -> ExtractiveSummary:
    try:
        summary = ExtractiveSummary.model_validate_json(output.content)
    except ValidationError:
        raise CompactionValidationError("candidate_invalid") from None
    _require(summary.archive_ref == transform.archive_ref and summary.excerpts == transform.spans)
    parents = summary.parent_refs
    _require([p.segment_id for p in parents] == transform.source_segment_ids)
    for parent in parents:
        source = sources[parent.segment_id]
        _require(
            (parent.source_ref, parent.source_revision, parent.content_hash)
            == (
                source.source_ref,
                source.source_revision,
                hashlib.sha256(source.content.encode("utf-8")).hexdigest(),
            )
        )
    ranges: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for span in summary.excerpts:
        _require(span.segment_id in transform.source_segment_ids)
        _span(span, sources, "candidate_invalid")
        ranges[span.segment_id].append((span.start, span.end))
    # Excerpts plus omitted ranges must partition every parent byte-for-byte in code points.
    for omitted in summary.omitted_ranges:
        _require(omitted.segment_id in transform.source_segment_ids)
        ranges[omitted.segment_id].append((omitted.start, omitted.end))
    for sid in transform.source_segment_ids:
        cursor = 0
        for start, end in sorted(ranges[sid]):
            _require(start == cursor and start < end <= len(sources[sid].content))
            cursor = end
        _require(cursor == len(sources[sid].content))
    return summary


def validate_compaction_candidate(
    request: CompactionRequest,
    candidate: CompactionCandidate,
) -> None:
    """Prove partition, exact provenance/coverage and supplied measurement arithmetic.

    Measurements remain caller evidence, not independently verified token counts.
    This function neither triggers compaction nor selects or merges source spans.
    """
    validate_compaction_request(request)
    try:
        candidate = CompactionCandidate.model_validate_json(candidate.model_dump_json())
    except ValueError:
        raise CompactionValidationError("candidate_invalid") from None
    original, projected = request.context, candidate.projected_context
    for field in (
        "request_id",
        "expected_head",
        "authority_revision",
        "source_digests",
        "continuity",
        "execution_refs",
    ):
        _require(getattr(request, field) == getattr(candidate, field))
    _require(candidate.parent_context_ref == original.snapshot_ref)
    _require(
        original.model_dump(exclude={"segments"}) == projected.model_dump(exclude={"segments"})
    )
    sources = _segments(original, "source_invalid")
    outputs = _segments(projected, "candidate_invalid")
    groups = _groups(original.segments)
    transforms = candidate.transforms
    _require([t.source_group_id for t in transforms] == list(groups))
    _require(any(t.action != "KEEP" for t in transforms), "no_safe_change")
    tail = set(list(groups)[-request.policy.tail_groups :])
    annotations = {a.group_id: a for a in request.annotations}
    transformed: dict[str, GroupTransform] = {}
    summaries: dict[str, ExtractiveSummary] = {}
    expected_outputs: list[str] = []
    for transform in transforms:
        gid = transform.source_group_id
        group = groups[gid]
        _require(transform.source_segment_ids == [s.segment_id for s in group])
        if _protected(group) or gid in tail:
            _require(transform.action == "KEEP")
        if transform.action == "KEEP":
            _require(transform.target_group_id == gid)
            _require(transform.output_segment_ids == transform.source_segment_ids)
            _require(not transform.spans and transform.archive_ref is None)
            _require(all(outputs.get(s.segment_id) == s for s in group))
        elif transform.action == "EXTRACT":
            annotation = annotations.get(gid)
            _require(annotation is not None)
            assert annotation is not None
            _require(annotation.extraction_allowed and annotation.archive_ref is not None)
            _require(transform.archive_ref == annotation.archive_ref and bool(transform.spans))
            _require(len(transform.output_segment_ids) == 1)
            sid = transform.output_segment_ids[0]
            _require(sid in outputs and sid not in sources)
            output = outputs[sid]
            _require(output.kind == "summary_data" and output.retention == "optional")
            _require(output.tool_call_ref is None and output.order == group[0].order)
            _require(output.priority == group[0].priority)
            _require(output.source_ref == f"compaction:{request.request_id}:{sid}")
            _require(output.group_id == transform.target_group_id and output.group_id not in groups)
            summaries[sid] = _summary(transform, output, sources)
            for highlight in annotation.highlights:
                _require(
                    any(
                        s.segment_id == highlight.segment_id
                        and s.start <= highlight.start
                        and s.end >= highlight.end
                        for s in transform.spans
                    )
                )
        else:
            _require(all(s.kind in {"retrieved_data", "memory_data"} for s in group))
            winner = transformed.get(transform.target_group_id or "")
            _require(winner is not None and winner.action == "KEEP")
            assert winner is not None
            _require(
                not transform.output_segment_ids
                and not transform.spans
                and transform.archive_ref is None
            )
            _require(
                not any(
                    i.span.segment_id in transform.source_segment_ids for i in request.continuity
                )
            )
            # Preserve exact identity, protocol metadata and dependencies, except IDs/order.
            excluded = {"segment_id", "group_id", "order"}
            _require(
                [s.model_dump(exclude=excluded) for s in group]
                == [s.model_dump(exclude=excluded) for s in groups[winner.source_group_id]]
            )
        expected_outputs.extend(transform.output_segment_ids)
        transformed[gid] = transform
    _require(len(expected_outputs) == len(set(expected_outputs)))
    _require(set(expected_outputs) == outputs.keys())
    _require(sorted(expected_outputs, key=lambda sid: outputs[sid].order) == list(outputs))
    _require(
        len({s.group_id for s in outputs.values()})
        == sum(t.action != "DROP_DUPLICATE" for t in transforms)
    )
    coverage = candidate.coverage
    _require(len(coverage) == len(request.continuity))
    by_id = {entry.item_id: entry for entry in coverage}
    _require(
        len(by_id) == len(coverage)
        and by_id.keys() == {item.item_id for item in request.continuity}
    )
    for item in request.continuity:
        entry = by_id[item.item_id]
        span = item.span
        transform = transformed[sources[span.segment_id].group_id]
        _require(entry.target_segment_id in transform.output_segment_ids)
        if entry.location == "kept":
            _require(transform.action == "KEEP" and entry.excerpt_index is None)
            _require(entry.target_segment_id == span.segment_id)
            _span(span, outputs, "candidate_invalid")
        else:
            _require(transform.action == "EXTRACT" and entry.excerpt_index is not None)
            summary = summaries[entry.target_segment_id]
            index = entry.excerpt_index
            assert index is not None
            _require(0 <= index < len(summary.excerpts))
            excerpt = summary.excerpts[index]
            _require(
                excerpt.segment_id == span.segment_id
                and excerpt.start <= span.start
                and excerpt.end >= span.end
            )
            _require(
                excerpt.quote[span.start - excerpt.start : span.end - excerpt.start] == span.quote
            )
    _validate_measurement(request, candidate)
    _require(len(candidate.model_dump_json().encode("utf-8")) <= request.policy.candidate_max_bytes)


def _validate_measurement(request: CompactionRequest, candidate: CompactionCandidate) -> None:
    """Check declared arithmetic only; token counting belongs to CP-02."""
    context, policy, measurement = request.context, request.policy, candidate.measurement
    profile = context.profile
    allowance = (
        profile.context_window_tokens - context.output_reserve_tokens - context.safety_margin_tokens
    )
    if profile.input_token_limit is not None:
        allowance = min(allowance, profile.input_token_limit)
    _require(
        allowance > 0 and context.output_reserve_tokens <= profile.max_output_tokens,
        "budget_unknown",
    )
    _require(
        (measurement.input_allowance_tokens, measurement.target_tokens)
        == (allowance, allowance * policy.target_permille // 1000)
    )
    _require(
        (measurement.basis, measurement.profile_revision, measurement.renderer_revision)
        == (profile.measurement_basis, profile.profile_revision, profile.renderer_revision)
    )
    _require(measurement.after_tokens <= allowance, "mandatory_overflow")
    savings = max(
        policy.min_savings_tokens,
        (measurement.before_tokens * policy.min_savings_permille + 999) // 1000,
    )
    _require(
        measurement.before_tokens - measurement.after_tokens >= savings, "insufficient_savings"
    )
