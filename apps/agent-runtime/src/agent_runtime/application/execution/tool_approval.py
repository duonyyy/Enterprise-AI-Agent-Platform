"""Park a fenced Tool action after its intent and checkpoint are durable."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import empty_checkpoint
from platform_common.approval_intent import (
    ApprovalIntent,
    ApprovalIntentReader,
    stage_approval_intent,
)
from platform_common.approval_lifecycle import (
    PROFILE,
    WAIT_SECONDS,
    ApprovalConflict,
    append_approval_event,
    clock,
    close_waiting,
    lock_approval,
    lock_memberships,
    lock_run_job,
    lock_step,
    one,
    processing_cutoff,
    verify_current_intent,
)
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.execution import LeaseIdentity
from platform_common.ingest_authority import (
    IngestAuthorityDenied,
    SessionAuthorityPort,
    SessionAuthorityUnavailable,
)
from platform_common.object_contracts import RunDataError
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.runtime_keys import RuntimeKeyResolverPort
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.application.execution.grant import ExecutionGrant
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver, build_thread_id
from agent_runtime.persistence.execution_repository import is_lease_fence_valid


async def park_tool_approval(
    *,
    sessions: Callable[..., AbstractAsyncContextManager[AsyncSession]],
    outbox: PostgresOutboxEventBus,
    saver: PostgresCheckpointSaver,
    store: S3SigV4ObjectStore,
    keys: RuntimeKeyResolverPort,
    key_id: str,
    sessions_authority: SessionAuthorityPort,
    lease: LeaseIdentity,
    grant: ExecutionGrant,
    intent: ApprovalIntent,
) -> UUID:
    if (
        (lease.tenant_id, lease.workspace_id, lease.run_id) !=
        (grant.tenant_id, grant.workspace_id, grant.run_id)
        or str(intent.initiator_id) != grant.user_id
        or (str(intent.tool_version_id), str(intent.grant_id), intent.initiator_role,
            intent.tool_digest) not in grant.tool_pins
        or (str(intent.parent_session_id), intent.parent_rotation_version, intent.issuer, intent.subject) !=
        (grant.parent_session_id, grant.parent_rotation_version, grant.issuer, grant.subject)
        or not all(any(s in grant.original_scopes for s in (scope, scope.split(":")[0] + ":*"))
                   for scope in ("run:start", "tool:invoke"))
    ):
        raise ApprovalConflict("Approval authority does not match the execution grant")

    scope = {"tenant": UUID(grant.tenant_id), "workspace": UUID(grant.workspace_id), "run": UUID(grant.run_id)}
    session_args = (grant.tenant_id, grant.workspace_id, grant.user_id)
    step_key = "tool"
    parent = await sessions_authority.verify(intent.parent())

    async def check(session: AsyncSession, head: str | None = None):
        members = await lock_memberships(session, scope, [intent.initiator_id])
        if members.get(intent.initiator_id) != intent.initiator_role:
            raise ApprovalConflict("Approval initiator authority changed")
        await verify_current_intent(session, scope, intent, step_key)
        run, job = await lock_run_job(session, scope)
        now = await clock(session)
        parent.require_fresh()
        if (
            run["status"] != "running" or run["approval_wait_started_at"] is not None
            or run["initiated_by"] != intent.initiator_id or run["authority_expires_at"] is None
            or now >= min(processing_cutoff(run), run["authority_expires_at"],
                          parent.idle_expires_at, parent.absolute_expires_at)
            or str(job["id"]) != lease.job_id or lease.attempt > min(job["max_attempts"], 3)
            or not is_lease_fence_valid(dict(job), worker_id=lease.leased_by,
                lease_token=UUID(lease.lease_token), attempt=lease.attempt, db_now=now)
            or (head is not None and (run["active_checkpoint_id"] != head or run["checkpoint_revision"] < 1))
        ):
            raise ApprovalConflict("Approval cannot park without its original live lease and checkpoint")
        return run, job, now

    async with sessions(*session_args) as session:
        run, _, _ = await check(session)
        previous_head = run["active_checkpoint_id"]

    ref, digest = await stage_approval_intent(
        store, keys, scope["tenant"], scope["workspace"], scope["run"], key_id, intent
    )
    scoped_saver = saver.bind_lease(lease)
    board = {
        "graph_revision": PROFILE, "step_key": step_key,
        "run_id": grant.run_id, "tool_version_id": str(intent.tool_version_id),
        "action_hash": intent.action_hash, "request_hash": intent.request_hash,
    }
    config: RunnableConfig = {"configurable": {"thread_id": build_thread_id(
        tenant_id=grant.tenant_id, workspace_id=grant.workspace_id, run_id=grant.run_id,
    ), "checkpoint_ns": ""}}
    if previous_head is not None:
        config["configurable"]["checkpoint_id"] = previous_head
        previous = await scoped_saver.aget_tuple(config)
        if previous is None or previous.checkpoint["channel_values"].get("tool_approval") != board:
            raise ApprovalConflict("Existing checkpoint does not bind this approval intent")
        head_id = previous_head
    else:
        snapshot = empty_checkpoint()
        snapshot["channel_values"]["tool_approval"] = board
        snapshot["channel_versions"]["tool_approval"] = 1
        await scoped_saver.aput(config, snapshot, {"source": "update", "step": 0, "parents": {}},
                                 {"tool_approval": 1})
        head_id = snapshot["id"]

    parent = await sessions_authority.verify(intent.parent())
    approval = uuid4()
    async with sessions(*session_args) as session:
        run, job, now = await check(session, head_id)
        expiry = min(now + timedelta(seconds=WAIT_SECONDS), run["execution_deadline_at"])
        # Single fixed-plan step. It is created in the waiting transaction, so no
        # restart can observe a parked step without its request and outbox event.
        args = {
            **scope, "approval": approval, "head": head_id, "checkpoint_revision": run["checkpoint_revision"],
            "action_hash": intent.action_hash, "request_hash": intent.request_hash, "step": step_key,
            "role": intent.required_role, "version": intent.tool_version_id, "policy": str(intent.policy_revision),
            "ref": ref, "digest": digest, "now": now, "expiry": expiry,
            "job": job["id"], "attempt": job["attempt"],
        }
        await session.execute(text("""
            INSERT INTO runtime.run_steps (tenant_id,workspace_id,run_id,step_key,attempt,status,started_at)
            VALUES (:tenant,:workspace,:run,:step,:attempt,'waiting',:now)
        """), args)
        await session.execute(text("""
            INSERT INTO runtime.approval_requests (
                tenant_id,workspace_id,id,run_id,step_key,action_hash,approver_role,expires_at,created_at,
                tool_version_id,request_hash,intent_ref,intent_sha256,checkpoint_head_id,checkpoint_revision,
                policy_revision)
            VALUES (:tenant,:workspace,:approval,:run,:step,:action_hash,:role,:expiry,:now,
                :version,:request_hash,:ref,:digest,:head,:checkpoint_revision,:policy)
        """), args)
        await one(session, """
            UPDATE runtime.runs SET status='waiting_approval',approval_wait_started_at=:now
            WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:run AND status='running'
              AND active_checkpoint_id=:head AND checkpoint_revision=:checkpoint_revision
            RETURNING id
        """, args)
        await one(session, """
            UPDATE runtime.jobs SET status='queued',available_at=:expiry,approval_attempt_base=attempt,
                lease_token=NULL,leased_by=NULL,leased_until=NULL
            WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:job AND status='leased'
              AND attempt=:attempt
            RETURNING id
        """, args)
        await append_approval_event(
            session, outbox, scope, approval, grant.subject, "approval.requested",
            "run.approval_requested", {"status": "waiting_approval", "approvalId": str(approval)},
            run["next_event_seq"], "pending",
        )
    return approval


async def sweep_approval_waits(
    sessions: Callable[..., AbstractAsyncContextManager[AsyncSession]],
    outbox: PostgresOutboxEventBus,
    tenant: UUID,
    workspace: UUID,
    *,
    reader: ApprovalIntentReader | None = None,
    parents: SessionAuthorityPort | None = None,
) -> int:
    """Close parked jobs on the DB clock, independently of the worker claim query."""
    args = (str(tenant), str(workspace), None)
    scope = {"tenant": tenant, "workspace": workspace}

    async def candidates() -> AsyncIterator[RowMapping]:
        # Freeze the sweep horizon. Each page releases its transaction before
        # touching object storage or Redis. Existing rows can vanish during CAS.
        async with sessions(*args) as db:
            horizon = (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()
        for due in (True, False):
            if not due and (reader is None or parents is None):
                break
            cursor: UUID | None = None
            while True:
                async with sessions(*args) as db:
                    rows = (await db.execute(text("""
                        SELECT a.id,a.run_id,a.step_key,a.request_hash,a.intent_ref,a.intent_sha256, CAST(:due AS boolean) AS due
                        FROM runtime.approval_requests a
                        JOIN runtime.runs r ON (r.tenant_id,r.workspace_id,r.id)=(a.tenant_id,a.workspace_id,a.run_id)
                        WHERE a.tenant_id=:tenant AND a.workspace_id=:workspace AND a.tool_version_id IS NOT NULL
                          AND r.status='waiting_approval' AND r.tool_profile_revision='tool_action_v1'
                          AND a.status IN ('pending','approved') AND a.created_at<=:horizon
                          AND (CAST(:cursor AS uuid) IS NULL OR a.id>:cursor)
                          AND (LEAST(a.expires_at, r.authority_expires_at,
                               CASE WHEN a.status='approved' THEN LEAST(r.execution_deadline_at,
                                   r.started_at + make_interval(secs => r.active_budget_seconds)
                                   + (r.approval_wait_ended_at-r.approval_wait_started_at)) END
                               )<=:horizon)=:due
                        ORDER BY a.id LIMIT 50
                    """), {**scope, "horizon": horizon, "due": due, "cursor": cursor})).mappings().all()
                if not rows:
                    break
                for row in rows:
                    yield row
                cursor = rows[-1]["id"]
                if len(rows) < 50:
                    break

    closed = 0
    async for candidate in candidates():
        run_scope = {**scope, "run": candidate["run_id"]}
        authority_lost = False
        if not candidate["due"] and reader is not None and parents is not None:
            try:
                intent = await reader.read(
                    tenant, workspace, candidate["run_id"], candidate["request_hash"],
                    candidate["intent_ref"], candidate["intent_sha256"],
                )
                await parents.verify(intent.parent())
            except IngestAuthorityDenied:
                authority_lost = True
            except (SessionAuthorityUnavailable, RunDataError, LookupError):
                # An outage cannot establish a revocation. Expiry still uses PostgreSQL.
                pass
        try:
            async with sessions(*args) as session:
                await lock_memberships(session, scope, [])
                run, job = await lock_run_job(session, run_scope)
                if run["status"] != "waiting_approval":
                    continue
                step = await lock_step(
                    session, run_scope, candidate["step_key"], job["approval_attempt_base"]
                )
                approval = await lock_approval(session, run_scope, candidate["id"])
                now = await clock(session)
                cutoff = approval["expires_at"]
                if approval["status"] == "approved":
                    cutoff = min(cutoff, processing_cutoff(run))
                outcome: Literal["timed_out", "failed"] | None = (
                    "timed_out" if now >= cutoff else
                    "failed" if authority_lost or (
                        run["authority_expires_at"] is not None and now >= run["authority_expires_at"]
                    ) else None
                )
                if outcome is None:
                    continue
                await close_waiting(
                    session, outbox, run_scope, run, job, step, approval, now,
                    outcome, "system:approval-sweeper",
                )
            closed += 1
        except ApprovalConflict:
            # Cancel, decision or another sweeper already changed this candidate.
            continue
    return closed
