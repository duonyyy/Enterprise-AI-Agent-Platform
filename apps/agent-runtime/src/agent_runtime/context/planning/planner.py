"""Pure context validation, token budget and deterministic group selection."""

from agent_runtime.context.planning.models import (
    ContextCandidate,
    ContextFailure,
    ContextGroup,
    ContextPlan,
    ContextSegment,
    ContextSnapshot,
    CounterUnsupportedError,
    InputMeasurement,
    LocalRendererCounter,
    ModelContextProfile,
)

MAX_SEGMENTS = 256
MAX_GROUPS = 256
MAX_SEGMENT_BYTES = 256 * 1024
MAX_CONTENT_BYTES = 1024 * 1024
MAX_DECLARATION_BYTES = 128 * 1024


def _completed_pairs(segments: tuple[ContextSegment, ...]) -> bool:
    seen_calls: set[str] = set()
    pending: ContextSegment | None = None
    for segment in segments:
        ref = segment.tool_call_ref
        if segment.kind == "tool_result" and not ref:
            return False
        if ref is None:
            continue
        if not ref:
            return False
        if segment.kind == "assistant_message":
            # Parallel/overlapping calls need a separate provider protocol contract.
            if pending is not None or ref in seen_calls:
                return False
            seen_calls.add(ref)
            pending = segment
        elif segment.kind == "tool_result":
            if (
                pending is None
                or pending.tool_call_ref != ref
                or pending.group_id != segment.group_id
                or pending.order >= segment.order
            ):
                return False
            pending = None
        else:
            return False
    return pending is None


def validate_snapshot(snapshot: ContextSnapshot) -> tuple[ContextGroup, ...] | None:
    """Validate before any counter call; return groups in first appearance order."""
    if not 2 <= len(snapshot.segments) <= MAX_SEGMENTS:
        return None
    groups: dict[str, ContextGroup] = {}
    segment_ids: set[str] = set()
    previous_order = -1
    content_bytes = declaration_bytes = 0
    has_policy = has_task = False
    for segment in snapshot.segments:
        if segment.segment_id in segment_ids or segment.order <= previous_order:
            return None
        segment_ids.add(segment.segment_id)
        previous_order = segment.order
        group = groups.setdefault(
            segment.group_id,
            ContextGroup(segment.group_id, segment.retention, segment.priority, segment.order),
        )
        if group.retention != segment.retention or group.priority != segment.priority:
            return None
        if segment.kind == "tool_declaration" and segment.retention != "mandatory":
            return None
        has_policy |= segment.kind == "system_policy" and segment.retention == "mandatory"
        has_task |= segment.kind == "user_message" and segment.retention == "mandatory"
        try:
            size_bytes = len(segment.content.encode("utf-8"))
        except UnicodeEncodeError:
            return None
        content_bytes += size_bytes
        if segment.kind == "tool_declaration":
            declaration_bytes += size_bytes
        if (
            size_bytes > MAX_SEGMENT_BYTES
            or content_bytes > MAX_CONTENT_BYTES
            or declaration_bytes > MAX_DECLARATION_BYTES
        ):
            return None
    if len(groups) > MAX_GROUPS or not has_policy or not has_task:
        return None
    return tuple(groups.values()) if _completed_pairs(snapshot.segments) else None


MAX_TOKENS = 2147483647
MEASUREMENT_BASES = frozenset({"test_exact", "provider_exact", "validated_upper_bound"})


def _positive_tokens(value: int) -> bool:
    return type(value) is int and 1 <= value <= MAX_TOKENS


def input_allowance(
    profile: ModelContextProfile, output_reserve_tokens: int, safety_margin_tokens: int
) -> int | None:
    """Return A, or None for invalid limits/reserves. Counts are never inferred."""
    if not all(
        _positive_tokens(v)
        for v in (
            profile.context_window_tokens,
            profile.max_output_tokens,
            output_reserve_tokens,
            safety_margin_tokens,
        )
    ):
        return None
    if profile.context_window_tokens < 3 or output_reserve_tokens > profile.max_output_tokens:
        return None
    allowance = profile.context_window_tokens - output_reserve_tokens - safety_margin_tokens
    if profile.input_token_limit is not None:
        if not _positive_tokens(profile.input_token_limit):
            return None
        allowance = min(allowance, profile.input_token_limit)
    return allowance if allowance > 0 else None


