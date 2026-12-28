"""Run-local extractive compaction for the Document QA model boundary."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid5

from agent_contracts.compaction_spec import (
    CompactionBoundary,
    CompactionPolicy,
    CompactionRequest,
    CompactionValidationError,
    ContextCompactionState,
    ContinuityItem,
    ExpectedHead,
    SourceDigest,
    SourceSpan,
)
from agent_contracts.context_spec import (
    ContextBuildRequest,
    ContextScope,
    ContextSegment,
    ModelContextProfile,
)
from agent_contracts.document_qa import KnowledgeContext
from agent_contracts.manifest import canonicalize_json
from agent_contracts.model_contracts import ModelGenerationRequest, ModelProfile
from platform_common.execution import LeaseIdentity
from platform_common.object_store import S3SigV4ObjectStore

from agent_runtime.application.execution.compaction_counter import CompactionRequestCounter
from agent_runtime.application.execution.knowledge import RunKnowledge
from agent_runtime.application.execution.knowledge_compaction_context import (
    POLICY_REVISION,
    RENDERER_REVISION,
    SYSTEM_POLICY,
    KnowledgeCompactionRenderer,
)
from agent_runtime.auth import RuntimePrincipal, get_parent_session_verifier
from agent_runtime.context.compactor import CompactionPlanner
from agent_runtime.context.planning.boundary import snapshot_from_dto
from agent_runtime.context.planning.models import ContextCandidate
from agent_runtime.context.planning.planner import input_allowance
from agent_runtime.engines.langgraph.context import (
    ExecutionCapabilityError,
    compose_prompts,
    validate_inputs,
)
from agent_runtime.engines.langgraph.state import AgentRunState, build_model_request_id
from agent_runtime.llm.errors import ModelContextTooLargeError, ModelPolicyDeniedError
from agent_runtime.llm.gateway import ModelGateway
from agent_runtime.llm.secrets import ScopedSecretResolver
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver
from agent_runtime.persistence.compaction_store import CompactionStore
from agent_runtime.persistence.knowledge_compaction_authority import (
    KnowledgeCompactionAuthority,
    source_annotation,
)
from agent_runtime.settings import RuntimeSettings

POLICY = CompactionPolicy(
    revision="document-qa-compaction-v1",
    trigger_permille=800,
    target_permille=600,
    min_savings_tokens=64,
    min_savings_permille=50,
    tail_groups=2,
    cooldown_groups=2,
    max_attempts_per_snapshot=1,
    max_activations_per_run=16,
    candidate_max_bytes=262144,
    max_attempts_per_run=32,
)


def projection(context: ContextBuildRequest) -> ContextCandidate:
    snapshot = snapshot_from_dto(context)
    if snapshot.profile is None:
        raise CompactionValidationError("budget_unknown")
    return ContextCandidate(
        snapshot.profile,
        snapshot.mode,
        snapshot.output_reserve_tokens,
        snapshot.safety_margin_tokens,
        snapshot.segments,
    )


@dataclass(frozen=True, slots=True)
class CompactedKnowledge:
    request: ModelGenerationRequest = field(repr=False)
    tokens: int
    output_reserve: int
    allowance: int

    def validate_request(
        self, request: ModelGenerationRequest, total_token_limit: int | None
    ) -> None:
        if request.model_dump(exclude={"deadline"}) != self.request.model_dump(
            exclude={"deadline"}
        ):
            raise ModelPolicyDeniedError("Knowledge compaction request changed")
        self.admit_native(self.tokens, total_token_limit, 0)

    def admit_native(self, tokens: int, total: int | None, framing: int) -> None:
        if (
            tokens != self.tokens
            or framing != 0
            or tokens > self.allowance
            or total is None
            or tokens + self.output_reserve > total
        ):
            raise ModelContextTooLargeError("Knowledge compaction count or budget changed")


class KnowledgeCompaction:
    def __init__(
        self,
        knowledge: RunKnowledge,
        gateway: ModelGateway,
        objects: S3SigV4ObjectStore,
        settings: RuntimeSettings,
    ) -> None:
        self.knowledge, self.gateway, self.objects, self.settings = (
            knowledge,
            gateway,
            objects,
            settings,
        )

    def _route(self, state: AgentRunState) -> ModelProfile | None:
        try:
            model_id = UUID(state["model_config_id"])
        except (KeyError, ValueError, TypeError, AttributeError):
            return None
        route = self.gateway.knowledge_compaction_profiles.get(model_id)
        if route is None or (route.provider, route.model_id) != (
            state.get("requested_provider"),
            state.get("requested_model"),
        ):
            return None
        return route

    def enabled(self, state: AgentRunState) -> bool:
        settings = state.get("settings", {})
        reserve = settings.get("max_output_tokens")
        route = self._route(state)
        return (
            self.settings.run_knowledge_compaction_enabled
            and state.get("graph_revision") == "document_qa_v1"
            and route is not None
            and type(reserve) is int
            and 0 < reserve <= route.context_limits.max_output_tokens
            and settings.get("response_format") is None
        )

    def _counter(
        self, state: AgentRunState, context: ContextBuildRequest
    ) -> CompactionRequestCounter:
        route = self._route(state)
        if route is None or context.profile != self._profile(state, route):
            raise CompactionValidationError("budget_unknown")
        settings = canonicalize_json(state["settings"])
        renderer = KnowledgeCompactionRenderer(
            context.scope.tenant_id,
            context.scope.workspace_id,
            build_model_request_id(state["run_id"]),
            UUID(state["model_config_id"]),
            route.provider,
            route.model_id,
            settings,
            canonicalize_json(state["knowledge_context"]),
        )
        return CompactionRequestCounter(
            projection(context).profile,
            route.model_dump_json().encode(),
            renderer.model_config_id,
            settings,
            self.gateway.local_token_profiler(renderer.model_config_id),
            renderer.render,
        )

    def _profile(self, state: AgentRunState, route: ModelProfile) -> ModelContextProfile:
        budget = state["spec"].get("limits", {}).get("maxTotalTokens", 16000)
        model_id = state["model_config_id"]
        evidence = self.gateway.counter_evidence.get(UUID(model_id), "verified-utf8-v1")
        route_digest = sha256(canonicalize_json(route.model_dump(mode="json"))).hexdigest()
        return ModelContextProfile(
            schema_version="1.0",
            profile_ref=f"route:{model_id}",
            profile_revision=f"qa:{route_digest}",
            profile_kind="provider",
            provider_ref=route.provider,
            model_ref=route.model_id,
            context_window_tokens=min(budget, route.context_limits.context_window),
            input_token_limit=route.context_limits.max_input_tokens,
            max_output_tokens=route.context_limits.max_output_tokens,
            renderer_revision=RENDERER_REVISION,
            measurement_basis="validated_upper_bound",
            evidence_ref=f"gateway:{model_id}:{evidence}",
        )

    async def _request(
        self,
        state: AgentRunState,
        principal: RuntimePrincipal,
        lease: LeaseIdentity,
        head: str,
        ledger: ContextCompactionState,
    ) -> CompactionRequest | None:
        route = self._route(state)
        if (
            route is None
            or len(KnowledgeContext.model_validate(state["knowledge_context"]).items) <= 2
        ):
            return None
        proofs = await self.knowledge.compaction_sources(state, principal)
        annotations = [source_annotation(proof) for proof in proofs]
        if not any(annotation.extraction_allowed for annotation in annotations[:-2]):
            return None
        now = datetime.now(UTC)
        validity = min(proof.receipt.annotations.valid_until for proof in proofs if proof.receipt)
        if validity <= now:
            return None
        run = UUID(state["run_id"])
        request_id = uuid5(run, POLICY_REVISION)
        instruction, task = compose_prompts(state["spec"], state["inputs"])
        agent = state["agent_version_id"]
        mandatory: list[
            tuple[Literal["system_policy", "agent_instruction", "user_message"], str, str, str]
        ] = [
            ("system_policy", "runtime-policy:document-qa", POLICY_REVISION, SYSTEM_POLICY),
            ("agent_instruction", agent, agent, instruction),
            (
                "user_message",
                f"run:{run}:input",
                sha256(validate_inputs(state["inputs"])).hexdigest(),
                task,
            ),
        ]
        segments = [
            ContextSegment(
                segment_id=kind,
                group_id=kind,
                order=order,
                kind=kind,
                source_ref=ref,
                source_revision=revision,
                retention="mandatory",
                priority=0,
                content=content,
                tool_call_ref=None,
            )
            for order, (kind, ref, revision, content) in enumerate(mandatory)
        ]
        segments.extend(
            ContextSegment(
                segment_id=proof.reference,
                group_id=proof.reference,
                order=order,
                kind="retrieved_data",
                source_ref=proof.reference,
                source_revision=proof.revision,
                retention="optional",
                priority=1,
                content=proof.item.text,
                tool_call_ref=None,
            )
            for order, proof in enumerate(proofs, start=len(mandatory))
        )
        context = ContextBuildRequest(
            schema_version="1.0",
            request_id=request_id,
            scope=ContextScope(
                tenant_id=UUID(principal.tenant_id),
                workspace_id=UUID(principal.workspace_id),
                user_id=UUID(principal.user_id),
            ),
            snapshot_ref=f"run:{run}:document-qa",
            policy_revision=POLICY_REVISION,
            agent_version_ref=agent,
            run_ref=str(run),
            profile=self._profile(state, route),
            mode="text_tools",
            output_reserve_tokens=state["settings"]["max_output_tokens"],
            safety_margin_tokens=max(128, route.context_limits.output_reserve_margin),
            segments=segments,
        )
        return CompactionRequest(
            schema_version="1.0",
            request_id=request_id,
            context=context,
            expected_head=ExpectedHead(
                checkpoint_ref=head,
                context_revision=ledger.context_revision,
                lease_ref=f"job:{lease.job_id}:attempt:{lease.attempt}",
            ),
            authority_revision="pending",
            evaluated_at=now.isoformat(),
            source_valid_until=validity.isoformat(),
            policy=POLICY,
            boundary=CompactionBoundary(
                safe=True,
                blocked_reason=None,
                has_prior_compaction=False,
                new_complete_groups_since_last=0,
                attempts_for_snapshot=0,
                activations_for_run=ledger.activation_count,
                attempts_for_run=len(ledger.attempt_receipts),
            ),
            continuity=[
                ContinuityItem(
                    item_id="goal",
                    category="goal",
                    span=SourceSpan(segment_id="user_message", start=0, end=len(task), quote=task),
                )
            ],
            annotations=annotations,
            source_digests=[
                SourceDigest(
                    segment_id=segment.segment_id,
                    content_hash=sha256(segment.content.encode()).hexdigest(),
                )
                for segment in segments
            ],
            execution_refs=[],
        )

    async def resolve(
        self,
        state: AgentRunState,
        principal: RuntimePrincipal,
        lease: LeaseIdentity,
        saver: PostgresCheckpointSaver,
        head: str,
        ledger: ContextCompactionState,
        *,
        allow_new: bool,
    ) -> CompactedKnowledge | None:
        authority = KnowledgeCompactionAuthority(self.knowledge, state, principal)
        request = None
        if ledger.active_artifact is None:
            if not allow_new:
                return None
            if not ledger.attempt_receipts:
                request = await self._request(state, principal, lease, head, ledger)
                if request is None:
                    return None
                original = projection(request.context)
                measure = self._counter(state, request.context).measure(original)
                allowance = input_allowance(
                    original.profile, original.output_reserve_tokens, original.safety_margin_tokens
                )
                if allowance is None or measure is None:
                    raise CompactionValidationError("budget_unknown")
                if measure.input_tokens * 1000 < allowance * POLICY.trigger_permille:
                    return None
        secret_resolver = ScopedSecretResolver()
        try:
            async with CompactionStore.provision(
                saver,
                self.objects,
                self.settings,
                get_parent_session_verifier(self.settings),
                secret_resolver,
                primary=self.settings.run_knowledge_compaction_key_id,
                previous=self.settings.run_knowledge_compaction_previous_key_ids,
                knowledge=authority,
            ) as store:
                if ledger.active_artifact:
                    active = await store.recover_active()
                    if active is None or active[0].context.policy_revision != POLICY_REVISION:
                        raise CompactionValidationError("source_invalid")
                    context = active[1].projected_context
                elif allow_new:
                    if request is None:
                        request = await store.recover_reservation()
                    else:
                        request = await store.reserve_attempt(request)
                    outcome = CompactionPlanner().plan(
                        request, self._counter(state, request.context)
                    )
                    if outcome.candidate is None:
                        if outcome.reason == "mandatory_overflow":
                            # A definite denial before activation or model dispatch.
                            raise ExecutionCapabilityError(
                                "context_budget_exceeded",
                                "Required document context exceeds the input allowance",
                            )
                        if outcome.reason in {
                            "below_trigger",
                            "no_safe_change",
                            "insufficient_savings",
                        }:
                            return None
                        raise CompactionValidationError(outcome.reason or "candidate_invalid")
                    if any(
                        transform.action == "DROP_DUPLICATE"
                        for transform in outcome.candidate.transforms
                    ):
                        raise CompactionValidationError("candidate_invalid")
                    artifact = await store.materialize(request, outcome.candidate)
                    await store.activate(request, artifact)
                    context = (
                        await store.read(request, artifact, require_active=True)
                    ).projected_context
                else:
                    return None
        finally:
            secret_resolver.close()
        candidate = projection(context)
        counter = self._counter(state, context)
        measurement = counter.measure(candidate)
        allowance = input_allowance(
            candidate.profile, candidate.output_reserve_tokens, candidate.safety_margin_tokens
        )
        if measurement is None or allowance is None or measurement.input_tokens > allowance:
            raise CompactionValidationError("mandatory_overflow")
        return CompactedKnowledge(
            counter.render(candidate),
            measurement.input_tokens,
            candidate.output_reserve_tokens,
            allowance,
        )
