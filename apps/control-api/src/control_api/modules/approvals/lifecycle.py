"""Read and decide the durable approval from its exact verified intent."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from typing import Any, Literal
from uuid import UUID

from agent_contracts.tool_identity import digest
from control_api.core.database import AsyncSessionLocal, scoped_session
from fastapi import HTTPException
from platform_common.approval_intent import ApprovalIntent, ApprovalIntentReader
from platform_common.approval_lifecycle import (
    ApprovalConflict,
    append_approval_event,
    clock,
    close_waiting,
    lock_approval,
    lock_memberships,
    lock_run_job,
    lock_step,
    one,
    utc_wire,
    verify_current_intent,
)
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.ingest_authority import (
    IngestAuthorityDenied,
    SessionAuthorityPort,
    SessionAuthorityUnavailable,
)
from platform_common.object_contracts import RunDataError
from platform_common.principal import AuthenticatedPrincipal
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from .permissions import can_review_approval
from .schemas import DecisionInputDTO


@dataclass(frozen=True, slots=True)
class ApprovalAccess:
    intents: ApprovalIntentReader
    parents: SessionAuthorityPort


async def snapshot(
    session: AsyncSession,
    scope: dict[str, UUID],
    approval_id: UUID,
    principal: AuthenticatedPrincipal,
    permission: Literal["approval:read", "approval:decide"],
) -> RowMapping:
    row = (await session.execute(text("""
        SELECT a.*,r.initiated_by,r.active_checkpoint_id,r.checkpoint_revision AS run_head_revision,
               r.status AS run_status,v.risk,v.version,t.tool_key
        FROM runtime.approval_requests a
        JOIN runtime.runs r ON (r.tenant_id,r.workspace_id,r.id)=(a.tenant_id,a.workspace_id,a.run_id)
        JOIN catalog.tool_versions v
          ON (v.tenant_id,v.workspace_id,v.id)=(a.tenant_id,a.workspace_id,a.tool_version_id)
        JOIN catalog.tools t ON (t.tenant_id,t.workspace_id,t.id)=(v.tenant_id,v.workspace_id,v.tool_id)
        WHERE a.tenant_id=:tenant AND a.workspace_id=:workspace AND a.id=:approval
          AND r.tool_profile_revision='tool_action_v1'
    """), {**scope, "approval": approval_id})).mappings().one_or_none()
    if row is None or not can_review_approval(
        principal, initiator_id=str(row["initiated_by"]), risk=row["risk"],
        required_role=row["approver_role"], permission=permission,
    ):
        raise HTTPException(404, "Approval unavailable")
    return row


async def load_intent(
    access: ApprovalAccess, scope: dict[str, UUID], row: RowMapping,
) -> ApprovalIntent:
    try:
        result = await access.intents.read(
            scope["tenant"], scope["workspace"], row["run_id"],
            row["request_hash"], row["intent_ref"], row["intent_sha256"],
        )
    except (RunDataError, LookupError) as exc:
        from platform_common.object_contracts import RunDataIntegrityError

        if isinstance(exc, RunDataIntegrityError):
            raise ApprovalConflict("Approval intent failed validation") from None
        raise HTTPException(503, "Approval intent unavailable") from None
    if (result.initiator_id, result.action_hash, result.tool_version_id, result.risk,
        result.required_role, str(result.policy_revision)) != (
        row["initiated_by"], row["action_hash"], row["tool_version_id"], row["risk"],
        row["approver_role"], row["policy_revision"],
    ):
        raise ApprovalConflict("Approval intent identity changed")
    return result


def _session_arguments(scope: dict[str, UUID], who: AuthenticatedPrincipal) -> tuple[str, str, str]:
    return str(scope["tenant"]), str(scope["workspace"]), who.user_id


async def preview(
    access: ApprovalAccess, scope: dict[str, UUID], row: RowMapping, who: AuthenticatedPrincipal,
) -> dict[str, Any]:
    intent = await load_intent(access, scope, row)
    observed = await access.parents.verify(intent.parent())
    scope = {**scope, "run": row["run_id"]}
    async with scoped_session(*_session_arguments(scope, who)) as session:
        current = await snapshot(session, scope, row["id"], who, "approval:read")
        if current["expires_at"] <= await clock(session):
            raise HTTPException(410, "Approval window elapsed")
        if current["status"] != "pending" or current["run_status"] != "waiting_approval":
            raise ApprovalConflict("Approval is no longer pending")
        if (current["active_checkpoint_id"], current["run_head_revision"]) != (
            row["checkpoint_head_id"], row["checkpoint_revision"],
        ):
            raise ApprovalConflict("Approval checkpoint changed")
        if (current["intent_ref"], current["intent_sha256"]) != (row["intent_ref"], row["intent_sha256"]):
            raise ApprovalConflict("Approval intent changed")
        roles = await lock_memberships(session, scope, [intent.initiator_id, UUID(who.user_id)])
        if roles.get(intent.initiator_id) != intent.initiator_role or roles.get(UUID(who.user_id)) != intent.required_role:
            raise ApprovalConflict("Approval authority changed")
        await verify_current_intent(session, scope, intent, row["step_key"])
        observed.require_fresh()
        if await clock(session) >= min(observed.idle_expires_at, observed.absolute_expires_at):
            raise ApprovalConflict("Approval authority expired")
    return {
        "approval_id": row["id"], "run_id": row["run_id"], "initiator_id": intent.initiator_id,
        "tool_version_id": intent.tool_version_id, "tool_key": row["tool_key"],
        "tool_version": row["version"], "risk": intent.risk, "action_hash": intent.action_hash,
        "revision": row["revision"], "expires_at": utc_wire(row["expires_at"]),
        "target_alias": intent.target_alias, "environment": "test", "arguments": intent.arguments,
    }


def _receipt(approval: RowMapping, actor: UUID, dto: DecisionInputDTO) -> dict[str, Any]:
    return {
        "approval_id": approval["id"], "status": dto.decision, "decided_by": actor,
        "action_hash": dto.expected_action_hash, "revision": dto.expected_revision + 1,
    }


async def decide(
    access: ApprovalAccess, scope: dict[str, UUID], seen: RowMapping,
    who: AuthenticatedPrincipal, dto: DecisionInputDTO,
    recheck_approver: Callable[[], Awaitable[None]],
) -> dict[str, Any]:
    scope = {**scope, "run": seen["run_id"]}
    actor = UUID(who.user_id)
    approval_id = seen["id"]
    decision_hash = digest("approval-decision/v1", {
        "approvalId": str(approval_id), "actorId": who.user_id,
        "expectedRevision": dto.expected_revision, "expectedActionHash": dto.expected_action_hash,
        "decision": dto.decision, "noteDigest": None,
    })
    intent = observed = None
    if seen["status"] == "pending":
        intent = await load_intent(access, scope, seen)
        try:
            observed = await access.parents.verify(intent.parent())
        except IngestAuthorityDenied:
            # Definitive loss of parent authority. The locked decision path
            # resolves an elapsed approval window before this denial.
            pass

    approver_observed_at = monotonic()
    await recheck_approver()
    outbox = PostgresOutboxEventBus(AsyncSessionLocal)
    expired = denied = False
    async with scoped_session(*_session_arguments(scope, who)) as session:
        roles = await lock_memberships(session, scope, [actor, seen["initiated_by"]])
        if roles.get(actor) != seen["approver_role"]:
            raise HTTPException(404, "Approval unavailable")
        catalog_conflict = None
        if intent is not None:
            try:
                await verify_current_intent(session, scope, intent, seen["step_key"])
            except ApprovalConflict as exc:
                catalog_conflict = exc
        run, job = await lock_run_job(session, scope)
        step = await lock_step(session, scope, seen["step_key"], job["approval_attempt_base"])
        approval = await lock_approval(session, scope, approval_id)
        now = await clock(session)

        if (approval["status"] != "pending" or now < approval["expires_at"]) and (
            monotonic() - approver_observed_at > 2
        ):
            raise SessionAuthorityUnavailable("approver_session_evidence_stale")

        if approval["status"] in ("approved", "rejected"):
            previous = (await session.execute(text("""
                SELECT actor_id,decision_request_hash FROM runtime.approval_decisions
                WHERE tenant_id=:tenant AND workspace_id=:workspace AND approval_request_id=:approval
            """), {**scope, "approval": approval_id})).one_or_none()
            if previous != (actor, decision_hash):
                raise ApprovalConflict("Approval has a different committed decision")
            return _receipt(approval, actor, dto)
        if approval["status"] == "expired":
            raise HTTPException(410, "Approval window elapsed")
        if approval["status"] != "pending" or run["status"] != "waiting_approval":
            raise ApprovalConflict("Approval is no longer pending")
        if now >= approval["expires_at"]:
            await close_waiting(session, outbox, scope, run, job, step, approval, now, "timed_out", who.user_id)
            expired = True
        else:
            if catalog_conflict is not None:
                raise catalog_conflict
            if intent is None or roles.get(intent.initiator_id) != intent.initiator_role:
                raise ApprovalConflict("Approval initiator authority changed")
            if observed is not None:
                observed.require_fresh()
            if run["authority_expires_at"] is None or now >= run["authority_expires_at"] or (
                observed is None or now >= min(observed.idle_expires_at, observed.absolute_expires_at)
            ):
                await close_waiting(session, outbox, scope, run, job, step, approval, now, "failed", who.user_id)
                denied = True
            else:
                if (
                    (approval["action_hash"], approval["revision"]) !=
                    (dto.expected_action_hash, dto.expected_revision)
                    or (run["active_checkpoint_id"], run["checkpoint_revision"]) !=
                    (approval["checkpoint_head_id"], approval["checkpoint_revision"])
                    or (approval["intent_ref"], approval["intent_sha256"]) !=
                    (seen["intent_ref"], seen["intent_sha256"])
                    or job["status"] != "queued" or step["status"] != "waiting"
                ):
                    raise ApprovalConflict("Approval action, revision or head changed")
                args = {
                    **scope, "approval": approval_id, "now": now, "actor": actor,
                    "decision": dto.decision.lower(), "expected_revision": dto.expected_revision,
                    "action_hash": dto.expected_action_hash, "hash": decision_hash, "job": job["id"],
                }
                await one(session, """
                    UPDATE runtime.approval_requests SET status=:decision,decided_by=:actor,
                        decided_at=:now,revision=revision+1
                    WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:approval
                      AND status='pending' AND revision=:expected_revision AND action_hash=:action_hash
                    RETURNING id
                """, args)
                decision_id = (await session.execute(text("""
                    INSERT INTO runtime.approval_decisions (
                        tenant_id,workspace_id,approval_request_id,actor_id,decision,decided_at,
                        expected_revision,decision_request_hash)
                    VALUES (:tenant,:workspace,:approval,:actor,:decision,:now,:expected_revision,:hash)
                    RETURNING id
                """), args)).scalar_one()
                await append_approval_event(
                    session, outbox, scope, approval_id, who.user_id, "approval.decided",
                    "run.approval_resolved", {"status": "resolved", "approvalId": str(approval_id)},
                    run["next_event_seq"], args["decision"],
                )
                if dto.decision == "APPROVED":
                    await one(session, """
                        UPDATE runtime.jobs SET resume_decision_id=:decision_id,available_at=:now
                        WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:job
                          AND status='queued' AND resume_decision_id IS NULL
                        RETURNING id
                    """, {**args, "decision_id": decision_id})
                    await one(session, """
                        UPDATE runtime.runs SET approval_wait_ended_at=:now
                        WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:run
                          AND status='waiting_approval' AND approval_wait_ended_at IS NULL
                        RETURNING id
                    """, args)
                else:
                    await close_waiting(
                        session, outbox, scope, run, job, step, approval, now, "cancelled",
                        who.user_id, resolved_event_already_written=True,
                    )
    if expired:
        raise HTTPException(410, "Approval window elapsed")
    if denied:
        raise ApprovalConflict("Approval parent authority expired")
    return _receipt(approval, actor, dto)