def supports_profile(profile: ModelContextProfile) -> bool:
    """Structural provenance consistency only, never provider qualification."""
    return (
        profile.profile_kind in {"test", "provider"}
        and profile.measurement_basis in MEASUREMENT_BASES
        and (profile.measurement_basis != "test_exact" or profile.profile_kind == "test")
    )


def checked_measurement(
    measurement: object, profile: ModelContextProfile
) -> InputMeasurement | None:
    """Reject missing/malformed, stale or differently based port output."""
    if not isinstance(measurement, InputMeasurement):
        return None
    if type(measurement.input_tokens) is not int or not 0 <= measurement.input_tokens <= MAX_TOKENS:
        return None
    if (
        not supports_profile(profile)
        or measurement.basis != profile.measurement_basis
        or measurement.profile_revision != profile.profile_revision
        or measurement.renderer_revision != profile.renderer_revision
    ):
        return None
    return measurement


class ContextPlanner:
    def plan(
        self, snapshot: ContextSnapshot, counter: LocalRendererCounter
    ) -> ContextPlan | ContextFailure:
        """Plan a structurally validated snapshot; test profiles stay test-only.

        Neither a plan nor a provider-labelled profile grants permission to send
        text. A qualified renderer, current identity/source checks and admission
        are separate PR-C responsibilities.
        """
        groups = validate_snapshot(snapshot)
        if groups is None:
            return ContextFailure(snapshot.request_id, "CONTEXT_INPUT_INVALID")
        profile = snapshot.profile
        if profile is None:
            return ContextFailure(snapshot.request_id, "CONTEXT_PROFILE_UNAVAILABLE")
        if snapshot.mode != "text_tools" or not supports_profile(profile):
            return ContextFailure(snapshot.request_id, "CONTEXT_COUNTER_UNSUPPORTED")
        allowance = input_allowance(
            profile, snapshot.output_reserve_tokens, snapshot.safety_margin_tokens
        )
        if allowance is None:
            return ContextFailure(snapshot.request_id, "CONTEXT_INVALID_BUDGET")
        kept = {group.group_id for group in groups if group.retention == "mandatory"}
        optional = sorted(
            (group for group in groups if group.retention == "optional"),
            key=lambda group: (group.priority, group.first_order),
        )
        measurement = None
        # Mandatory is measured once; each optional group is tried at most once.
        for group in (None, *optional):
            trial = kept if group is None else kept | {group.group_id}
            candidate = ContextCandidate(
                profile=profile,
                mode=snapshot.mode,
                output_reserve_tokens=snapshot.output_reserve_tokens,
                safety_margin_tokens=snapshot.safety_margin_tokens,
                segments=tuple(s for s in snapshot.segments if s.group_id in trial),
            )
            try:
                measured = checked_measurement(counter.measure(candidate), profile)
            except CounterUnsupportedError:
                return ContextFailure(snapshot.request_id, "CONTEXT_COUNTER_UNSUPPORTED")
            if measured is None:
                return ContextFailure(snapshot.request_id, "CONTEXT_COUNTER_UNSUPPORTED")
            if measured.input_tokens <= allowance:
                kept = trial
                measurement = measured
            elif group is None:
                return ContextFailure(snapshot.request_id, "CONTEXT_BUDGET_EXCEEDED")
        # Successful mandatory measurement always sets this, including zero input.
        assert measurement is not None
        return ContextPlan(
            request_id=snapshot.request_id,
            snapshot_ref=snapshot.snapshot_ref,
            policy_revision=snapshot.policy_revision,
            profile_ref=profile.profile_ref,
            profile_revision=profile.profile_revision,
            renderer_revision=profile.renderer_revision,
            selected_segment_ids=tuple(
                s.segment_id for s in snapshot.segments if s.group_id in kept
            ),
            omitted_segment_ids=tuple(
                s.segment_id for s in snapshot.segments if s.group_id not in kept
            ),
            selected_group_ids=tuple(g.group_id for g in groups if g.group_id in kept),
            omitted_group_ids=tuple(g.group_id for g in groups if g.group_id not in kept),
            input_allowance_tokens=allowance,
            output_reserve_tokens=snapshot.output_reserve_tokens,
            safety_margin_tokens=snapshot.safety_margin_tokens,
            measurement=measurement,
        )
