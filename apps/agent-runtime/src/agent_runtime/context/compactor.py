"""Deterministic extractive compaction over a caller-supplied context snapshot."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from hashlib import sha256
from typing import Final
from uuid import uuid5

from agent_contracts.compaction_spec import (
    CompactionCandidate,
    CompactionMeasurement,
    CompactionOutcome,
    CompactionReason,
    CompactionRequest,
    CompactionValidationError,
    ContinuityItem,
    CoverageEntry,
    ExtractiveSummary,
    GroupTransform,
    ParentRef,
    SourceRange,
    SourceSpan,
    validate_compaction_request,
)
from agent_contracts.context_spec import ContextSegment
from pydantic import ValidationError

from agent_runtime.context.compaction_policy import CompactionBudget, boundary_skip
from agent_runtime.context.compaction_validation import (
    SourceGroup,
    source_groups,
    validate_candidate,
)
from agent_runtime.context.planning.boundary import snapshot_from_dto
from agent_runtime.context.planning.models import (
    ContextCandidate,
    CounterUnsupportedError,
    LocalRendererCounter,
)
from agent_runtime.context.planning.models import ContextSegment as RenderSegment
from agent_runtime.context.planning.planner import (
    MAX_CONTENT_BYTES,
    MAX_SEGMENT_BYTES,
    checked_measurement,
    input_allowance,
    supports_profile,
    validate_snapshot,
)

_TRANSFORM_REVISION: Final = "extractive-v1"


@dataclass(frozen=True, slots=True)
class _Change:
    transform: GroupTransform
    replacement: ContextSegment | None = field(repr=False)


def _merge_spans(segment: ContextSegment, spans: list[SourceSpan]) -> list[SourceSpan]:
    intervals: list[tuple[int, int]] = []
    for span in sorted(spans, key=lambda s: (s.start, s.end)):
        if intervals and span.start <= intervals[-1][1]:
            start, end = intervals[-1]
            intervals[-1] = (start, max(end, span.end))
        else:
            intervals.append((span.start, span.end))
    return [
        SourceSpan(
            segment_id=segment.segment_id, start=start, end=end, quote=segment.content[start:end]
        )
        for start, end in intervals
    ]


def _extract(
    request: CompactionRequest, group_id: str, group: SourceGroup, digests: dict[str, str]
) -> _Change:
    annotation = group.annotation
    assert annotation is not None and annotation.archive_ref is not None
    spans: dict[str, list[SourceSpan]] = defaultdict(list)
    for item in group.continuity:
        spans[item.span.segment_id].append(item.span)
    for span in annotation.highlights:
        spans[span.segment_id].append(span)

    excerpts: list[SourceSpan] = []
    parents: list[ParentRef] = []
    omissions: list[SourceRange] = []
    for segment in group.members:
        sid = segment.segment_id
        parents.append(
            ParentRef(
                segment_id=sid,
                source_ref=segment.source_ref,
                source_revision=segment.source_revision,
                content_hash=digests[sid],
            )
        )
        merged = _merge_spans(segment, spans[sid])
        excerpts.extend(merged)
        cursor = 0
        for excerpt in merged:
            if cursor < excerpt.start:
                omissions.append(SourceRange(segment_id=sid, start=cursor, end=excerpt.start))
            cursor = excerpt.end
        if cursor < len(segment.content):
            omissions.append(SourceRange(segment_id=sid, start=cursor, end=len(segment.content)))

    summary = ExtractiveSummary(
        schema_version="1.0",
        kind="extractive",
        parent_refs=parents,
        excerpts=excerpts,
        archive_ref=annotation.archive_ref,
        omitted_ranges=omissions,
        omission_notice="Partial excerpts; original source remains at archive_ref.",
    )
    name = f"{_TRANSFORM_REVISION}:{group_id}"
    sid = str(uuid5(request.request_id, f"segment:{name}"))
    target_group = str(uuid5(request.request_id, f"group:{name}"))
    content = summary.model_dump_json()
    revision = sha256(f"{_TRANSFORM_REVISION}\n{content}".encode()).hexdigest()
    return _Change(
        GroupTransform(
            source_group_id=group_id,
            action="EXTRACT",
            target_group_id=target_group,
            source_segment_ids=[s.segment_id for s in group.members],
            output_segment_ids=[sid],
            spans=excerpts,
            archive_ref=annotation.archive_ref,
        ),
        ContextSegment(
            segment_id=sid,
            group_id=target_group,
            order=group.members[0].order,
            kind="summary_data",
            source_ref=f"compaction:{request.request_id}:{sid}",
            source_revision=revision,
            retention="optional",
            priority=group.members[0].priority,
            content=content,
            tool_call_ref=None,
        ),
    )


def _change_for(
    request: CompactionRequest,
    group_id: str,
    group: SourceGroup,
    earlier_kept: dict[tuple[tuple[str, str, str, str, int], ...], str],
    digests: dict[str, str],
) -> _Change | None:
    if group.droppable:
        winner = earlier_kept.get(group.duplicate_key())
        if winner is not None:
            return _Change(
                GroupTransform(
                    source_group_id=group_id,
                    action="DROP_DUPLICATE",
                    target_group_id=winner,
                    source_segment_ids=[s.segment_id for s in group.members],
                    output_segment_ids=[],
                    spans=[],
                    archive_ref=None,
                ),
                None,
            )
    return _extract(request, group_id, group, digests) if group.extractable else None


def _coverage(item: ContinuityItem, transform: GroupTransform) -> CoverageEntry:
    span = item.span
    if transform.action == "KEEP":
        return CoverageEntry(
            item_id=item.item_id,
            location="kept",
            target_segment_id=span.segment_id,
            excerpt_index=None,
        )
    for index, excerpt in enumerate(transform.spans):
        if (
            excerpt.segment_id == span.segment_id
            and excerpt.start <= span.start < span.end <= excerpt.end
        ):
            return CoverageEntry(
                item_id=item.item_id,
                location="excerpt",
                target_segment_id=transform.output_segment_ids[0],
                excerpt_index=index,
            )
    raise CompactionValidationError("candidate_invalid")


def _projection(
    groups: dict[str, SourceGroup],
    changes: dict[str, _Change],
) -> list[ContextSegment]:
    segments: list[ContextSegment] = []
    for group_id, group in groups.items():
        change = changes.get(group_id)
        if change is None:
            segments.extend(group.members)
        elif change.replacement is not None:
            segments.append(change.replacement)
    # Members of an R1-B group may be separated by another group.
    return sorted(segments, key=lambda s: s.order)


def _candidate(
    request: CompactionRequest,
    groups: dict[str, SourceGroup],
    changes: dict[str, _Change],
    budget: CompactionBudget,
    before: int,
    after: int,
) -> CompactionCandidate:
    transforms: list[GroupTransform] = []
    coverage: dict[str, CoverageEntry] = {}
    for group_id, group in groups.items():
        change = changes.get(group_id)
        if change is None:
            ids = [s.segment_id for s in group.members]
            transform = GroupTransform(
                source_group_id=group_id,
                action="KEEP",
                target_group_id=group_id,
                source_segment_ids=ids,
                output_segment_ids=ids,
                spans=[],
                archive_ref=None,
            )
        else:
            transform = change.transform
        transforms.append(transform)
        coverage.update((item.item_id, _coverage(item, transform)) for item in group.continuity)

    context = request.context
    return CompactionCandidate(
        schema_version="1.0",
        request_id=request.request_id,
        transform_revision=_TRANSFORM_REVISION,
        parent_context_ref=context.snapshot_ref,
        expected_head=request.expected_head,
        authority_revision=request.authority_revision,
        projected_context=context.model_copy(update={"segments": _projection(groups, changes)}),
        source_digests=request.source_digests,
        continuity=request.continuity,
        execution_refs=request.execution_refs,
        transforms=transforms,
        coverage=[coverage[item.item_id] for item in request.continuity],
        measurement=CompactionMeasurement(
            before_tokens=before,
            after_tokens=after,
            input_allowance_tokens=budget.allowance,
            target_tokens=budget.target,
            basis=context.profile.measurement_basis,
            profile_revision=context.profile.profile_revision,
            renderer_revision=context.profile.renderer_revision,
        ),
    )


def _measure(counter: LocalRendererCounter, candidate: ContextCandidate) -> int:
    try:
        measurement = checked_measurement(counter.measure(candidate), candidate.profile)
    except CounterUnsupportedError:
        measurement = None
    if measurement is None:
        raise CompactionValidationError("budget_unknown")
    return measurement.input_tokens


def _decision(
    request: CompactionRequest,
    *,
    skipped: CompactionReason | None = None,
    rejected: CompactionReason | None = None,
    candidate: CompactionCandidate | None = None,
) -> CompactionOutcome:
    return CompactionOutcome(
        schema_version="1.0",
        request_id=request.request_id,
        kind="skipped" if skipped else "rejected" if rejected else "candidate_ready",
        reason=skipped or rejected,
        candidate=candidate,
    )


class CompactionPlanner:
    def plan(self, request: CompactionRequest, counter: LocalRendererCounter) -> CompactionOutcome:
        """Propose a candidate locally. Boundary counters are supplied by the caller."""
        # Own all nested arrays so an outcome cannot mutate the caller's snapshot.
        current = request.model_copy(deep=True)
        try:
            validate_compaction_request(current)
            snapshot = snapshot_from_dto(current.context)
        except CompactionValidationError as error:
            return _decision(current, rejected=error.reason)
        except ValueError:
            return _decision(current, rejected="source_invalid")
        if validate_snapshot(snapshot) is None:
            return _decision(current, rejected="source_invalid")
        skip = boundary_skip(current.boundary, current.policy)
        if skip is not None:
            return _decision(current, skipped=skip)
        profile = snapshot.profile
        if profile is None or not supports_profile(profile):
            return _decision(current, rejected="budget_unknown")
        allowance = input_allowance(
            profile, snapshot.output_reserve_tokens, snapshot.safety_margin_tokens
        )
        if allowance is None:
            return _decision(current, rejected="budget_unknown")
        rendered = ContextCandidate(
            profile=profile,
            mode=snapshot.mode,
            output_reserve_tokens=snapshot.output_reserve_tokens,
            safety_margin_tokens=snapshot.safety_margin_tokens,
            segments=snapshot.segments,
        )
        try:
            return self._compact(current, counter, rendered, allowance)
        except CompactionValidationError as error:
            return _decision(current, rejected=error.reason)
        except ValidationError:
            return _decision(current, rejected="candidate_invalid")

    def _compact(
        self,
        request: CompactionRequest,
        counter: LocalRendererCounter,
        rendered: ContextCandidate,
        allowance: int,
    ) -> CompactionOutcome:
        before = after = _measure(counter, rendered)
        budget = CompactionBudget.from_measurement(allowance, before, request.policy)
        if before < budget.trigger:
            return _decision(request, skipped="below_trigger")
        # CP-01 requires target_tokens >= 1, even when the policy rounds to zero.
        if budget.target == 0:
            return _decision(request, rejected="budget_unknown")

        groups = source_groups(request)
        digests = {digest.segment_id: digest.content_hash for digest in request.source_digests}
        changes: dict[str, _Change] = {}
        earlier_kept: dict[tuple[tuple[str, str, str, str, int], ...], str] = {}
        render_segments = {segment.segment_id: segment for segment in rendered.segments}
        oversized_trial = False
        for group_id, group in groups.items():
            change = _change_for(request, group_id, group, earlier_kept, digests)
            if change is not None:
                value = change.replacement
                if value is not None and len(value.content.encode("utf-8")) > MAX_SEGMENT_BYTES:
                    oversized_trial = True
                    continue
                trial_changes = {**changes, group_id: change}
                projection = _projection(groups, trial_changes)
                if sum(len(s.content.encode("utf-8")) for s in projection) > MAX_CONTENT_BYTES:
                    oversized_trial = True
                    continue
                if value is not None:
                    if value.segment_id in render_segments or value.group_id in groups:
                        raise CompactionValidationError("candidate_invalid")
                    render_segments[value.segment_id] = RenderSegment(**value.model_dump())
                trial = replace(
                    rendered, segments=tuple(render_segments[s.segment_id] for s in projection)
                )
                counted = _measure(counter, trial)
                if counted < after:
                    # Unchanged groups retain their original coverage and Tool
                    # protocol. Prove each changed group's ledger before accepting
                    # the trial, then verify the entire candidate at the exit.
                    for item in group.continuity:
                        _coverage(item, change.transform)
                    changes, after = trial_changes, counted
                    if after <= budget.target and before - after >= budget.minimum_savings:
                        candidate = _candidate(request, groups, changes, budget, before, after)
                        if len(candidate.model_dump_json().encode("utf-8")) <= (
                            request.policy.candidate_max_bytes
                        ):
                            validate_candidate(request, candidate)
                            return _decision(request, candidate=candidate)
                    continue
            if not group.protected:
                earlier_kept.setdefault(group.duplicate_key(), group_id)

        if after > budget.allowance:
            return _decision(request, rejected="mandatory_overflow")
        if not changes:
            reason: CompactionReason = "candidate_invalid" if oversized_trial else "no_safe_change"
            return _decision(request, rejected=reason)
        candidate = _candidate(request, groups, changes, budget, before, after)
        validate_candidate(request, candidate)
        return _decision(request, candidate=candidate)
