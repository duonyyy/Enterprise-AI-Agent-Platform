"""Atomic result activation, called only by the execution state owner.

All network readback occurs before entering this caller-owned transaction.
"""

import json
from datetime import datetime
from typing import Any
from uuid import UUID, uuid5

from platform_common.approval_lifecycle import PROFILE
from platform_common.execution import EFFECTIVE_EXECUTION_DEADLINE, LeaseIdentity
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.application.run_events import RunEventDTO
from agent_runtime.application.run_result import VerifiedFinalization, VerifiedToolFinalization
from agent_runtime.auth import RuntimePrincipal, has_effective_runtime_scope
from agent_runtime.persistence.checkpoint_scope import bind_checkpoint_scope
from agent_runtime.persistence.execution_repository import LostLeaseError, is_lease_fence_valid
from agent_runtime.persistence.run_admission_repository import RunAdmissionRepository
from agent_runtime.persistence.run_event_repository import RunEventRepository
from agent_runtime.persistence.run_lifecycle_repository import RunLifecycleRepository


class RunResultRepository:
    async def activate(
        self,
        session: AsyncSession,
        *,
        lease: LeaseIdentity,
        principal: RuntimePrincipal,
        verified: VerifiedFinalization | VerifiedToolFinalization,
    ) -> RunEventDTO | None:
        if lease.run_id is None:
            raise LostLeaseError("Run lease required")
        await session.execute(text("SET LOCAL lock_timeout = '1s'"))
        await session.execute(text("SET LOCAL statement_timeout = '2s'"))
        params = {
            "t": UUID(lease.tenant_id),
            "w": UUID(lease.workspace_id),
            "r": UUID(lease.run_id),
            "j": UUID(lease.job_id),
            "u": UUID(principal.user_id),
        }
        role = await RunAdmissionRepository().verify_active_workspace_membership(
            session,
            tenant_id=lease.tenant_id,
            workspace_id=lease.workspace_id,
            user_id=principal.user_id,
            for_share=True,
        )
        member = (
            await session.execute(
                text("""
            SELECT role FROM iam.memberships WHERE tenant_id=:t AND workspace_id=:w
              AND user_id=:u AND status='active' FOR SHARE
        """),
                params,
            )
        ).scalar_one_or_none()
        if member != role or not has_effective_runtime_scope(role, principal, "run:start"):
            raise LostLeaseError("Execution authority changed")
        if isinstance(verified, VerifiedToolFinalization):
            if not has_effective_runtime_scope(role, principal, "tool:invoke"):
                raise LostLeaseError("Tool authority changed")
            agent_version = await self._lock_tool_binding(session, params, role, verified)
        else:
            pinned = await RunAdmissionRepository().validate_pinned_agent_version(
                session,
                tenant_id=lease.tenant_id,
                workspace_id=lease.workspace_id,
                agent_version_id=verified.agent_version_id,
                actor_user_id=principal.user_id,
                caller_role=role,
                for_share=True,
            )
            model = (
                await session.execute(
                    text("""
                SELECT provider,provider_model_id FROM catalog.model_configs
                WHERE tenant_id=:t AND workspace_id=:w AND id=:model AND status='active' FOR SHARE
            """),
                    {**params, "model": UUID(verified.model_config_id)},
                )
            ).one_or_none()
            if (
                pinned.model_config_id != verified.model_config_id
                or model is None
                or tuple(model) != (verified.requested_provider, verified.requested_model)
            ):
                raise LostLeaseError("Published model pin changed")
            agent_version = UUID(verified.agent_version_id)
        run = (
            (
                await session.execute(
                    text(f"""
            SELECT *, ({EFFECTIVE_EXECUTION_DEADLINE}) AS effective_deadline FROM runtime.runs WHERE tenant_id=:t AND workspace_id=:w AND id=:r FOR UPDATE
        """),
                    params,
                )
            )
            .mappings()
            .one_or_none()
        )
        job = (
            (
                await session.execute(
                    text("""
            SELECT * FROM runtime.jobs WHERE tenant_id=:t AND workspace_id=:w AND id=:j AND run_id=:r FOR UPDATE
        """),
                    params,
                )
            )
            .mappings()
            .one_or_none()
        )
        now: datetime = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
        if run is None or job is None:
            raise LostLeaseError("Run/job unavailable")
        if run["status"] == "succeeded" and (
            run["output_ref"],
            run["output_sha256"],
            run["output_size_bytes"],
        ) == (verified.output.ref, verified.output.sha256, verified.output.size_bytes):
            return None
        if run["status"] != "running" or not is_lease_fence_valid(
            job,
            worker_id=lease.leased_by,
            lease_token=UUID(lease.lease_token),
            attempt=lease.attempt,
            db_now=now,
        ):
            raise LostLeaseError("Result activation lost active lease")
        if run["effective_deadline"] is None:
            raise LostLeaseError("Execution deadline missing")
        if now >= run["effective_deadline"]:
            # Same state owner and caller transaction as human cancellation.
            await RunLifecycleRepository().cancel_or_expire_run(
                session,
                tenant_id=lease.tenant_id,
                workspace_id=lease.workspace_id,
                run_id=lease.run_id,
                actor_subject="system:run-executor",
                is_system_maintenance=True,
            )
            return None
        if (
            run["initiated_by"] != params["u"]
            or run["agent_version_id"] != agent_version
            or run["active_checkpoint_id"] != verified.checkpoint_id
            or run["authority_expires_at"] is None
            or now >= run["authority_expires_at"]
            or principal.token_expires_at is None
            or now.timestamp() >= principal.token_expires_at
        ):
            raise LostLeaseError("Result authority/head changed")
        if isinstance(verified, VerifiedToolFinalization):
            return await self._activate_tool(session, params, run, job, lease, principal, verified)

        steps = (
            (
                await session.execute(
                    text("""
            SELECT id,model_reservation_id,model_attempt_id FROM runtime.run_steps
            WHERE tenant_id=:t AND workspace_id=:w AND run_id=:r AND step_key='generate_answer'
            ORDER BY attempt LIMIT 4 FOR UPDATE
        """),
                    params,
                )
            )
            .mappings()
            .all()
        )
        if (
            not steps
            or len(steps) > 3
            or any(
                (str(s["model_reservation_id"]), str(s["model_attempt_id"]))
                != (verified.reservation_id, verified.model_attempt_id)
                for s in steps
            )
        ):
            raise LostLeaseError("Model step association changed")
        await bind_checkpoint_scope(session, lease)
        checkpoint = (
            await session.execute(
                text("""
            SELECT checkpoint_id FROM runtime.graph_checkpoints WHERE tenant_id=:t
              AND workspace_id=:w AND run_id=:r AND checkpoint_id=:cp
              AND revision=:revision AND graph_version='single_turn_v1'
        """),
                {**params, "cp": verified.checkpoint_id, "revision": run["checkpoint_revision"]},
            )
        ).scalar_one_or_none()
        settled = (
            await session.execute(
                text("""
            SELECT a.response_ref,a.response_sha256 FROM ops.model_reservations b
            JOIN ops.model_attempts a ON (a.tenant_id,a.workspace_id,a.reservation_id)=(b.tenant_id,b.workspace_id,b.id)
            JOIN ops.model_usage u ON (u.tenant_id,u.workspace_id,u.reservation_id,u.attempt_id)=(b.tenant_id,b.workspace_id,b.id,a.id)
            WHERE b.tenant_id=:t AND b.workspace_id=:w AND b.run_id=:r AND b.job_id=:j
              AND b.id=:reservation AND a.id=:attempt AND b.status='settled' AND a.status='settled'
              AND u.usage_source<>'unknown' AND u.input_tokens IS NOT NULL AND u.output_tokens IS NOT NULL
            FOR SHARE OF b,a
        """),
                {
                    **params,
                    "reservation": UUID(verified.reservation_id),
                    "attempt": UUID(verified.model_attempt_id),
                },
            )
        ).one_or_none()
        if (
            checkpoint is None
            or settled is None
            or tuple(settled) != (verified.response_ref, verified.response_sha256)
        ):
            raise LostLeaseError("Settled receipt/checkpoint unavailable")
        # Ledger/step locks can wait too. The release decision uses a new clock
        # only after the last blocking lock, before the first result write.
        now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
        if now >= run["effective_deadline"]:
            await RunLifecycleRepository().cancel_or_expire_run(
                session,
                tenant_id=lease.tenant_id,
                workspace_id=lease.workspace_id,
                run_id=lease.run_id,
                actor_subject="system:run-executor",
                is_system_maintenance=True,
            )
            return None
        if now >= run["authority_expires_at"] or now.timestamp() >= principal.token_expires_at:
            raise LostLeaseError("Result authority expired after lock wait")
        if not is_lease_fence_valid(
            job,
            worker_id=lease.leased_by,
            lease_token=UUID(lease.lease_token),
            attempt=lease.attempt,
            db_now=now,
        ):
            raise LostLeaseError("Result lease expired after lock wait")
        return await self._commit_result(
            session, params, run, lease, principal, verified, now, "generate_answer"
        )

    @staticmethod
    async def _commit_result(
        session: AsyncSession, params: dict[str, Any], run: RowMapping, lease: LeaseIdentity,
        principal: RuntimePrincipal, verified: VerifiedFinalization | VerifiedToolFinalization,
        now: datetime, step: str, step_attempt: int | None = None,
    ) -> RunEventDTO:
        message = uuid5(params["r"], "final-assistant-message") if run["conversation_id"] else None
        if message:
            await session.execute(
                text("""
                INSERT INTO runtime.messages (tenant_id,workspace_id,id,conversation_id,run_id,role,body_ref)
                VALUES (:t,:w,:message,:conversation,:r,'assistant',:ref)
            """),
                {
                    **params,
                    "message": message,
                    "conversation": run["conversation_id"],
                    "ref": verified.output.ref,
                },
            )
        await session.execute(
            text("""
            UPDATE runtime.run_steps SET status='succeeded',finished_at=:now
            WHERE tenant_id=:t AND workspace_id=:w AND run_id=:r AND step_key=:step
              AND (CAST(:step_attempt AS integer) IS NULL OR attempt=:step_attempt)
        """),
            {**params, "now": now, "step": step, "step_attempt": step_attempt},
        )
        await session.execute(
            text("""
            UPDATE runtime.runs SET status='succeeded',finished_at=:now,output_ref=:ref,
                output_sha256=:hash,output_size_bytes=:size,output_message_id=:message
            WHERE tenant_id=:t AND workspace_id=:w AND id=:r
        """),
            {
                **params,
                "now": now,
                "ref": verified.output.ref,
                "hash": verified.output.sha256,
                "size": verified.output.size_bytes,
                "message": message,
            },
        )
        await session.execute(
            text("""
            UPDATE runtime.jobs SET status='done',closed_reason=NULL,lease_token=NULL,
                leased_by=NULL,leased_until=NULL WHERE tenant_id=:t AND workspace_id=:w AND id=:j
        """),
            params,
        )
        event = await RunEventRepository().append_run_event(
            session,
            tenant_id=lease.tenant_id,
            workspace_id=lease.workspace_id,
            run_id=lease.run_id,
            event_type="run.completed",
            data={"status": "succeeded"},
            trace_id=run["trace_id"],
        )
        await session.execute(
            text("""
            INSERT INTO governance.audit_events (tenant_id,workspace_id,actor_subject,action,
                resource_type,resource_id,outcome,trace_id,details_redacted)
            VALUES (:t,:w,:actor,'run.completed','run',:resource,'succeeded',:trace,CAST(:details AS jsonb))
        """),
            {
                **params,
                "actor": principal.user_id,
                "resource": lease.run_id,
                "trace": run["trace_id"],
                "details": json.dumps({"status": "succeeded", "sequence": event.sequence}),
            },
        )
        return event

    @staticmethod
    async def _lock_tool_binding(
        session: AsyncSession, params: dict[str, Any], role: str, verified: VerifiedToolFinalization,
    ) -> UUID:
        agent = (await session.execute(text("""
            SELECT a.id FROM runtime.runs r
            JOIN catalog.agent_versions a ON (a.tenant_id,a.workspace_id,a.id)=
                (r.tenant_id,r.workspace_id,r.agent_version_id)
            JOIN catalog.agent_tool_bindings b ON (b.tenant_id,b.workspace_id,b.agent_version_id)=
                (a.tenant_id,a.workspace_id,a.id)
            JOIN catalog.tool_versions v ON (v.tenant_id,v.workspace_id,v.id)=
                (b.tenant_id,b.workspace_id,b.tool_version_id)
            JOIN catalog.tools t ON (t.tenant_id,t.workspace_id,t.id)=(v.tenant_id,v.workspace_id,v.tool_id)
            JOIN catalog.tool_grants g ON (g.tenant_id,g.workspace_id,g.tool_id)=
                (t.tenant_id,t.workspace_id,t.id)
            WHERE r.tenant_id=:t AND r.workspace_id=:w AND r.id=:r AND r.initiated_by=:u
              AND a.bindings_sealed_at IS NOT NULL AND v.id=:version
              AND ((v.risk='read' AND t.kind='builtin' AND t.tool_key='lookup_test_item'
                    AND (b.usage_mode='allowed' OR :approved))
                   OR (:approved AND t.kind='http' AND t.tool_key='create_test_draft' AND v.risk='write'))
              AND g.id=:grant AND g.principal_kind='role' AND g.principal_key=:role
              AND g.allowed_operation='invoke' FOR SHARE OF t,g
        """), {
            **params, "version": UUID(verified.tool_version_id), "grant": UUID(verified.grant_id),
            "role": role, "approved": verified.approval_id is not None,
        })).scalar_one_or_none()
        if agent is None:
            raise LostLeaseError("Tool finalization grant changed")
        return agent

    async def _activate_tool(
        self, session: AsyncSession, params: dict[str, Any], run: RowMapping, job: RowMapping,
        lease: LeaseIdentity, principal: RuntimePrincipal, verified: VerifiedToolFinalization,
    ) -> RunEventDTO:
        if run["tool_profile_revision"] != PROFILE or run["conversation_id"] is not None:
            raise LostLeaseError("Tool finalization profile changed")
        step_attempt = (await session.execute(text("""
            SELECT attempt FROM runtime.run_steps WHERE tenant_id=:t AND workspace_id=:w AND run_id=:r
              AND step_key='tool' AND status='running' ORDER BY attempt DESC LIMIT 1 FOR UPDATE
        """), params)).scalar_one_or_none()
        approval = UUID(verified.approval_id) if verified.approval_id else None
        if (job["resume_decision_id"] is not None) != (approval is not None):
            raise LostLeaseError("Tool handoff changed")
        await bind_checkpoint_scope(session, lease)
        checkpoint = (await session.execute(text("""
            SELECT checkpoint_id FROM runtime.graph_checkpoints WHERE tenant_id=:t
              AND workspace_id=:w AND run_id=:r AND checkpoint_id=:head AND revision=:revision
              AND parent_checkpoint_id IS NOT DISTINCT FROM CAST(:parent AS text)
        """), {**params, "head": verified.checkpoint_id, "revision": run["checkpoint_revision"],
               "parent": verified.parent_id})).scalar_one_or_none()
        if approval is not None:
            decision = (await session.execute(text("""
                SELECT a.id FROM runtime.approval_requests a
                JOIN runtime.approval_decisions d ON (d.tenant_id,d.workspace_id,d.approval_request_id)=
                    (a.tenant_id,a.workspace_id,a.id)
                WHERE a.tenant_id=:t AND a.workspace_id=:w AND a.run_id=:r AND a.id=:approval
                  AND a.step_key='tool' AND a.status='approved' AND a.tool_version_id=:version
                  AND a.request_hash=:request AND a.checkpoint_head_id=:parent AND a.checkpoint_revision=:rev
                  AND d.id=:decision AND d.decision='approved' AND d.actor_id=a.decided_by
                  AND d.actor_id<>:u AND d.expected_revision=a.revision-1 AND d.decided_at=a.decided_at
                FOR SHARE OF a
            """), {**params, "approval": approval, "version": UUID(verified.tool_version_id),
                   "request": verified.request_hash, "parent": verified.parent_id,
                   "rev": run["checkpoint_revision"] - 1, "decision": job["resume_decision_id"]})).scalar_one_or_none()
            if decision is None:
                raise LostLeaseError("Tool approval lineage changed")
        operation = (await session.execute(text("""
            SELECT result_ref,result_sha256,result_size_bytes FROM runtime.tool_operations
            WHERE tenant_id=:t AND workspace_id=:w AND run_id=:r AND id=:operation
              AND step_key='tool' AND owner_job_id=:j AND owner_attempt=:step_attempt
              AND actor_id=:u AND grant_id_snapshot=:grant AND tool_version_id=:version
              AND request_hash=:request AND status='succeeded'
              AND approval_request_id IS NOT DISTINCT FROM CAST(:approval AS uuid)
              AND NOT EXISTS (SELECT 1 FROM ops.model_reservations b
                  WHERE b.tenant_id=:t AND b.workspace_id=:w AND b.run_id=:r)
            FOR SHARE
        """), {
            **params, "operation": UUID(verified.operation_id), "grant": UUID(verified.grant_id),
            "version": UUID(verified.tool_version_id), "request": verified.request_hash,
            "step_attempt": step_attempt, "approval": approval,
        })).one_or_none()
        if checkpoint is None or operation is None or tuple(operation) != (
            verified.receipt_ref, verified.receipt_sha256, verified.receipt_size_bytes
        ):
            raise LostLeaseError("Tool receipt or checkpoint changed")
        now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
        if (
            now >= min(run["effective_deadline"], run["authority_expires_at"])
            or principal.token_expires_at is None or now.timestamp() >= principal.token_expires_at
            or not is_lease_fence_valid(
                job, worker_id=lease.leased_by, lease_token=UUID(lease.lease_token),
                attempt=lease.attempt, db_now=now,
            )
        ):
            raise LostLeaseError("Tool result fence expired after lock wait")
        if approval is not None:
            await session.execute(text("""
                UPDATE runtime.run_steps SET status='succeeded',finished_at=:now
                WHERE tenant_id=:t AND workspace_id=:w AND run_id=:r AND step_key='tool'
                  AND status='waiting' AND attempt=:base
            """), {**params, "now": now, "base": job["approval_attempt_base"]})
        return await self._commit_result(
            session, params, run, lease, principal, verified, now, "tool", step_attempt
        )
