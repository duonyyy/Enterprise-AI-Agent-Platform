"""Opt-in, single-run test profile. All effects and receipt reads go through ToolDispatcher."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from langgraph.checkpoint.base import empty_checkpoint
from platform_common.approval_intent import ApprovalIntentReader
from platform_common.approval_lifecycle import PROFILE, ApprovalConflict
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.execution import (
    ExecutionCommand,
    ExecutionDisposition,
    ExecutionDispositionType,
    LeaseIdentity,
)
from platform_common.ingest_authority import SessionAuthorityPort
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.runtime_keys import RuntimeKeyResolverPort
from sqlalchemy import text

from agent_runtime.application.execution.result_finalizer import ResultFinalizer
from agent_runtime.application.execution.state_owner import ExecutionStateOwner, SessionFactory
from agent_runtime.application.execution.tool_approval import park_tool_approval
from agent_runtime.application.run_data_service import RunDataService
from agent_runtime.application.run_result_service import RunResultService
from agent_runtime.auth import RuntimePrincipal
from agent_runtime.llm.response_receipt import EncryptedResponseStore
from agent_runtime.persistence.checkpoint_crypto import CheckpointCorruptError
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver, build_thread_id
from agent_runtime.persistence.execution_repository import LostLeaseError
from agent_runtime.settings import RuntimeSettings
from agent_runtime.tools.dispatcher import (
    ToolApprovalRequiredError,
    ToolDispatcher,
    ToolPolicyDeniedError,
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolRunProfile:
    """Server-side composition for a pinned test run. No environment or HTTP activation."""

    tenant_id: UUID
    workspace_id: UUID
    run_id: UUID
    settings: RuntimeSettings
    sessions: SessionFactory
    outbox: PostgresOutboxEventBus
    saver: PostgresCheckpointSaver
    store: S3SigV4ObjectStore
    keys: RuntimeKeyResolverPort
    intent_key_id: str
    parents: SessionAuthorityPort
    reader: ApprovalIntentReader
    gateway: ToolDispatcher

    def __post_init__(self) -> None:
        if self.settings.environment != "test" or not self.settings.run_execution_key:
            raise ValueError("Isolated Tool execution with grant verification required")

    @property
    def owner(self) -> ExecutionStateOwner:
        return ExecutionStateOwner(session_factory=self.sessions, outbox_publisher=self.outbox, settings=self.settings)

    @property
    def results(self) -> RunResultService:
        return RunResultService(session_factory=self.sessions, object_store=self.store,
                                bucket=self.store.default_bucket, settings=self.settings)

    async def recover(self) -> None:
        # Query authority is independent of the creator and cannot publish a run result.
        await self.gateway.recover_draft(self.tenant_id, self.workspace_id, self.run_id)

    async def execute(self, command: ExecutionCommand, *, receipt_only: bool = False) -> ExecutionDisposition:
        lease = command.lease_identity
        try:
            return await self._execute(lease, receipt_only=receipt_only)
        except LostLeaseError:
            return ExecutionDisposition(ExecutionDispositionType.LOST_LEASE, lease)
        except (ToolApprovalRequiredError, ToolPolicyDeniedError, ApprovalConflict):
            # Only lifecycle owners may close work. A denial after dispatch
            # must leave its evidence available for the independent GET writer.
            return ExecutionDisposition(ExecutionDispositionType.DENIED, lease,
                                        error_code="execution_authority_denied")

    async def _execute(self, lease: LeaseIdentity, *, receipt_only: bool) -> ExecutionDisposition:
        if (lease.tenant_id, lease.workspace_id, lease.run_id) != (
            str(self.tenant_id), str(self.workspace_id), str(self.run_id),
        ):
            raise LostLeaseError("Tool worker scope mismatch")
        async with self.sessions(lease.tenant_id, lease.workspace_id, None) as db:
            row = (await db.execute(text("""
                SELECT j.resume_decision_id,o.status AS operation_status
                FROM runtime.runs r JOIN runtime.jobs j ON
                  (j.tenant_id,j.workspace_id,j.run_id)=(r.tenant_id,r.workspace_id,r.id)
                JOIN catalog.agent_versions a ON (a.tenant_id,a.workspace_id,a.id)=
                  (r.tenant_id,r.workspace_id,r.agent_version_id)
                LEFT JOIN runtime.tool_operations o ON (o.tenant_id,o.workspace_id,o.run_id,o.owner_job_id)=
                  (j.tenant_id,j.workspace_id,j.run_id,j.id) AND o.step_key='tool'
                WHERE r.tenant_id=:tenant AND r.workspace_id=:workspace AND r.id=:run AND j.id=:job
                  AND j.job_type='run' AND j.status='leased' AND j.lease_token=:token
                  AND j.attempt=:attempt AND j.leased_by=:worker AND j.leased_until>clock_timestamp()
                  AND a.bindings_sealed_at IS NOT NULL AND a.frozen_spec->>'mode'='fixed_plan'
                  AND r.conversation_id IS NULL AND j.payload_ref IS NOT DISTINCT FROM r.input_ref
                  AND r.status IN ('queued','waiting_approval','running')
                  AND (r.status='queued' OR r.tool_profile_revision=:profile)
                  AND (SELECT count(*) FROM catalog.agent_tool_bindings b
                       WHERE (b.tenant_id,b.workspace_id,b.agent_version_id)=(a.tenant_id,a.workspace_id,a.id))=1
            """), {"tenant": self.tenant_id, "workspace": self.workspace_id, "run": self.run_id,
                   "job": UUID(lease.job_id), "token": UUID(lease.lease_token), "attempt": lease.attempt,
                   "worker": lease.leased_by, "profile": PROFILE})).mappings().one_or_none()
        if row is None:
            raise LostLeaseError("Pinned Tool run unavailable")
        if row["operation_status"] == "succeeded":
            return await self.finish(lease)
        if receipt_only:
            raise LostLeaseError("Receipt recovery cannot issue a Tool action")
        if row["operation_status"] in ("executing", "unknown"):
            await self.recover()
            return ExecutionDisposition(ExecutionDispositionType.BLOCKED_UNKNOWN, lease)
        if row["operation_status"] == "failed":
            return await self.owner.fail_execution(lease_identity=lease, error_code="execution_backend_unavailable")
        if not self.gateway.dispatch_enabled:
            return ExecutionDisposition(ExecutionDispositionType.DENIED, lease)
        if row["resume_decision_id"] is not None:
            result = await self.owner.resume_tool(lease=lease, gateway=self.gateway, reader=self.reader)
        else:
            begin, grant, _ = await self.owner.begin_execution(
                lease_identity=lease, require_grant=True, tool_approval_profile=True,
                max_wall_time_seconds=self.settings.run_execution_max_wall_time_seconds,
            )
            if not begin.success or grant is None:
                return ExecutionDisposition(ExecutionDispositionType.DENIED, lease, error_code=begin.error_code)
            current, action, intent = await self.gateway.fixed_plan(lease, trace=True)
            if grant != current:
                raise ToolPolicyDeniedError("Grant changed during Tool planning")
            if intent is not None:
                await park_tool_approval(
                    sessions=self.sessions, outbox=self.outbox, saver=self.saver, store=self.store,
                    keys=self.keys, key_id=self.intent_key_id, sessions_authority=self.parents,
                    lease=lease, grant=grant, intent=intent,
                )
                return ExecutionDisposition(ExecutionDispositionType.COMPLETED, lease, terminal=False)
            result = await self.gateway.execute(lease, intent=action)
        if result.status != "succeeded":
            return ExecutionDisposition(ExecutionDispositionType.BLOCKED_UNKNOWN, lease)
        return await self.finish(lease)

    async def finish(self, lease: LeaseIdentity) -> ExecutionDisposition:
        """Receipt-only path, also used after a crash at the final permitted attempt."""
        grant, _, approved = await self.gateway.fixed_plan(lease)
        principal = RuntimePrincipal(
            subject=grant.subject, user_id=grant.user_id, tenant_id=grant.tenant_id,
            workspace_id=grant.workspace_id, roles=(), scopes=frozenset(grant.original_scopes),
            token_scopes=frozenset(grant.original_scopes), session_id=grant.parent_session_id,
            token_expires_at=datetime.fromisoformat(grant.authority_expires_at).timestamp(),
        )
        owner = self.owner
        await owner.revalidate_authority(principal)
        receipt = await self.gateway.verified_tool_receipt(lease)
        saver = self.saver.bind_lease(lease)
        config = {"configurable": {"thread_id": build_thread_id(
            tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=grant.run_id,
        ), "checkpoint_ns": ""}}
        head = await saver.aget_tuple(config)
        if head is not None and head.pending_writes:
            raise CheckpointCorruptError("Pending Tool writes at END")
        if approved is not None:
            if not receipt.parent_id:
                raise CheckpointCorruptError("Tool approval parent missing")
            parent = await saver.aget_tuple({"configurable": {**config["configurable"],
                                                              "checkpoint_id": receipt.parent_id}})
            if parent is None or parent.pending_writes or parent.checkpoint["channel_values"] != {
                "tool_approval": {"graph_revision": PROFILE, "step_key": "tool", "run_id": grant.run_id,
                                  "tool_version_id": str(receipt.tool_version_id), "action_hash": approved.action_hash,
                                  "request_hash": receipt.request_hash},
            }:
                raise CheckpointCorruptError("Invalid Tool approval parent")
        finalizer = ResultFinalizer(
            owner=owner, results=self.results,
            receipts=EncryptedResponseStore(store=self.store, bucket=self.store.default_bucket,
                                           key_resolver=self.keys, primary_key_id=self.settings.run_execution_key_id),
        )
        if head is not None and head.checkpoint["id"] != receipt.parent_id:
            state = head.checkpoint["channel_values"]
        else:
            if receipt.parent_id is not None:
                if head is None:
                    raise CheckpointCorruptError("Missing approved Tool head")
                config = head.config
            intent = await finalizer.stage_tool(
                gateway=self.gateway, lease=lease, principal=principal,
                data=RunDataService(object_store=self.store, bucket=self.store.default_bucket),
            )
            state = {"tenant_id": lease.tenant_id, "workspace_id": lease.workspace_id, "run_id": grant.run_id,
                     "job_id": lease.job_id, "graph_revision": PROFILE, "status": "completed",
                     "finalization_intent": intent}
            snapshot = empty_checkpoint()
            snapshot["channel_values"] = state
            snapshot["channel_versions"] = dict.fromkeys(state, 1)
            await saver.aput(config, snapshot, {"source": "update", "step": int(approved is not None),
                                                "parents": {}}, snapshot["channel_versions"])
        return await finalizer.finalize_tool(
            gateway=self.gateway, lease=lease, principal=principal, saver=saver, state=state,
        )
