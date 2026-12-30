"""Transactional state ownership for 10-B. The caller owns scope and commit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from agent_contracts.tool_identity import check_version, invocation_identity
from agent_contracts.tool_spec import validate_intent
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from platform_common.approval_intent import ApprovalIntent
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.governance_audit import AuditEventWrite, write_audit_event
from platform_common.run_event_append import persist_run_event

PROFILE = "tool_action_v1"
POLICY_REVISION = 1
WAIT_SECONDS = 3600


class ApprovalConflict(RuntimeError):
    """A durable approval identity or transition no longer matches."""


def required_approver(risk: str, usage: str) -> str | None:
    if risk == "high_impact":
        return "owner"
    if risk == "write" or (risk == "read" and usage == "requires_approval"):
        return "operator"
    return None


def utc_wire(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def processing_cutoff(run: RowMapping) -> datetime:
    started = run["started_at"]
    budget = timedelta(seconds=run["active_budget_seconds"])
    extra = timedelta()
    if run["approval_wait_ended_at"] is not None:
        extra = run["approval_wait_ended_at"] - run["approval_wait_started_at"]
    return min(run["execution_deadline_at"], started + budget + extra)


async def clock(session: AsyncSession) -> datetime:
    return (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()


async def lock_memberships(
    session: AsyncSession, scope: dict[str, UUID], users: list[UUID],
) -> dict[UUID, str]:
    for table, condition in (
        ("iam.tenants", "id=:tenant"),
        ("iam.workspaces", "tenant_id=:tenant AND id=:workspace"),
    ):
        active = (await session.execute(
            text(f"SELECT status FROM {table} WHERE {condition} FOR SHARE"), scope
        )).scalar_one_or_none()
        if active != "active":
            raise ApprovalConflict("Approval scope inactive")
    rows = (await session.execute(text("""
        SELECT user_id,role FROM iam.memberships WHERE tenant_id=:tenant AND workspace_id=:workspace
          AND user_id=ANY(CAST(:users AS uuid[])) AND status='active' ORDER BY user_id FOR SHARE
    """), {**scope, "users": users})).all()
    return dict(rows)


async def verify_current_intent(
    session: AsyncSession, scope: dict[str, UUID], intent: ApprovalIntent, step_key: str,
) -> None:
    """Validate the original grant, sealed version, arguments and pinned target before run locks."""
    record = (await session.execute(text("""
        SELECT t.tool_key,t.kind,v.version,v.input_schema,v.output_schema,v.execution_config,
               v.risk,v.sha256,b.usage_mode,r.agent_version_id
        FROM runtime.runs r
        JOIN catalog.agent_versions av ON (av.tenant_id,av.workspace_id,av.id)=
            (r.tenant_id,r.workspace_id,r.agent_version_id)
        JOIN catalog.agent_tool_bindings b ON (b.tenant_id,b.workspace_id,b.agent_version_id)=
            (r.tenant_id,r.workspace_id,r.agent_version_id)
        JOIN catalog.tool_versions v ON (v.tenant_id,v.workspace_id,v.id)=
            (b.tenant_id,b.workspace_id,b.tool_version_id)
        JOIN catalog.tools t ON (t.tenant_id,t.workspace_id,t.id)=(v.tenant_id,v.workspace_id,v.tool_id)
        JOIN catalog.tool_grants g ON (g.tenant_id,g.workspace_id,g.tool_id)=(t.tenant_id,t.workspace_id,t.id)
        WHERE r.tenant_id=:tenant AND r.workspace_id=:workspace AND r.id=:run
           AND r.initiated_by=:initiator AND av.bindings_sealed_at IS NOT NULL AND v.id=:version
           AND v.sha256=:tool_digest AND g.id=:grant AND g.principal_kind='role'
           AND g.principal_key=:role AND g.allowed_operation='invoke'
        FOR SHARE OF t,g
    """), {**scope, "initiator": intent.initiator_id, "version": intent.tool_version_id,
           "tool_digest": intent.tool_digest, "grant": intent.grant_id,
           "role": intent.initiator_role})).mappings().one_or_none()
    if record is None or intent.policy_revision != POLICY_REVISION:
        raise ApprovalConflict("Tool authority changed")
    try:
        target = dict(record["execution_config"]["target"])
        if target["environment"] != "test":
            raise ValueError
        spec = check_version(dict(record), target)
        if spec["risk"] != intent.risk or record["usage_mode"] != intent.usage_mode:
            raise ValueError
        validate_intent({"toolKey": spec["toolKey"], "arguments": intent.arguments}, spec)
        hashes = invocation_identity(spec, target, {
            "tenantId": str(scope["tenant"]), "workspaceId": str(scope["workspace"]),
            "runId": str(scope["run"]), "userId": str(intent.initiator_id),
            "agentVersionId": str(record["agent_version_id"]), "grantId": str(intent.grant_id),
            "toolVersionId": str(intent.tool_version_id), "stepKey": step_key,
            "risk": intent.risk, "usageMode": intent.usage_mode, "policyRevision": intent.policy_revision,
            "arguments": intent.arguments,
        }, intent.required_role)
        if (hashes["requestHash"], hashes["actionHash"], hashes["targetDigest"]) != (
            intent.request_hash, intent.action_hash, intent.target_digest
        ):
            raise ValueError
        expected_alias = "lookup_test_item"
        if record["kind"] == "http":
            connection = (await session.execute(text("""
                SELECT config FROM integration.connections
                WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:connection
                  AND kind='http' AND status='active' FOR SHARE
            """), {**scope, "connection": UUID(target["connectionId"])})).scalar_one_or_none()
            if connection != {k: v for k, v in target.items() if k not in ("connectionId", "method", "path")}:
                raise ValueError
            expected_alias = "synthetic-draft-v1"
        if intent.target_alias != expected_alias:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ApprovalConflict("Tool identity changed") from None


async def lock_run_job(
    session: AsyncSession, scope: dict[str, UUID],
) -> tuple[RowMapping, RowMapping]:
    run = (await session.execute(text("""
        SELECT status,started_at,execution_deadline_at,active_budget_seconds,approval_wait_started_at,
               approval_wait_ended_at,authority_expires_at,active_checkpoint_id,checkpoint_revision,
               tool_profile_revision,initiated_by,next_event_seq
        FROM runtime.runs WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:run FOR UPDATE
    """), scope)).mappings().one_or_none()
    job = (await session.execute(text("""
        SELECT id,status,attempt,max_attempts,approval_attempt_base,resume_decision_id,
               leased_by,lease_token,leased_until
        FROM runtime.jobs WHERE tenant_id=:tenant AND workspace_id=:workspace AND run_id=:run
          AND job_type='run' FOR UPDATE
    """), scope)).mappings().one_or_none()
    if run is None or job is None or run["tool_profile_revision"] != PROFILE:
        raise ApprovalConflict("Approval lifecycle unavailable")
    return run, job


async def lock_step(
    session: AsyncSession, scope: dict[str, UUID], step: str, attempt: int,
) -> RowMapping:
    result = await session.execute(text("""
        SELECT id,status FROM runtime.run_steps
        WHERE tenant_id=:tenant AND workspace_id=:workspace AND run_id=:run
          AND step_key=:step AND attempt=:attempt FOR UPDATE
    """), {**scope, "step": step, "attempt": attempt})
    step_row = result.mappings().one_or_none()
    if step_row is None:
        raise ApprovalConflict("Approval step unavailable")
    return step_row


async def lock_approval(
    session: AsyncSession, scope: dict[str, UUID], approval_id: UUID,
) -> RowMapping:
    result = await session.execute(text("""
        SELECT * FROM runtime.approval_requests
        WHERE tenant_id=:tenant AND workspace_id=:workspace AND run_id=:run AND id=:approval
          AND tool_version_id IS NOT NULL FOR UPDATE
    """), {**scope, "approval": approval_id})
    row = result.mappings().one_or_none()
    if row is None:
        raise ApprovalConflict("Approval unavailable")
    return row


async def append_approval_event(
    session: AsyncSession,
    outbox: PostgresOutboxEventBus,
    scope: dict[str, UUID],
    approval: UUID,
    actor: str,
    action: str,
    event_type: str,
    projected: dict[str, Any],
    sequence: int,
    outcome: str,
) -> None:
    tenant, workspace, run = (scope[k] for k in ("tenant", "workspace", "run"))
    if not 1 <= sequence <= 9007199254740991:
        raise ApprovalConflict("Invalid run sequence")
    await write_audit_event(session, AuditEventWrite(
        tenant_id=tenant, workspace_id=workspace, actor_subject=actor,
        action=action, resource_type="approval_request", resource_id=str(approval),
        details_redacted={"runId": str(run), "outcome": outcome},
    ))
    event_id, created_at = await persist_run_event(
        session, tenant, workspace, run, sequence, event_type, projected
    )
    await outbox.publish_in_transaction(
        session, "runtime.run.events", f"{tenant}:{workspace}",
        {
            "schemaVersion": "1.3", "eventId": event_id, "runId": str(run),
            "workspaceId": str(workspace), "sequence": sequence, "type": event_type,
            "timestamp": utc_wire(created_at), "data": projected,
        },
        aggregate_type="run", aggregate_id=run, event_id=event_id, set_rls=False,
    )


async def one(session: AsyncSession, sql: str, values: dict[str, Any]) -> None:
    result = await session.execute(text(sql), values)
    if result.scalar_one_or_none() is None:
        raise ApprovalConflict("Approval state changed")


async def close_waiting(
    session: AsyncSession,
    outbox: PostgresOutboxEventBus,
    scope: dict[str, UUID],
    run: RowMapping,
    job: RowMapping,
    step: RowMapping,
    approval: RowMapping,
    now: datetime,
    outcome: Literal["cancelled", "timed_out", "failed"],
    actor: str,
    *,
    resolved_event_already_written: bool = False,
) -> None:
    claimed = (job["status"] == "leased" and job["resume_decision_id"] is not None
               and approval["status"] == "approved")
    if (run["status"] != "waiting_approval" or step["status"] != "waiting"
            or (job["status"] != "queued" and not claimed)):
        raise ApprovalConflict("Run is no longer parked")
    code = {"cancelled": None, "timed_out": "execution_deadline_exceeded",
            "failed": "execution_authority_denied"}[outcome]
    reason = {"cancelled": "run_cancelled", "timed_out": "execution_timed_out",
              "failed": "authority_denied"}[outcome]
    next_sequence = run["next_event_seq"] + int(resolved_event_already_written)
    args = {
        **scope, "job": job["id"], "step": step["id"], "approval": approval["id"], "now": now,
        "outcome": outcome, "code": code, "reason": reason, "expires_at": approval["expires_at"],
        "step_status": "skipped" if outcome == "cancelled" else "failed",
        "approval_status": "expired" if outcome == "timed_out" else "cancelled",
    }
    if approval["status"] == "pending" and not resolved_event_already_written:
        await one(session, """
            UPDATE runtime.approval_requests SET status=:approval_status,revision=revision+1
            WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:approval AND status='pending'
            RETURNING id
        """, args)
        await append_approval_event(
            session, outbox, scope, approval["id"], actor, "approval.closed",
            "run.approval_resolved", {"status": "resolved", "approvalId": str(approval["id"])},
            next_sequence, args["approval_status"],
        )
        next_sequence += 1
    await one(session, """
        UPDATE runtime.runs SET status=:outcome,finished_at=:now,error_code=:code,
            approval_wait_ended_at=COALESCE(approval_wait_ended_at,
                LEAST(CAST(:now AS timestamptz),CAST(:expires_at AS timestamptz)))
        WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:run AND status='waiting_approval'
        RETURNING id
    """, args)
    await one(session, """
        UPDATE runtime.jobs SET status='dead',closed_reason=:reason,lease_token=NULL,
            leased_by=NULL,leased_until=NULL
        WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:job
          AND (status='queued' OR (status='leased' AND resume_decision_id IS NOT NULL))
        RETURNING id
    """, args)
    await one(session, """
        UPDATE runtime.run_steps SET status=:step_status,finished_at=:now,error_code=:code
        WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:step AND status='waiting'
        RETURNING id
    """, args)
    event = {
        "cancelled": {"status": "cancelled", "reasonCode": "user_cancelled"},
        "timed_out": {"status": "timed_out", "reasonCode": "execution_deadline_exceeded"},
        "failed": {"status": "failed", "errorCode": "run_failed"},
    }[outcome]
    await append_approval_event(
        session, outbox, scope, approval["id"], actor, "approval.run_closed",
        f"run.{outcome}", event, next_sequence, outcome,
    )
