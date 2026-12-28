"""CP-02 group eligibility and candidate proofs over trusted input snapshots."""

from collections import defaultdict
from dataclasses import dataclass, field

from agent_contracts.compaction_spec import (
    CompactionCandidate,
    CompactionRequest,
    CompactionValidationError,
    ContinuityItem,
    GroupAnnotation,
    validate_compaction_candidate,
)
from agent_contracts.context_spec import ContextSegment

_DATA_KINDS = frozenset({"retrieved_data", "memory_data"})
_EXTRACTABLE_KINDS = _DATA_KINDS | {"assistant_message"}


@dataclass(frozen=True, slots=True)
class SourceGroup:
    members: tuple[ContextSegment, ...] = field(repr=False)
    continuity: tuple[ContinuityItem, ...] = field(repr=False)
    annotation: GroupAnnotation | None = field(repr=False)
    protected: bool
    has_direct_dependency: bool

    @property
    def extractable(self) -> bool:
        annotation = self.annotation
        return (
            not self.protected
            and not self.has_direct_dependency
            and annotation is not None
            and annotation.extraction_allowed
            and annotation.archive_ref is not None
            and bool(self.continuity or annotation.highlights)
        )

    @property
    def droppable(self) -> bool:
        # An annotation may encode a distinct archive or highlight even when the
        # source bytes match. Keep annotated groups out of duplicate removal.
        return (
            not self.protected
            and not self.has_direct_dependency
            and not self.continuity
            and self.annotation is None
            and all(member.kind in _DATA_KINDS for member in self.members)
        )

    def duplicate_key(self) -> tuple[tuple[str, str, str, str, int], ...]:
        # Compare exact content as well as source identity. CP-01 has already
        # checked the digest for every member against these same UTF-8 bytes.
        return tuple(
            (s.kind, s.source_ref, s.source_revision, s.content, s.priority) for s in self.members
        )


def source_groups(request: CompactionRequest) -> dict[str, SourceGroup]:
    members: dict[str, list[ContextSegment]] = defaultdict(list)
    group_ids: dict[str, str] = {}
    for segment in request.context.segments:
        members[segment.group_id].append(segment)
        group_ids[segment.segment_id] = segment.group_id
    continuity: dict[str, list[ContinuityItem]] = defaultdict(list)
    for item in request.continuity:
        continuity[group_ids[item.span.segment_id]].append(item)
    annotations = {a.group_id: a for a in request.annotations}
    references = {ref.ref for ref in request.execution_refs}
    tail = set(list(members)[-request.policy.tail_groups :])
    return {
        group_id: SourceGroup(
            members=tuple(group),
            continuity=tuple(continuity[group_id]),
            annotation=annotations.get(group_id),
            protected=group_id in tail
            or any(
                s.retention == "mandatory"
                or s.kind not in _EXTRACTABLE_KINDS
                or s.tool_call_ref is not None
                for s in group
            ),
            has_direct_dependency=group_id in references
            or any(s.segment_id in references for s in group),
        )
        for group_id, group in members.items()
    }


def validate_candidate(request: CompactionRequest, candidate: CompactionCandidate) -> None:
    """Reuse CP-01's source/coverage proofs and enforce CP-02 eligibility."""
    validate_compaction_candidate(request, candidate)
    groups = source_groups(request)
    for transform in candidate.transforms:
        group = groups[transform.source_group_id]
        if (transform.action == "EXTRACT" and not group.extractable) or (
            transform.action == "DROP_DUPLICATE" and not group.droppable
        ):
            raise CompactionValidationError("candidate_invalid")
