"""Fenced Tool Gateway for builtin reads and approved synthetic drafts."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any, Literal
from uuid import UUID, uuid4

from agent_contracts.manifest import canonicalize_json
from agent_contracts.tool_identity import check_version, digest, invocation_identity
from agent_contracts.tool_spec import validate_intent, validate_result
from jsonschema import Draft202012Validator
from platform_common.approval_intent import ApprovalIntent, ApprovalIntentReader
from platform_common.approval_lifecycle import (
    POLICY_REVISION,
    PROFILE,
    ApprovalConflict,
    clock,
    lock_approval,
    lock_memberships,
    lock_run_job,
    lock_step,
    processing_cutoff,
    required_approver,
)
from platform_common.execution import EFFECTIVE_EXECUTION_DEADLINE, LeaseIdentity
from platform_common.governance_audit import AuditEventWrite, AuditOutcome, write_audit_event
from platform_common.ingest_authority import (
    IngestAuthorityDenied,
    SessionAuthorityPort,
    SessionAuthorityUnavailable,
    SessionBinding,
    SessionEvidence,
)
from platform_common.principal import AuthenticatedPrincipal
from platform_common.rls import set_rls_context
from platform_common.runtime_keys import RuntimeKeyResolverPort
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.application.execution.grant import (
    ExecutionGrant,
    ExecutionGrantError,
    decrypt_execution_grant,
    verify_tool_pins,
)
from agent_runtime.application.run_admission import OUTBOX_RUN_EVENTS_TOPIC, OutboxPublisherPort
from agent_runtime.application.run_events import RunEventType
from agent_runtime.auth import _scope_matches
from agent_runtime.persistence.checkpoint_crypto import CheckpointCorruptError
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver, build_thread_id
from agent_runtime.persistence.execution_repository import is_lease_fence_valid
from agent_runtime.persistence.run_data_repository import RunDataRepository
from agent_runtime.persistence.run_event_repository import RunEventRepository
from agent_runtime.persistence.tool_operations import (
    finish_operation,
    lock_operation,
    reclaim_reservation,
    reserve_operation,
    start_operation,
)
from agent_runtime.tools.draft_http import DraftDenied, DraftUnconfirmed, prepare_draft
from agent_runtime.tools.draft_policy import DraftProfile, DraftQuery, QueryAuthority
from agent_runtime.tools.receipts import (
    ToolReceipt,
    ToolReceiptIdentity,
    ToolReceiptStore,
    VerifiedToolReceipt,
)

logger = logging.getLogger(__name__)
STEP_KEY = "tool"
BUILTIN_TARGET = {
    "builtinKey": "lookup_test_item",
    "implementationRevision": 1,
    "environment": "test",
}


class ToolExecutionError(RuntimeError):
    pass


class ToolNotFoundError(ToolExecutionError):
    pass


class ToolSchemaValidationError(ToolExecutionError):
    pass


class ToolPolicyDeniedError(ToolExecutionError):
    pass


class ToolApprovalRequiredError(ToolExecutionError):
    pass


class ToolIdempotencyConflictError(ToolExecutionError):
    pass


class ToolAmbiguousOutcomeError(ToolExecutionError):
    pass


@dataclass(frozen=True, slots=True)
class ToolInvocation:
    """Legacy identity value retained for old diagnostics. It cannot dispatch."""

    principal: AuthenticatedPrincipal
    run_id: str
    agent_version_id: str
    tool_version_id: str
    operation_key: str
    arguments: dict[str, Any]
    step_key: str
    approval_request_id: str | None = None
    trace_id: str | None = None


@dataclass(frozen=True, slots=True)
class ToolResult:
    operation_id: UUID
    status: Literal["succeeded", "failed", "unknown"]
    replayed: bool
    output: dict[str, Any] | None = None

    def to_wire(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "operationId": str(self.operation_id),
            "status": self.status,
            "replayed": self.replayed,
        }
        if self.status == "succeeded":
            result["output"] = self.output
        else:
            result["errorCode"] = (
                "run_failed" if self.status == "failed" else "execution_backend_unavailable"
            )
        validate_result(result)
        return result


@dataclass(frozen=True, slots=True)
class _Authorized:
    session: AsyncSession
    spec: dict[str, Any]
    values: dict[str, Any]
    role: str | None
    members: dict[UUID, str]
    run: RowMapping
    job: RowMapping
    parent: SessionEvidence


@dataclass(frozen=True, slots=True)
class _Config:
    parents: SessionAuthorityPort
    keys: RuntimeKeyResolverPort
    receipts: ToolReceiptStore
    outbox: OutboxPublisherPort
    stock: Mapping[tuple[UUID, UUID], bool]
    drafts: DraftProfile | None
    saver: PostgresCheckpointSaver | None
    enabled: Callable[[], bool]


class ToolDispatcher:
    def __init__(
        self,
        session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
        *,
        environment: str = "production",
        parents: SessionAuthorityPort | None = None,
        keys: RuntimeKeyResolverPort | None = None,
        receipts: ToolReceiptStore | None = None,
        outbox: OutboxPublisherPort | None = None,
        builtin_stock: Mapping[tuple[UUID, UUID], bool] | None = None,
        drafts: DraftProfile | None = None,
        saver: PostgresCheckpointSaver | None = None,
        enabled: Callable[[], bool] = lambda: True,
    ) -> None:
        if session_factory is None:
            raise ValueError("ToolDispatcher requires an async PostgreSQL session factory")
        self._sessions = session_factory
        self._config = (
            _Config(parents, keys, receipts, outbox, dict(builtin_stock), drafts, saver, enabled)
            if environment == "test"
            and parents is not None
            and keys is not None
            and receipts is not None
            and outbox is not None
            and builtin_stock is not None
            else None
        )
        if self._config and any(type(value) is not bool for value in self._config.stock.values()):
            raise ValueError("Builtin stock must be a scoped boolean")

    @classmethod
    def compute_action_hash(cls, invocation: ToolInvocation) -> str:
        material = {
            "tenant_id": invocation.principal.tenant_id,
            "workspace_id": invocation.principal.workspace_id,
            "run_id": invocation.run_id,
            "step_key": invocation.step_key,
            "agent_version_id": invocation.agent_version_id,
            "tool_version_id": invocation.tool_version_id,
            "arguments": invocation.arguments,
        }
        return hashlib.sha256(
            json.dumps(material, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8"
            )
        ).hexdigest()

    @staticmethod
    async def verify_registry_context(
        session: AsyncSession,
        *,
        grant: ExecutionGrant,
        version_id: UUID,
        live_target: dict[str, Any],
        intent: dict[str, Any],
        step_key: str,
        policy_revision: int,
        required_role: str | None,
        expected: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Purely defensive boundary. Called with decrypted authority and a server-resolved target.

        This is not an execution capability. A future caller must supply the current policy
        and fixed plan step, and verify the session, worker lease and deadlines separately.
        """
        record, pin = await ToolDispatcher._registry_record(session, grant, version_id)
        try:
            spec = check_version(dict(record), live_target)
            validate_intent(intent, spec)
            identity = ToolDispatcher._identity(
                record,
                spec,
                live_target,
                grant,
                version_id,
                pin[1],
                intent["arguments"],
                step_key,
                policy_revision,
                required_role,
            )
        except (ValueError, TypeError, KeyError):
            raise ToolPolicyDeniedError("Invalid tool context") from None
        if expected is not None and expected != identity:
            raise ToolPolicyDeniedError("Tool context changed")
        return identity

    @staticmethod
    async def _registry_record(
        session: AsyncSession,
        grant: ExecutionGrant,
        version_id: UUID,
    ) -> tuple[RowMapping, tuple[str, str, str, str]]:
        if not await verify_tool_pins(session, grant):
            raise ToolPolicyDeniedError("Tool authority changed")
        pin = next((p for p in grant.tool_pins if p[0] == str(version_id)), None)
        if not pin:
            raise ToolPolicyDeniedError("Missing original grant")
        record = (
            (
                await session.execute(
                    text("""
            SELECT t.tool_key,t.kind,v.version,v.input_schema,v.output_schema,v.execution_config,
                   v.risk,v.sha256,b.usage_mode,r.agent_version_id
            FROM runtime.runs r
            JOIN catalog.agent_tool_bindings b ON (b.tenant_id,b.workspace_id,b.agent_version_id)=
                (r.tenant_id,r.workspace_id,r.agent_version_id)
            JOIN catalog.tool_versions v ON (v.tenant_id,v.workspace_id,v.id)=
                (b.tenant_id,b.workspace_id,b.tool_version_id)
            JOIN catalog.tools t ON (t.tenant_id,t.workspace_id,t.id)=(v.tenant_id,v.workspace_id,v.tool_id)
            JOIN catalog.tool_grants g ON (g.tenant_id,g.workspace_id,g.tool_id)=(t.tenant_id,t.workspace_id,t.id)
            WHERE r.id=:run AND r.tenant_id=:tenant AND r.workspace_id=:workspace AND r.initiated_by=:actor
            AND v.id=:version AND v.sha256=:digest AND g.id=:grant_id AND g.principal_kind='role'
            AND g.principal_key=:role AND g.allowed_operation='invoke' FOR SHARE OF t,g
        """),
                    {
                        "run": UUID(grant.run_id),
                        "tenant": UUID(grant.tenant_id),
                        "workspace": UUID(grant.workspace_id),
                        "actor": UUID(grant.user_id),
                        "version": version_id,
                        "digest": pin[3],
                        "grant_id": UUID(pin[1]),
                        "role": pin[2],
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
        if not record:
            raise ToolPolicyDeniedError("Binding authority changed")
        return record, pin

    @staticmethod
    def _identity(
        row: RowMapping,
        spec: dict[str, Any],
        target: dict[str, Any],
        grant: ExecutionGrant,
        version: UUID,
        grant_id: str,
        arguments: dict[str, Any],
        step: str,
        policy: int,
        role: str | None,
    ) -> dict[str, str]:
        return invocation_identity(
            spec,
            target,
            {
                "tenantId": grant.tenant_id,
                "workspaceId": grant.workspace_id,
                "userId": grant.user_id,
                "grantId": grant_id,
                "runId": grant.run_id,
                "stepKey": step,
                "agentVersionId": str(row["agent_version_id"]),
                "toolVersionId": str(version),
                "risk": row["risk"],
                "usageMode": row["usage_mode"],
                "policyRevision": policy,
                "arguments": arguments,
            },
            role,
        )

    @asynccontextmanager
    async def _scope(
        self,
        scope: dict[str, UUID],
        actor: UUID | None = None,
    ) -> AsyncIterator[AsyncSession]:
        async with self._sessions() as session, session.begin():
            await set_rls_context(
                session,
                tenant_id=str(scope["tenant"]),
                workspace_id=str(scope["workspace"]),
                user_id=str(actor) if actor is not None else None,
            )
            yield session

    @staticmethod
    def _fence(row: RowMapping, lease: LeaseIdentity, now: datetime) -> bool:
        return is_lease_fence_valid(
            dict(row),
            worker_id=lease.leased_by,
            lease_token=UUID(lease.lease_token),
            attempt=lease.attempt,
            db_now=now,
        )

    async def _grant(
        self,
        config: _Config,
        lease: LeaseIdentity,
        scope: dict[str, UUID],
        *, allow_waiting: bool = False,
    ) -> ExecutionGrant:
        # Prove the claim before reading a grant or looking up the registry.
        async with self._scope(scope) as session:
            row = (
                (
                    await session.execute(
                        text("""
                SELECT r.initiated_by,r.execution_authority_key_id,r.execution_authority_ciphertext,
                       r.authority_expires_at,j.status,j.attempt,j.leased_by,j.lease_token,j.leased_until
                FROM runtime.runs r JOIN runtime.jobs j
                  ON (j.tenant_id,j.workspace_id,j.run_id)=(r.tenant_id,r.workspace_id,r.id)
                WHERE r.tenant_id=:tenant AND r.workspace_id=:workspace AND r.id=:run
                  AND j.id=:job AND j.job_type='run'
                  AND (r.status='running' OR (:waiting AND r.status='waiting_approval'))
                  AND r.tool_profile_revision=:profile
            """),
                        {**scope, "job": UUID(lease.job_id), "profile": PROFILE, "waiting": allow_waiting},
                    )
                )
                .mappings()
                .one_or_none()
            )
            now = await clock(session)
            if (
                row is None
                or not self._fence(row, lease, now)
                or row["authority_expires_at"] is None
                or now >= row["authority_expires_at"]
                or row["execution_authority_ciphertext"] is None
            ):
                raise ToolPolicyDeniedError("Tool execution authority unavailable")
        try:
            key = config.keys.resolve(
                service="agent-runtime",
                tenant_id=scope["tenant"],
                workspace_id=scope["workspace"],
                purpose="runtime_execution",
                key_id=row["execution_authority_key_id"],
            )
            grant = decrypt_execution_grant(
                row["execution_authority_ciphertext"],
                key,
                tenant_id=lease.tenant_id,
                workspace_id=lease.workspace_id,
                run_id=str(scope["run"]),
            )
            if (UUID(grant.user_id), datetime.fromisoformat(grant.authority_expires_at)) != (
                row["initiated_by"],
                row["authority_expires_at"],
            ) or len(grant.tool_pins) != 1:
                raise ValueError
            if not all(
                _scope_matches(frozenset(grant.original_scopes), permission)
                for permission in ("run:start", "tool:invoke")
            ):
                raise ValueError
        except (LookupError, ExecutionGrantError, ValueError):
            raise ToolPolicyDeniedError("Tool execution authority invalid") from None
        return grant

    @staticmethod
    def _trace(stage: int, scope: dict[str, UUID]) -> None:
        logger.info("tool_gateway_step", extra={"gateway_step": stage, "run_id": str(scope["run"])})

    @asynccontextmanager
    async def _authorize(
        self,
        config: _Config,
        lease: LeaseIdentity,
        scope: dict[str, UUID],
        grant: ExecutionGrant,
        intent: dict[str, Any],
        approval: UUID | None,
        *,
        trace: bool = False,
        allow_waiting: bool = False,
    ) -> AsyncIterator[_Authorized]:
        actor = UUID(grant.user_id)
        try:
            parent = await config.parents.verify(
                SessionBinding(
                    grant.parent_session_id,
                    actor,
                    grant.issuer,
                    grant.subject,
                    grant.parent_rotation_version,
                )
            )
        except (IngestAuthorityDenied, SessionAuthorityUnavailable):
            raise ToolPolicyDeniedError("Tool parent authority unavailable") from None
        version = UUID(grant.tool_pins[0][0])
        async with self._scope(scope, actor) as session:
            approver = None
            if approval is not None:
                approver = (
                    await session.execute(
                        text("""
                    SELECT decided_by FROM runtime.approval_requests
                    WHERE tenant_id=:tenant AND workspace_id=:workspace AND run_id=:run AND id=:approval
                """),
                        {**scope, "approval": approval},
                    )
                ).scalar_one_or_none()
            try:
                members = await lock_memberships(
                    session, scope, [actor] if approver is None else [actor, approver]
                )
            except ApprovalConflict:
                raise ToolPolicyDeniedError("Tool workspace authority unavailable") from None
            if members.get(actor) != grant.tool_pins[0][2]:
                raise ToolPolicyDeniedError("Tool membership has changed")
            if trace:
                self._trace(1, scope)
            record, pin = await self._registry_record(session, grant, version)
            draft = record["kind"] == "http"
            if record["kind"] not in ("builtin", "http"):
                raise ToolPolicyDeniedError("Unsupported Tool connector")
            target = await self._synthetic_target(session, config, scope) if draft else BUILTIN_TARGET
            try:
                spec = check_version(dict(record), target)
            except (ValueError, TypeError, KeyError):
                raise ToolPolicyDeniedError("Pinned tool target or schema changed") from None
            if trace:
                self._trace(2, scope)
            try:
                validate_intent(intent, spec)
                expected = {"itemCode": "DEMO-01", "quantity": 2} if draft else {"itemCode": "DEMO-01"}
                if intent["arguments"] != expected:
                    raise ValueError
            except (ValueError, TypeError, KeyError, RecursionError):
                raise ToolSchemaValidationError("Invalid tool arguments") from None
            if trace:
                self._trace(3, scope)
            role = required_approver(record["risk"], record["usage_mode"])
            if draft:
                if spec["toolKey"] != "create_test_draft" or spec["risk"] != "write" or role != "operator":
                    raise ToolPolicyDeniedError("Synthetic draft requires operator approval")
            elif (
                spec["toolKey"] != BUILTIN_TARGET["builtinKey"]
                or spec["risk"] != "read"
                or record["usage_mode"] not in ("allowed", "requires_approval")
                or (scope["tenant"], scope["workspace"]) not in config.stock
            ):
                raise ToolPolicyDeniedError("Tool policy denied this action")
            if trace:
                self._trace(4, scope)
            hashes = self._identity(
                record,
                spec,
                target,
                grant,
                version,
                pin[1],
                intent["arguments"],
                STEP_KEY,
                POLICY_REVISION,
                role,
            )
            if trace:
                self._trace(5, scope)
            try:
                run, job = await lock_run_job(session, scope)
                parent.require_fresh()
            except (ApprovalConflict, IngestAuthorityDenied, SessionAuthorityUnavailable):
                raise ToolPolicyDeniedError("Tool run authority unavailable") from None
            now = await clock(session)
            if (
                (run["status"] != "running" and not (allow_waiting and run["status"] == "waiting_approval"))
                or run["initiated_by"] != actor
                or job["id"] != UUID(lease.job_id)
                or not self._fence(job, lease, now)
                or run["authority_expires_at"] is None
                or now
                >= min(
                    processing_cutoff(run),
                    run["authority_expires_at"],
                    parent.idle_expires_at,
                    parent.absolute_expires_at,
                )
            ):
                raise ToolPolicyDeniedError("Tool execution fence or cutoff changed")
            values = {
                **scope,
                "version": version,
                "actor": actor,
                "grant": UUID(pin[1]),
                "key": hashes["operationKey"],
                "request": hashes["requestHash"],
                "action": hashes["actionHash"],
                "step": STEP_KEY,
                "approval": approval,
                "usage": record["usage_mode"],
                "target_digest": hashes["targetDigest"],
                "job": job["id"],
                "attempt": job["attempt"],
            }
            yield _Authorized(session, spec, values, role, members, run, job, parent)

    @staticmethod
    async def _check_clock(tool: _Authorized, lease: LeaseIdentity) -> None:
        now = await clock(tool.session)
        try:
            tool.parent.require_fresh()
        except (IngestAuthorityDenied, SessionAuthorityUnavailable):
            raise ToolPolicyDeniedError("Tool parent authority is stale") from None
        if now >= min(
            processing_cutoff(tool.run), tool.run["authority_expires_at"],
            tool.parent.idle_expires_at, tool.parent.absolute_expires_at,
        ) or not ToolDispatcher._fence(tool.job, lease, now):
            raise ToolPolicyDeniedError("Tool execution fence or cutoff changed")

    @staticmethod
    async def _require_approval(tool: _Authorized, *, after_send: bool = False) -> RowMapping | None:
        values, role = tool.values, tool.role
        approval_id = values["approval"]
        if role is None:
            if approval_id is not None:
                raise ToolApprovalRequiredError("Unexpected approval for this action")
            return None
        if approval_id is None or tool.job["approval_attempt_base"] is None:
            raise ToolApprovalRequiredError("Current action approval required")
        try:
            step = await lock_step(
                tool.session, values, STEP_KEY, tool.job["approval_attempt_base"]
            )
            approval = await lock_approval(tool.session, values, approval_id)
        except ApprovalConflict:
            raise ToolApprovalRequiredError("Current action approval required") from None
        decision = (
            (
                await tool.session.execute(
                    text("""
            SELECT actor_id,decision,expected_revision,decision_request_hash,decided_at
            FROM runtime.approval_decisions
            WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:decision
              AND approval_request_id=:approval
        """),
                    {**values, "decision": tool.job["resume_decision_id"]},
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            decision is None
            or step["status"] != "waiting"
            or approval["status"] != "approved"
            or (not after_send and approval["expires_at"] <= await clock(tool.session))
            or approval["step_key"] != STEP_KEY
            or approval["decided_by"] == values["actor"]
            or (not after_send and tool.members.get(approval["decided_by"]) != role)
            or approval["approver_role"] != role
            or approval["policy_revision"] != str(POLICY_REVISION)
            or approval["tool_version_id"] != values["version"]
            or approval["request_hash"] != values["request"]
            or approval["action_hash"] != values["action"]
            or (not after_send and (
                approval["checkpoint_head_id"] != tool.run["active_checkpoint_id"]
                or approval["checkpoint_revision"] != tool.run["checkpoint_revision"]
            ))
            or decision["actor_id"] != approval["decided_by"]
            or decision["decided_at"] != approval["decided_at"]
            or decision["decided_at"] != tool.run["approval_wait_ended_at"]
            or not tool.job["approval_attempt_base"] < tool.job["attempt"] <= min(tool.job["max_attempts"], 3) + 1
            or decision["decision"] != "approved"
            or decision["expected_revision"] is None
            or approval["revision"] != decision["expected_revision"] + 1
        ):
            raise ToolApprovalRequiredError("Current action approval required")
        decision_hash = digest(
            "approval-decision/v1",
            {
                "approvalId": str(approval_id),
                "actorId": str(decision["actor_id"]),
                "expectedRevision": decision["expected_revision"],
                "expectedActionHash": values["action"],
                "decision": "APPROVED",
                "noteDigest": None,
            },
        )
        if decision["decision_request_hash"] != decision_hash:
            raise ToolApprovalRequiredError("Current action approval required")

        return approval

    @asynccontextmanager
    async def locked_continuation(
        self, lease: LeaseIdentity, reader: ApprovalIntentReader,
    ) -> AsyncIterator[tuple[AsyncSession, RowMapping, UUID, dict[str, Any]]]:
        """Authorize a handoff from durable state before the state owner accepts it."""
        config = self._config
        if config is None or config.saver is None or lease.run_id is None or not config.enabled():
            raise ToolPolicyDeniedError("Tool continuation disabled")
        scope = {"tenant": UUID(lease.tenant_id), "workspace": UUID(lease.workspace_id), "run": UUID(lease.run_id)}
        grant = await self._grant(config, lease, scope, allow_waiting=True)
        async with self._scope(scope, UUID(grant.user_id)) as db:
            row = (await db.execute(text("""
                SELECT a.id,a.intent_ref,a.intent_sha256,a.request_hash
                FROM runtime.jobs j JOIN runtime.approval_decisions d
                  ON (d.tenant_id,d.workspace_id,d.id)=(j.tenant_id,j.workspace_id,j.resume_decision_id)
                JOIN runtime.approval_requests a
                  ON (a.tenant_id,a.workspace_id,a.id)=(d.tenant_id,d.workspace_id,d.approval_request_id)
                WHERE j.tenant_id=:tenant AND j.workspace_id=:workspace AND j.run_id=:run AND j.id=:job
                  AND a.run_id=j.run_id AND a.status='approved' AND d.decision='approved' AND a.step_key='tool'
            """), {**scope, "job": UUID(lease.job_id)})).mappings().one_or_none()
        if row is None:
            raise ToolApprovalRequiredError("Missing durable approval")
        approved = await reader.read(
            scope["tenant"], scope["workspace"], scope["run"], row["request_hash"],
            row["intent_ref"], row["intent_sha256"],
        )
        if approved.parent() != SessionBinding(
            grant.parent_session_id, UUID(grant.user_id), grant.issuer, grant.subject, grant.parent_rotation_version
        ) or (str(approved.tool_version_id), str(approved.grant_id), approved.initiator_role,
              approved.tool_digest) not in grant.tool_pins:
            raise ToolPolicyDeniedError("Handoff authority mismatch")
        key = "create_test_draft" if approved.target_alias == "synthetic-draft-v1" else "lookup_test_item"
        action = {"toolKey": key, "arguments": dict(approved.arguments)}
        async with self._authorize(
            config, lease, scope, grant, action, row["id"], allow_waiting=True,
        ) as tool:
            proof = await self._require_approval(tool)
            if (
                proof is None or proof["intent_ref"] != row["intent_ref"]
                or proof["intent_sha256"] != row["intent_sha256"]
                or tool.values["action"] != approved.action_hash
                or tool.values["request"] != approved.request_hash
                or approved.policy_revision != POLICY_REVISION or approved.required_role != tool.role
                or not config.enabled()
            ):
                raise ToolPolicyDeniedError("Handoff proof mismatch")
            await self._check_clock(tool, lease)
            yield tool.session, tool.run, row["id"], action

    async def _read_approved_head(
        self, config: _Config, lease: LeaseIdentity, scope: dict[str, UUID], grant: ExecutionGrant,
        approval: UUID,
    ) -> None:
        if config.saver is None:
            raise ToolApprovalRequiredError("Missing Tool checkpoint reader")
        # The state owner has committed running. Read only the active head under the new fence.
        saver = config.saver.bind_lease(lease)
        head = await saver.aget_tuple({"configurable": {"thread_id": build_thread_id(
            tenant_id=grant.tenant_id, workspace_id=grant.workspace_id, run_id=grant.run_id,
        ), "checkpoint_ns": ""}})
        if head is None or head.pending_writes:
            raise CheckpointCorruptError("Missing or incomplete Tool checkpoint")
        async with self._scope(scope, UUID(grant.user_id)) as db:
            pinned = (await db.execute(text("""
                SELECT a.checkpoint_head_id,a.tool_version_id,a.action_hash,a.request_hash
                FROM runtime.approval_requests a JOIN runtime.runs r
                  ON (r.tenant_id,r.workspace_id,r.id)=(a.tenant_id,a.workspace_id,a.run_id)
                WHERE a.tenant_id=:tenant AND a.workspace_id=:workspace AND a.run_id=:run AND a.id=:approval
                  AND a.status='approved' AND a.step_key='tool' AND r.status='running'
                  AND a.checkpoint_head_id=r.active_checkpoint_id AND a.checkpoint_revision=r.checkpoint_revision
            """), {**scope, "approval": approval})).mappings().one_or_none()
        if pinned is None or head.checkpoint["id"] != pinned["checkpoint_head_id"] or (
            head.checkpoint["channel_values"] != {"tool_approval": {
                "graph_revision": PROFILE, "step_key": STEP_KEY, "run_id": grant.run_id,
                "tool_version_id": str(pinned["tool_version_id"]), "action_hash": pinned["action_hash"],
                "request_hash": pinned["request_hash"],
            }}
        ):
            raise CheckpointCorruptError("Tool checkpoint does not bind the approved action")

    @staticmethod
    def _match(row: RowMapping, values: dict[str, Any]) -> None:
        fields = (
            ("run_id", "run"),
            ("tool_version_id", "version"),
            ("step_key", "step"),
            ("actor_id", "actor"),
            ("grant_id_snapshot", "grant"),
            ("request_hash", "request"),
            ("action_hash", "action"),
            ("owner_job_id", "job"),
            ("approval_request_id", "approval"),
        )
        if any(row[column] != values[field] for column, field in fields):
            raise ToolIdempotencyConflictError("Tool operation identity conflict")

    @staticmethod
    def _receipt_identity(values: dict[str, Any]) -> ToolReceiptIdentity:
        return ToolReceiptIdentity(
            values["tenant"],
            values["workspace"],
            values["run"],
            values["operation"],
            values["request"],
        )

    @staticmethod
    async def _audit(
        session: AsyncSession,
        values: dict[str, Any],
        outcome: AuditOutcome,
        reason: str | None = None,
    ) -> None:
        await write_audit_event(
            session,
            AuditEventWrite(
                tenant_id=values["tenant"],
                workspace_id=values["workspace"],
                actor_subject=str(values["actor"]),
                action="tool.invoke",
                resource_type="tool_operation" if "operation" in values else "run",
                resource_id=str(values.get("operation", values["run"])),
                outcome=outcome,
                reason_code=reason,
            ),
        )

    @staticmethod
    async def _event(
        config: _Config,
        session: AsyncSession,
        values: dict[str, Any],
        event_type: RunEventType,
    ) -> None:
        event = await RunEventRepository().append_run_event(
            session,
            tenant_id=str(values["tenant"]),
            workspace_id=str(values["workspace"]),
            run_id=str(values["run"]),
            event_type=event_type,
            data={
                "toolOperationId": str(values["operation"]),
                "toolVersionId": str(values["version"]),
            },
        )
        await config.outbox.publish_in_transaction(
            session,
            OUTBOX_RUN_EVENTS_TOPIC,
            f"{values['tenant']}:{values['workspace']}",
            event.to_wire_envelope(),
            aggregate_type="run",
            aggregate_id=values["run"],
            event_id=event.eventId,
            set_rls=False,
        )

    @staticmethod
    async def _require_read(tool: _Authorized, grant: ExecutionGrant, row: RowMapping) -> None:
        if not _scope_matches(frozenset(grant.original_scopes), "run:read"):
            raise ToolPolicyDeniedError("Tool receipt read denied")
        policy = await RunDataRepository().get_retention_policy(
            tool.session,
            tenant_id=grant.tenant_id,
            workspace_id=grant.workspace_id,
        )
        if not policy.legal_hold and await clock(tool.session) >= row["created_at"] + timedelta(
            days=policy.retention_days
        ):
            raise ToolPolicyDeniedError("Tool receipt expired")

    @staticmethod
    def _validate_output(spec: dict[str, Any], result: ToolResult) -> None:
        if not Draft202012Validator(spec["outputSchema"]).is_valid(result.output):
            raise ToolSchemaValidationError("Tool output schema rejected")
        fields = {"draftId"} if spec["kind"] == "http" else {"itemCode", "available"}
        if result.output is None or set(result.output) != fields:
            raise ToolSchemaValidationError("Tool output policy rejected")
        try:
            result.to_wire()
        except ValueError:
            raise ToolSchemaValidationError("Tool output policy rejected") from None

    async def execute(
        self,
        lease: LeaseIdentity | ToolInvocation,
        *,
        intent: dict[str, Any] | None = None,
        approval_id: UUID | None = None,
    ) -> ToolResult:
        config = self._config
        if config is None or not isinstance(lease, LeaseIdentity) or lease.run_id is None:
            raise ToolPolicyDeniedError("Fenced Tool execution is disabled or unavailable")
        try:
            scope = {
                "tenant": UUID(lease.tenant_id),
                "workspace": UUID(lease.workspace_id),
                "run": UUID(lease.run_id),
            }
            UUID(lease.job_id)
            UUID(lease.lease_token)
        except (ValueError, TypeError):
            raise ToolPolicyDeniedError("Invalid Tool lease identity") from None
        grant = await self._grant(config, lease, scope)
        try:
            # Snapshot the closed, primitive intent before asynchronous checks.
            if (
                type(intent) is not dict
                or len(intent) != 2
                or set(intent) != {"toolKey", "arguments"}
                or type(intent["toolKey"]) is not str
                or len(intent["toolKey"]) > 64
                or type(intent["arguments"]) is not dict
                or len(intent["arguments"]) > 32
                or any(type(key) is not str or len(key) > 64 for key in intent["arguments"])
                or any(
                    type(value) not in (str, int, bool)
                    or (type(value) is str and len(value) > 256)
                    or (type(value) is int and abs(value) > 2**53 - 1)
                    for value in intent["arguments"].values()
                )
            ):
                raise ToolSchemaValidationError("Invalid tool arguments")
            copied = {"toolKey": intent["toolKey"], "arguments": dict(intent["arguments"])}
            try:
                if len(canonicalize_json(copied)) > 16_384:
                    raise ValueError
            except (ValueError, UnicodeError):
                raise ToolSchemaValidationError("Invalid tool arguments") from None
            if approval_id is not None:
                await self._read_approved_head(config, lease, scope, grant, approval_id)
            return await self._run(config, scope, lease, grant, copied, approval_id)
        except (
            ToolPolicyDeniedError,
            ToolApprovalRequiredError,
            ToolIdempotencyConflictError,
            ToolSchemaValidationError,
        ) as exc:
            async with self._scope(scope, UUID(grant.user_id)) as session:
                await self._audit(
                    session, {**scope, "actor": UUID(grant.user_id)}, "denied", type(exc).__name__
                )
            raise

    @staticmethod
    async def _synthetic_target(
        session: AsyncSession, config: _Config, scope: dict[str, UUID],
    ) -> dict[str, str]:
        profile = config.drafts
        if profile is None or (profile.binding.tenant, profile.binding.workspace) != (
            scope["tenant"], scope["workspace"],
        ):
            raise ToolPolicyDeniedError("No scoped draft binding")
        target = profile.binding.target()
        approved = (await session.execute(text("""
            SELECT config FROM integration.connections
            WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:connection
              AND kind='http' AND status='active' FOR SHARE
        """), {**scope, "connection": profile.binding.connection})).scalar_one_or_none()
        if approved != {k: v for k, v in target.items() if k not in ("connectionId", "method", "path")}:
            raise ToolPolicyDeniedError("Synthetic connection changed")
        return target

    @staticmethod
    async def _query_permit(config: _Config, query: DraftQuery) -> QueryAuthority:
        profile = config.drafts
        if profile is None or (
            profile.binding.tenant, profile.binding.workspace, profile.binding.account,
            digest("tool-target/v1", profile.binding.target()),
        ) != (query.tenant, query.workspace, query.account, query.target_digest):
            raise ToolPolicyDeniedError("Unexpected reconciliation scope")
        permission = await profile.access.current(query)
        now = datetime.now(UTC)
        if (
            permission is None or permission.query != query or permission.allow_evidence_write is not True
            or not permission.valid_from <= now < permission.expires_at
        ):
            raise ToolPolicyDeniedError("Missing current query permission")
        return permission

    async def recover_draft(self, tenant: UUID, workspace: UUID, run: UUID) -> ToolResult | None:
        """One due GET per maintenance tick. Rebuild authority from the ledger, never from a job payload."""
        config = self._config
        if config is None or config.drafts is None:
            return None
        scope = {"tenant": tenant, "workspace": workspace, "run": run}
        async with self._scope(scope) as db:
            row = (await db.execute(text(f"""
                SELECT o.id,o.operation_key,o.request_hash,o.dispatch_token,o.reconciliation_revision,
                       v.execution_config->>'targetDigest' AS target_digest
                FROM runtime.tool_operations o JOIN runtime.runs r ON
                  (r.tenant_id,r.workspace_id,r.id)=(o.tenant_id,o.workspace_id,o.run_id)
                JOIN runtime.jobs j ON (j.tenant_id,j.workspace_id,j.id,j.run_id)=
                  (o.tenant_id,o.workspace_id,o.owner_job_id,o.run_id)
                JOIN catalog.tool_versions v ON (v.tenant_id,v.workspace_id,v.id)=
                  (o.tenant_id,o.workspace_id,o.tool_version_id)
                WHERE o.tenant_id=:tenant AND o.workspace_id=:workspace AND o.run_id=:run
                  AND r.tool_profile_revision=:profile AND o.step_key='tool' AND o.approval_request_id IS NOT NULL
                  AND o.status IN ('executing','unknown') AND o.reconciliation_attempts<3
                  AND (o.status='unknown' OR j.status<>'leased' OR j.leased_until<=clock_timestamp()
                       OR r.status IN ('cancelled','timed_out','failed'))
                  AND (r.status IN ('cancelled','timed_out','failed') OR
                       (r.status='running' AND ({EFFECTIVE_EXECUTION_DEADLINE})>clock_timestamp()))
                  AND (o.reconciliation_attempts=0 OR o.last_attempt_at +
                       make_interval(secs=>10 + power(2,o.reconciliation_attempts) + random())<=clock_timestamp())
            """), {**scope, "profile": PROFILE})).mappings().one_or_none()
        if row is None:
            return None
        query = DraftQuery(tenant, workspace, run, row["id"], config.drafts.binding.account,
                           row["target_digest"], row["operation_key"], row["request_hash"],
                           row["dispatch_token"], row["reconciliation_revision"])
        try:
            return await self.reconcile_draft(query)
        except (ToolPolicyDeniedError, IngestAuthorityDenied, SessionAuthorityUnavailable, ApprovalConflict):
            logger.warning("Draft needs operator reconciliation", extra={"run_id": str(run)})
            return None

    async def reconcile_draft(self, query: DraftQuery) -> ToolResult:
        """Operator-only GET. Never uses a creator lease for a remote read or a second write."""
        config = self._config
        if config is None or config.drafts is None:
            raise ToolPolicyDeniedError("Draft reconciliation unavailable")
        profile = config.drafts
        authority = await self._query_permit(config, query)
        actor = authority.session.user_id
        scope = {"tenant": query.tenant, "workspace": query.workspace, "run": query.run}
        args = {
            **scope, "operation": query.operation, "request": query.request_hash,
            "key": query.operation_key, "token": query.dispatch_token, "revision": query.revision,
            "actor": actor,
        }

        @asynccontextmanager
        async def locked(revision: int) -> AsyncIterator[tuple[AsyncSession, RowMapping, datetime]]:
            fresh = await self._query_permit(config, query)
            if fresh != authority:
                raise ToolPolicyDeniedError("Reconciliation identity changed")
            parent = await config.parents.verify(fresh.session)
            async with self._scope(scope, actor) as db:
                roles = await lock_memberships(db, scope, [actor])
                if roles.get(actor) != "operator":
                    raise ToolPolicyDeniedError("Reconciliation role unavailable")
                pinned = await self._synthetic_target(db, config, scope)
                run, job = await lock_run_job(db, scope)
                row = (await db.execute(text("""
                    SELECT o.*,v.execution_config,v.output_schema
                    FROM runtime.tool_operations o JOIN catalog.tool_versions v
                      ON (v.tenant_id,v.workspace_id,v.id)=(o.tenant_id,o.workspace_id,o.tool_version_id)
                    JOIN runtime.approval_requests a
                      ON (a.tenant_id,a.workspace_id,a.run_id,a.id)=
                         (o.tenant_id,o.workspace_id,o.run_id,o.approval_request_id)
                    JOIN runtime.approval_decisions d
                      ON (d.tenant_id,d.workspace_id,d.approval_request_id)=(a.tenant_id,a.workspace_id,a.id)
                    WHERE o.tenant_id=:tenant AND o.workspace_id=:workspace AND o.run_id=:run AND o.id=:operation
                      AND o.operation_key=:key AND o.request_hash=:request AND o.dispatch_token=:token
                      AND o.reconciliation_revision=:revision AND o.status IN ('executing','unknown')
                      AND o.step_key='tool' AND o.actor_id<>:actor AND o.owner_job_id=:job
                      AND a.action_hash=o.action_hash AND a.request_hash=o.request_hash
                      AND a.tool_version_id=o.tool_version_id AND a.status='approved'
                      AND d.decision='approved' AND d.actor_id=a.decided_by
                      AND d.expected_revision=a.revision-1 AND d.decided_at=a.decided_at
                      AND d.actor_id<>o.actor_id AND d.decision_request_hash IS NOT NULL
                    FOR UPDATE OF o
                """), {**args, "revision": revision, "job": job["id"]})).mappings().one_or_none()
                parent.require_fresh()
                now = await clock(db)
                if (
                    row is None or row["execution_config"]["target"] != pinned
                    or row["execution_config"]["targetDigest"] != query.target_digest
                    or not fresh.valid_from <= now < min(
                        fresh.expires_at, parent.idle_expires_at, parent.absolute_expires_at,
                    )
                    or (row["status"] == "executing" and run["status"] == "running"
                        and job["status"] == "leased" and job["attempt"] == row["owner_attempt"]
                        and job["leased_until"] > now)
                ):
                    raise ToolPolicyDeniedError("Unverified or live draft owner")
                cutoff = min(fresh.expires_at, parent.idle_expires_at, parent.absolute_expires_at)
                if run["status"] == "running":
                    cutoff = min(cutoff, processing_cutoff(run))
                    if now >= cutoff:
                        raise ToolPolicyDeniedError("Draft query deadline reached")
                yield db, row, cutoff

        async with locked(query.revision) as (session, row, _):
            if row["reconciliation_attempts"] >= 3:
                raise ToolPolicyDeniedError("Reconciliation limit reached")
            claimed = (await session.execute(text("""
                UPDATE runtime.tool_operations SET status='unknown',
                    reconciliation_revision=reconciliation_revision+1,
                    reconciliation_attempts=reconciliation_attempts+1,last_attempt_at=clock_timestamp()
                WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:operation
                  AND dispatch_token=:token AND request_hash=:request AND status=:prior
                  AND reconciliation_revision=:revision AND reconciliation_attempts<3
                RETURNING reconciliation_revision
            """), {**args, "prior": row["status"]})).scalar_one()
            await self._audit(session, args, "allowed", "draft_query_started")

        try:
            request = await prepare_draft(
                profile.binding, profile.secrets, key=query.operation_key,
                request_hash=query.request_hash, lookup=True,
            )
            # DNS and TLS setup can outlast the permit. Check the persisted
            # claim, session and operator again after preparation, before I/O.
            async with locked(claimed) as (session, current, permit_cutoff):
                if current["status"] != "unknown":
                    raise ToolAmbiguousOutcomeError("Draft query ownership changed")
                send_before = monotonic() + (permit_cutoff - await clock(session)).total_seconds()
            remaining = send_before - monotonic()
            if remaining <= 0:
                raise ToolPolicyDeniedError("Draft query permission expired")
            output = await request.send(min(5.0, remaining), send_before=send_before)
        except (DraftUnconfirmed, DraftDenied):
            return ToolResult(query.operation, "unknown", True)
        result = ToolResult(query.operation, "succeeded", True, output)
        self._validate_output({"kind": "http", "outputSchema": row["output_schema"]}, result)
        receipt = await config.receipts.stage(self._receipt_identity(args), output)
        async with locked(claimed) as (session, current, _):
            if current["status"] != "unknown":
                raise ToolAmbiguousOutcomeError("Draft state changed")
            updated = await session.execute(text("""
                UPDATE runtime.tool_operations SET status='succeeded',result_ref=:ref,
                    result_sha256=:sha,result_size_bytes=:size,reconciliation_ref=:evidence,
                    reconciliation_revision=reconciliation_revision+1
                WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:operation
                  AND request_hash=:request AND dispatch_token=:token AND status='unknown'
                  AND reconciliation_revision=:revision RETURNING id
            """), {**args, "revision": claimed, "ref": receipt.ref, "sha": receipt.sha256,
                   "size": receipt.size_bytes, "evidence": "query:v1:" + receipt.sha256})
            if updated.scalar_one_or_none() != query.operation:
                raise ToolAmbiguousOutcomeError("Lost draft receipt ownership")
            await self._audit(session, args, "succeeded", "draft_query_verified")
        return result

    async def _run(
        self,
        config: _Config,
        scope: dict[str, UUID],
        lease: LeaseIdentity,
        grant: ExecutionGrant,
        intent: dict[str, Any],
        approval: UUID | None,
    ) -> ToolResult:
        async with self._authorize(
            config, lease, scope, grant, intent, approval, trace=True
        ) as tool:
            values = tool.values
            prior = await lock_operation(tool.session, values, lock=False)
            if prior is not None:
                self._match(prior, values)
            if prior is not None and prior["status"] != "reserved":
                if prior["status"] == "executing":
                    raise ToolAmbiguousOutcomeError("Dispatch already claimed, never resend")
                await self._require_read(tool, grant, prior)
                operation = prior["id"]
            else:
                if not config.enabled():
                    raise ToolPolicyDeniedError("Tool dispatch disabled")
                await self._require_approval(tool)
                self._trace(6, scope)
                if prior is not None:
                    locked = await lock_operation(tool.session, values)
                    if locked != prior:
                        raise ToolIdempotencyConflictError("Tool reservation changed")
                await self._check_clock(tool, lease)
                if prior is None:
                    operation = await reserve_operation(tool.session, values)
                    if operation is None:
                        raise ToolIdempotencyConflictError("Tool reservation already exists")
                else:
                    operation = prior["id"]
                    if prior["approval_request_id"] != approval:
                        raise ToolIdempotencyConflictError("Tool reservation proof conflict")
                    if prior["owner_attempt"] != lease.attempt and not await reclaim_reservation(
                        tool.session, {**values, "operation": operation}, prior["owner_attempt"]
                    ):
                        raise ToolIdempotencyConflictError("Tool reservation owner changed")
                self._trace(7, scope)

        values = {**values, "operation": operation}
        if prior is not None and prior["status"] != "reserved":
            return await self._replay(config, scope, lease, grant, intent, approval, prior, values)

        profile = config.drafts if tool.spec["kind"] == "http" else None
        if profile is not None:
            if (
                profile.qualified_until is None
                or not datetime.now(UTC) < profile.qualified_until <= datetime.now(UTC) + timedelta(hours=1)
            ):
                raise ToolPolicyDeniedError("Read-only reconciliation qualification required")
            try:
                prepared = await prepare_draft(
                    profile.binding, profile.secrets, key=values["key"],
                    request_hash=values["request"], lookup=False,
                )
            except DraftDenied:
                raise ToolPolicyDeniedError("Draft destination unavailable") from None

        token = uuid4()
        async with self._authorize(config, lease, scope, grant, intent, approval) as tool:
            await self._require_approval(tool)
            await lock_operation(tool.session, values)
            await self._check_clock(tool, lease)
            if not config.enabled():
                raise ToolPolicyDeniedError("Tool dispatch disabled")
            if not await start_operation(tool.session, values, token):
                raise ToolIdempotencyConflictError("Tool dispatch is already claimed")
            await tool.session.execute(text("""
                INSERT INTO runtime.run_steps (tenant_id,workspace_id,run_id,step_key,attempt,status,started_at)
                VALUES (:tenant,:workspace,:run,:step,:attempt,'running',clock_timestamp())
            """), values)
            await self._event(config, tool.session, values, RunEventType.RUN_TOOL_CALL_REQUESTED)

        async with self._authorize(config, lease, scope, grant, intent, approval) as tool:
            proof = await self._require_approval(tool)
            current = await lock_operation(tool.session, values)
            if (
                current is None
                or current["status"] != "executing"
                or current["dispatch_token"] != token
            ):
                raise ToolAmbiguousOutcomeError("Tool dispatch ownership changed")
            await self._check_clock(tool, lease)
            if profile is not None:
                if proof is None or profile.qualified_until is None:
                    raise ToolApprovalRequiredError("Missing draft send authority")
                cutoff = min(
                    processing_cutoff(tool.run), tool.run["authority_expires_at"],
                    tool.parent.idle_expires_at, tool.parent.absolute_expires_at,
                    tool.job["leased_until"], profile.qualified_until,
                )
                # Account for the DB round trip and transaction release. Expiry
                # gates the start of the POST, not its response or readback.
                anchor = monotonic()
                now = await clock(tool.session)
                send_before = anchor + (min(cutoff, proof["expires_at"]) - now).total_seconds()
                finish_before = anchor + (cutoff - now).total_seconds()
        if not config.enabled():
            raise ToolPolicyDeniedError("Tool dispatch disabled")
        self._trace(8, scope)
        try:
            if profile is not None:
                timeout = min(tool.spec["executionConfig"]["timeoutMs"] / 1000, finish_before - monotonic())
                if timeout <= 0 or monotonic() >= send_before:
                    raise DraftDenied("Operation cutoff reached")
                output = await prepared.send(timeout, send_before=send_before)
            else:
                output = self._lookup(config, scope)
            result = ToolResult(operation, "succeeded", False, output)
            self._validate_output(tool.spec, result)
        except (DraftDenied, DraftUnconfirmed, ToolSchemaValidationError) as exc:
            # Classify the adapter response (including a missing ACK) before
            # committing unknown. The independent GET has its own audit trail.
            self._trace(9, scope)
            await self._finish(config, scope, lease, grant, intent, approval, values, token, None)
            if profile is None:
                raise
            unresolved = ToolResult(operation, "unknown", False)
            if isinstance(exc, DraftDenied):
                self._trace(12, scope)
                return unresolved
            # The write transaction has committed unknown. Only independent query
            # authority can claim a GET for this exact dispatch, never another POST.
            query = DraftQuery(
                tenant=scope["tenant"], workspace=scope["workspace"], run=scope["run"],
                operation=operation, account=profile.binding.account,
                target_digest=digest("tool-target/v1", profile.binding.target()),
                operation_key=values["key"], request_hash=values["request"],
                dispatch_token=token, revision=current["reconciliation_revision"],
            )
            try:
                recovered = await self.reconcile_draft(query)
            except (ToolPolicyDeniedError, IngestAuthorityDenied, SessionAuthorityUnavailable, ApprovalConflict):
                self._trace(12, scope)
                return unresolved
            if recovered.status != "succeeded":
                self._trace(12, scope)
                return unresolved
            # Operator evidence is not a grant to disclose the result to the caller.
            async with self._authorize(config, lease, scope, grant, intent, approval) as reader:
                receipt_row = await lock_operation(reader.session, values)
                if (
                    receipt_row is None or receipt_row["id"] != operation
                    or receipt_row["dispatch_token"] != token or receipt_row["status"] != "succeeded"
                ):
                    raise ToolAmbiguousOutcomeError("Reconciled receipt changed")
                self._match(receipt_row, values)
                await self._require_read(reader, grant, receipt_row)
            recovered = await self._replay(config, scope, lease, grant, intent, approval, receipt_row, values)
            self._trace(12, scope)
            return recovered
        self._trace(9, scope)
        assert result.output is not None
        staged = await config.receipts.stage(self._receipt_identity(values), result.output)
        await self._finish(config, scope, lease, grant, intent, approval, values, token, staged)
        self._trace(12, scope)
        return result

    @staticmethod
    def _lookup(config: _Config, scope: dict[str, UUID]) -> dict[str, Any]:
        return {
            "itemCode": "DEMO-01",
            "available": config.stock[(scope["tenant"], scope["workspace"])],
        }

    async def _finish(
        self,
        config: _Config,
        scope: dict[str, UUID],
        lease: LeaseIdentity,
        grant: ExecutionGrant,
        intent: dict[str, Any],
        approval: UUID | None,
        values: dict[str, Any],
        token: UUID,
        staged: ToolReceipt | None,
    ) -> None:
        async with self._authorize(config, lease, scope, grant, intent, approval) as tool:
            await self._require_approval(tool, after_send=True)
            await lock_operation(tool.session, values)
            await self._check_clock(tool, lease)
            if not await finish_operation(
                tool.session,
                values,
                token,
                "succeeded" if staged else ("unknown" if tool.spec["kind"] == "http" else "failed"),
                staged,
            ):
                raise ToolAmbiguousOutcomeError("Tool receipt ownership changed")
            await self._audit(
                tool.session, values, "succeeded" if staged else "failed",
                "draft_unconfirmed" if staged is None and tool.spec["kind"] == "http" else None,
            )
            if staged is not None:
                await self._event(
                    config, tool.session, values, RunEventType.RUN_TOOL_CALL_COMPLETED
                )
        self._trace(10, scope)
        self._trace(11, scope)

    async def _replay(
        self,
        config: _Config,
        scope: dict[str, UUID],
        lease: LeaseIdentity,
        grant: ExecutionGrant,
        intent: dict[str, Any],
        approval: UUID | None,
        prior: RowMapping,
        values: dict[str, Any],
    ) -> ToolResult:
        status = prior["status"]
        operation = prior["id"]
        if status in ("failed", "unknown"):
            return ToolResult(operation, status, True)
        receipt = await self._read_receipt(config, scope, lease, grant, intent, approval, prior, values)
        return ToolResult(operation, "succeeded", True, receipt.output)

    @property
    def dispatch_enabled(self) -> bool:
        return self._config is not None and self._config.enabled()

    async def fixed_plan(
        self, lease: LeaseIdentity, *, trace: bool = False,
    ) -> tuple[ExecutionGrant, dict[str, Any], ApprovalIntent | None]:
        """Resolve one server-owned action from the sole sealed Tool pin."""
        config = self._config
        if config is None or lease.run_id is None:
            raise ToolPolicyDeniedError("Missing Tool profile")
        scope = {"tenant": UUID(lease.tenant_id), "workspace": UUID(lease.workspace_id), "run": UUID(lease.run_id)}
        grant = await self._grant(config, lease, scope)
        version, grant_id, role, tool_digest = grant.tool_pins[0]
        async with self._scope(scope, UUID(grant.user_id)) as db:
            record, _ = await self._registry_record(db, grant, UUID(version))
        draft = record["kind"] == "http"
        action = {
            "toolKey": record["tool_key"],
            "arguments": {"itemCode": "DEMO-01", "quantity": 2} if draft else {"itemCode": "DEMO-01"},
        }
        async with self._authorize(config, lease, scope, grant, action, None, trace=trace) as tool:
            if tool.role is None:
                return grant, action, None
            values = tool.values
            return grant, action, ApprovalIntent(
                initiator_id=UUID(grant.user_id), initiator_role=role, grant_id=UUID(grant_id),
                tool_version_id=UUID(version), tool_digest=tool_digest, target_digest=values["target_digest"],
                target_alias="synthetic-draft-v1" if draft else "lookup_test_item",
                risk=tool.spec["risk"], required_role=tool.role, usage_mode=values["usage"],
                policy_revision=POLICY_REVISION, arguments=action["arguments"], request_hash=values["request"],
                action_hash=values["action"], parent_session_id=UUID(grant.parent_session_id),
                parent_rotation_version=grant.parent_rotation_version, issuer=grant.issuer, subject=grant.subject,
            )

    async def verified_tool_receipt(self, lease: LeaseIdentity) -> VerifiedToolReceipt:
        """Read the fixed-plan receipt for finalization without reserving or executing."""
        config = self._config
        if config is None or lease.run_id is None:
            raise ToolPolicyDeniedError("Tool receipt read unavailable")
        scope = {
            "tenant": UUID(lease.tenant_id), "workspace": UUID(lease.workspace_id),
            "run": UUID(lease.run_id),
        }
        grant, intent, required = await self.fixed_plan(lease)
        approval = None
        if required is not None:
            async with self._scope(scope, UUID(grant.user_id)) as db:
                approval = (await db.execute(text("""
                    SELECT approval_request_id FROM runtime.tool_operations
                    WHERE tenant_id=:tenant AND workspace_id=:workspace AND run_id=:run
                      AND owner_job_id=:job AND step_key='tool' AND status='succeeded'
                """), {**scope, "job": UUID(lease.job_id)})).scalar_one_or_none()
        async with self._authorize(config, lease, scope, grant, intent, approval) as tool:
            proof = await self._require_approval(tool, after_send=True)
            values = tool.values
            prior = await lock_operation(tool.session, values, lock=False)
            if prior is None or prior["status"] != "succeeded":
                raise ToolAmbiguousOutcomeError("Tool receipt is unresolved")
            self._match(prior, values)
            await self._require_read(tool, grant, prior)
        values = {**values, "operation": prior["id"]}
        return await self._read_receipt(config, scope, lease, grant, intent, approval, prior, values,
                                        parent_id=proof["checkpoint_head_id"] if proof is not None else None)

    async def _read_receipt(
        self, config: _Config, scope: dict[str, UUID], lease: LeaseIdentity, grant: ExecutionGrant,
        intent: dict[str, Any], approval: UUID | None, prior: RowMapping, values: dict[str, Any],
        *, parent_id: str | None = None,
    ) -> VerifiedToolReceipt:
        if prior["status"] != "succeeded" or prior["result_ref"] is None:
            raise ToolAmbiguousOutcomeError("Tool receipt is unresolved")
        pointer = ToolReceipt(prior["result_ref"], prior["result_sha256"], prior["result_size_bytes"])
        output = await config.receipts.read(self._receipt_identity(values), pointer)
        async with self._authorize(config, lease, scope, grant, intent, approval) as tool:
            current = await lock_operation(tool.session, values)
            if current != prior:
                raise ToolAmbiguousOutcomeError("Tool receipt changed before replay")
            await self._require_read(tool, grant, prior)
            await self._check_clock(tool, lease)
            self._validate_output(tool.spec, ToolResult(prior["id"], "succeeded", True, output))
            # Only the fenced owner publishes an effect recovered by the GET writer.
            if prior["reconciliation_revision"] and not (await tool.session.execute(text("""
                SELECT EXISTS(SELECT 1 FROM runtime.run_events WHERE tenant_id=:tenant
                    AND workspace_id=:workspace AND run_id=:run AND event_type='run.tool_call_completed'
                    AND redacted_payload->>'toolOperationId'=CAST(:operation AS text))
            """), {**values, "operation": str(prior["id"])})).scalar_one():
                await self._event(config, tool.session, values, RunEventType.RUN_TOOL_CALL_COMPLETED)
        return VerifiedToolReceipt(
            prior["id"], prior["actor_id"], prior["grant_id_snapshot"], prior["tool_version_id"],
            prior["request_hash"], pointer, output, approval, parent_id,
        )
