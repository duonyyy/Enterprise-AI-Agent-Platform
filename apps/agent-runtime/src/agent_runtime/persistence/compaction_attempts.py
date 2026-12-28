"""Internal reservation identity and CP-01 checkpoint channel transitions."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, Final
from uuid import UUID

from agent_contracts.compaction_spec import (
    AttemptReceipt,
    CompactionRequest,
    CompactionValidationError,
    ContextCompactionState,
    validate_compaction_request,
)
from agent_contracts.manifest import canonicalize_json
from pydantic import BaseModel, ConfigDict, Field

from agent_runtime.context.compaction_policy import boundary_skip

COMPACTION_CHANNEL: Final = "context_compaction_v1"


class ReservationUnknownError(Exception):
    """Commit response lost and the original reservation could not be confirmed."""


class ReservationRecipe(BaseModel):
    """Encrypted snapshot metadata for rebuilding the exact request from source refs."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    request: CompactionRequest = Field(repr=False)
    messages: dict[UUID, tuple[str, str]] = Field(repr=False)

    @classmethod
    def from_request(
        cls, request: CompactionRequest, messages: dict[UUID, tuple[str, str]]
    ) -> "ReservationRecipe":
        data = request.model_dump(mode="json")
        for segment in data["context"]["segments"]:
            segment["content"] = " "
        for span in _source_spans(data):
            span["quote"] = " "
        return cls(
            request=CompactionRequest.model_validate_json(canonicalize_json(data)),
            messages=messages,
        )

    def restore(self, contents: dict[str, str], checkpoint_ref: str) -> CompactionRequest:
        data = self.request.model_dump(mode="json")
        data["expected_head"]["checkpoint_ref"] = checkpoint_ref
        by_id = {}
        for segment in data["context"]["segments"]:
            content = contents[segment["source_ref"]]
            segment["content"] = content
            by_id[segment["segment_id"]] = content
        for span in _source_spans(data):
            span["quote"] = by_id[span["segment_id"]][span["start"] : span["end"]]
        return CompactionRequest.model_validate_json(canonicalize_json(data))


def _source_spans(request: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for item in request["continuity"]:
        yield item["span"]
    for annotation in request["annotations"]:
        yield from annotation["highlights"]


@dataclass(frozen=True, slots=True)
class AttemptIdentity:
    receipt: AttemptReceipt
    pinned_digest: str = field(repr=False)

    @classmethod
    def from_request(cls, request: CompactionRequest) -> "AttemptIdentity":
        validate_compaction_request(request)
        context = request.context
        hashes = {source.segment_id: source.content_hash for source in request.source_digests}
        # Only semantic inputs count towards the per-snapshot limit. Rebinding a
        # lease, changing a correlation ID or moving the head grants no extra try.
        semantic = {
            "scope": context.scope.model_dump(mode="json"),
            "run": context.run_ref,
            "agent_version": context.agent_version_ref,
            "sources": [
                (
                    segment.segment_id,
                    segment.source_ref,
                    segment.source_revision,
                    hashes[segment.segment_id],
                )
                for segment in context.segments
            ],
            "continuity": [item.model_dump(mode="json") for item in request.continuity],
            "annotations": [item.model_dump(mode="json") for item in request.annotations],
            "policy": (context.policy_revision, request.policy.revision),
            "profile": (
                context.profile.profile_ref,
                context.profile.profile_revision,
                context.profile.renderer_revision,
            ),
            "authority": request.authority_revision,
        }
        receipt = AttemptReceipt(
            request_id=request.request_id,
            snapshot_ref=context.snapshot_ref,
            input_digest=sha256(canonicalize_json(semantic)).hexdigest(),
        )
        # Bind the exact planner inputs separately. The saver supplies the new
        # head and authoritative counters, so retries can use either head.
        pinned = request.model_dump(
            mode="json",
            exclude={
                "expected_head": {"checkpoint_ref"},
                "boundary": {
                    "attempts_for_snapshot",
                    "attempts_for_run",
                    "activations_for_run",
                    "has_prior_compaction",
                },
            },
        )
        return cls(receipt, sha256(canonicalize_json(pinned)).hexdigest())


def read_state(values: dict[str, Any]) -> ContextCompactionState:
    if COMPACTION_CHANNEL not in values:
        return ContextCompactionState(
            schema_version="1.0",
            context_revision=0,
            active_artifact=None,
            activation_count=0,
            activation_receipts=[],
            attempt_receipts=[],
        )
    return ContextCompactionState.model_validate_json(canonicalize_json(values[COMPACTION_CHANNEL]))


def reserve_in_state(
    state: ContextCompactionState,
    request: CompactionRequest,
    receipt: AttemptReceipt,
    *,
    resume: bool,
) -> tuple[ContextCompactionState, CompactionRequest]:
    prior = state.attempt_receipts[:-1] if resume else state.attempt_receipts
    if any(item.request_id == receipt.request_id for item in prior):
        raise CompactionValidationError("source_invalid")
    boundary = request.boundary.model_copy(
        update={
            "attempts_for_snapshot": sum(
                item.input_digest == receipt.input_digest for item in prior
            ),
            "attempts_for_run": len(prior),
            "activations_for_run": state.activation_count,
            "has_prior_compaction": state.activation_count > 0,
        }
    )
    reason = boundary_skip(boundary, request.policy)
    if reason:
        raise CompactionValidationError(reason)
    if not resume:
        state = state.model_copy(update={"attempt_receipts": [*prior, receipt]})
    return state, request.model_copy(update={"boundary": boundary})
