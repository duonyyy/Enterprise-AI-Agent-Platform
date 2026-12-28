"""R1-A DTO boundary. Schema resource loading stays outside the pure planner."""

from dataclasses import asdict

from agent_contracts.context_spec import ContextBuildError, ContextBuildRequest, ContextBuildResult

from agent_runtime.context.planning.models import (
    ContextFailure,
    ContextPlan,
    ContextScope,
    ContextSegment,
    ContextSnapshot,
    ModelContextProfile,
)


def snapshot_from_dto(request: ContextBuildRequest) -> ContextSnapshot:
    """Copy once into deeply immutable values; revalidate mutable DTO containers.

    Callers must supply an R1-A request parsed at ingress. Invalid structure raises
    Pydantic ValidationError here, never fabricates a request UUID. Semantic errors
    are returned by ContextPlanner with the snapshot's existing request ID.
    """
    validated = ContextBuildRequest.model_validate_json(request.model_dump_json())
    return ContextSnapshot(
        request_id=validated.request_id,
        scope=ContextScope(**validated.scope.model_dump()),
        snapshot_ref=validated.snapshot_ref,
        policy_revision=validated.policy_revision,
        agent_version_ref=validated.agent_version_ref,
        run_ref=validated.run_ref,
        profile=ModelContextProfile(**validated.profile.model_dump(exclude={"schema_version"})),
        mode=validated.mode,
        output_reserve_tokens=validated.output_reserve_tokens,
        safety_margin_tokens=validated.safety_margin_tokens,
        segments=tuple(ContextSegment(**s.model_dump()) for s in validated.segments),
    )


def to_contract(outcome: ContextPlan | ContextFailure) -> ContextBuildResult | ContextBuildError:
    """Validate metadata against R1-A; no prompt text crosses this boundary."""
    payload = asdict(outcome)
    payload["schema_version"] = "1.0"
    if isinstance(outcome, ContextFailure):
        return ContextBuildError.model_validate(payload)
    for key in (
        "selected_segment_ids",
        "omitted_segment_ids",
        "selected_group_ids",
        "omitted_group_ids",
    ):
        payload[key] = list(payload[key])
    return ContextBuildResult.model_validate(payload)
