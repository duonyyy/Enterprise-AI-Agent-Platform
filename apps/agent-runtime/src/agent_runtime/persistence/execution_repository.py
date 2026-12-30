"""PostgreSQL repository for fenced run claims, heartbeats, and transactional state ownership (DEC-07 / DATA-07)."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

from platform_common.e5_identity import EMBEDDING_MODEL
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.execution import (
    EFFECTIVE_EXECUTION_DEADLINE,
    RUN_ATTEMPT_LIMIT,
    TOOL_INITIAL_CANDIDATE,
    TOOL_RESUME_CANDIDATE,
    LeaseIdentity,
)
from sqlalchemy import CursorResult, RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.application.run_admission import OUTBOX_RUN_EVENTS_TOPIC, OutboxPublisherPort
from agent_runtime.application.run_events import RunEventDTO
from agent_runtime.llm.budget_ledger import PostgresModelBudgetLedger
from agent_runtime.persistence.run_event_repository import RunEventRepository

logger = logging.getLogger(__name__)


class ExecutionRepositoryError(Exception):
    """Base error for execution repository operations."""


class LostLeaseError(ExecutionRepositoryError):
    """Fencing token, worker identity, attempt, or lease expired."""


class RunAlreadyTerminalError(ExecutionRepositoryError):
    """Run has already reached a terminal state (succeeded/failed/cancelled/timed_out)."""


@dataclass(frozen=True, slots=True)
class ClaimedJobRecord:
    """Authoritative claimed job record from PostgreSQL."""

    id: str
    tenant_id: str
    workspace_id: str
    run_id: str
    job_type: str
    payload_ref: str
    status: str
    available_at: datetime
    leased_until: datetime
    leased_by: str
    attempt: int
    max_attempts: int
    created_at: datetime
    lease_token: str

    def to_lease_identity(self) -> LeaseIdentity:
        return LeaseIdentity(
            tenant_id=self.tenant_id,
            workspace_id=self.workspace_id,
            job_id=self.id,
            run_id=self.run_id,
            leased_by=self.leased_by,
            attempt=self.attempt,
            lease_token=self.lease_token,
        )


@dataclass(frozen=True, slots=True)
class BeginExecutionResult:
    """Outcome of transitioning an admitted run to running under active lease fence."""

    success: bool
    started: bool
    terminal: bool = False
    terminal_event: RunEventDTO | None = None
    started_event: RunEventDTO | None = None
    timed_out: bool = False
    error_code: str | None = None
    authority_ciphertext: bytes | None = None
    authority_key_id: str | None = None
    authority_expires_at: datetime | None = None
    initiated_by: str | None = None
    trace_id: str | None = None


MIN_EXECUTION_WALL_TIME_SECONDS: Final[int] = 1
MAX_EXECUTION_WALL_TIME_SECONDS: Final[int] = 900


def is_lease_fence_valid(
    job_row: Mapping[str, Any] | RowMapping,
    *,
    worker_id: str,
    lease_token: UUID,
    attempt: int,
    db_now: datetime,
) -> bool:
    """Pure evaluation of job lease fencing invariant (CT-016)."""
    return not (
        job_row["status"] != "leased"
        or job_row["leased_by"] != worker_id
        or job_row["lease_token"] != lease_token
        or int(job_row["attempt"]) != attempt
        or job_row["leased_until"] is None
        or job_row["leased_until"] <= db_now
    )


def is_queue_deadline_exceeded(
    run_status: str,
    queue_expires_at: datetime | None,
    db_now: datetime,
) -> bool:
    """Pure evaluation of queue deadline expiry (CT-016)."""
    return run_status == "queued" and queue_expires_at is not None and db_now >= queue_expires_at


def is_execution_deadline_exceeded(
    started_at: datetime | None,
    execution_deadline_at: datetime | None,
    db_now: datetime,
) -> bool:
    """Pure evaluation of execution deadline expiry (CT-016)."""
    return (
        started_at is not None
        and execution_deadline_at is not None
        and db_now >= execution_deadline_at
    )


class ExecutionRepository:
    """Caller-session-scoped repository for atomic job claiming, fencing, and state writes."""

    def __init__(self, event_repository: RunEventRepository | None = None) -> None:
        self._event_repo = (
            event_repository if event_repository is not None else RunEventRepository()
        )

    async def claim_next_job(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        workspace_id: str,
        worker_id: str,
        lease_token: str,
        lease_duration_seconds: int = 30,
        max_attempts: int = 3,
        workspace_concurrency_cap: int = 2,
        require_grant: bool = False,
        tool_resume_only: bool = False,
    ) -> ClaimedJobRecord | None:
        """Claim one due run job under workspace advisory transaction lock and workspace limit cap.

        Claim locks ONLY runtime.jobs via FOR UPDATE SKIP LOCKED and commits immediately.
        """
        t_uuid = UUID(tenant_id)
        w_uuid = UUID(workspace_id)
        lt_uuid = UUID(lease_token)

        # 1. Advisory transaction lock serializes claim admission per workspace
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"run_claim_ws:{t_uuid}:{w_uuid}"},
        )

        # 2. Workspace concurrency cap (max active executions in this workspace)
        active_count_val: int = (
            await session.execute(
                text("""
                    SELECT COUNT(*)
                    FROM runtime.jobs
                    WHERE tenant_id = :tenant_id
                      AND workspace_id = :workspace_id
                      AND status = 'leased'
                      AND leased_until > clock_timestamp()
                """),
                {"tenant_id": t_uuid, "workspace_id": w_uuid},
            )
        ).scalar_one()

        if int(active_count_val) >= workspace_concurrency_cap:
            return None

        # 3. Candidate job selection with SKIP LOCKED on runtime.jobs only
        result = (
            (
                await session.execute(
                    text(f"""
                        WITH candidate AS (
                            SELECT j.id
                            FROM runtime.jobs AS j
                            JOIN runtime.runs AS r
                              ON r.tenant_id = j.tenant_id
                             AND r.workspace_id = j.workspace_id
                             AND r.id = j.run_id
                            WHERE j.tenant_id = :tenant_id
                              AND j.workspace_id = :workspace_id
                              AND j.status = 'queued'
                              AND j.job_type = 'run'
                              AND j.available_at <= clock_timestamp()
                              AND (
                                  (:resume_only AND ({TOOL_RESUME_CANDIDATE}))
                                  OR (NOT :resume_only
                                      AND r.tool_profile_revision IS NULL AND NOT ({TOOL_INITIAL_CANDIDATE})
                                      AND j.attempt < LEAST(j.max_attempts, :max_attempts)
                                      AND (
                                          (
                                              r.status = 'queued'
                                              AND (r.queue_expires_at IS NULL OR r.queue_expires_at > clock_timestamp())
                                          )
                                          OR (
                                              r.status = 'running'
                                              AND (({EFFECTIVE_EXECUTION_DEADLINE}) IS NULL OR ({EFFECTIVE_EXECUTION_DEADLINE}) > clock_timestamp())
                                          )
                                      )
                                      AND (:require_grant = false OR (
                                          r.execution_authority_ciphertext IS NOT NULL
                                          AND r.authority_expires_at > clock_timestamp()
                                      ))
                                  )
                              )
                          ORDER BY j.available_at, j.id
                            FOR UPDATE OF j SKIP LOCKED
                            LIMIT 1
                        )
                        UPDATE runtime.jobs AS job
                        SET status = 'leased',
                            leased_by = :worker_id,
                            lease_token = :lease_token,
                            leased_until = clock_timestamp() + make_interval(secs => :lease_seconds),
                            attempt = attempt + 1
                        FROM candidate
                        WHERE job.id = candidate.id
                        RETURNING job.id, job.tenant_id, job.workspace_id, job.run_id, job.job_type,
                                  job.payload_ref, job.status, job.available_at, job.leased_until,
                                  job.leased_by, job.attempt, job.max_attempts, job.created_at,
                                  job.lease_token
                    """),
                    {
                        "tenant_id": t_uuid,
                        "workspace_id": w_uuid,
                        "worker_id": worker_id,
                        "lease_token": lt_uuid,
                        "lease_seconds": lease_duration_seconds,
                        "resume_only": tool_resume_only,
                        "max_attempts": max_attempts,
                        "require_grant": require_grant,
                    },
                )
            )
            .mappings()
            .one_or_none()
        )

        if result is None:
            return None

        return ClaimedJobRecord(
            id=str(result["id"]),
            tenant_id=str(result["tenant_id"]),
            workspace_id=str(result["workspace_id"]),
            run_id=str(result["run_id"]),
            job_type=str(result["job_type"]),
            payload_ref=str(result["payload_ref"]),
            status=str(result["status"]),
            available_at=result["available_at"],
            leased_until=result["leased_until"],
            leased_by=str(result["leased_by"]),
            attempt=int(result["attempt"]),
            max_attempts=int(result["max_attempts"]),
            created_at=result["created_at"],
            lease_token=str(result["lease_token"]),
        )

    async def extend_lease(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        workspace_id: str,
        job_id: str,
        worker_id: str,
        lease_token: str,
        lease_duration_seconds: int = 30,
    ) -> bool:
        """Heartbeat extension. Valid only if lease is currently active and held by this worker."""
        res = await session.execute(
            text("""
                UPDATE runtime.jobs
                SET leased_until = clock_timestamp() + make_interval(secs => :lease_seconds)
                WHERE tenant_id = :tenant_id
                  AND workspace_id = :workspace_id
                  AND id = :job_id
                  AND status = 'leased'
                  AND leased_by = :worker_id
                  AND lease_token = :lease_token
                  AND leased_until > clock_timestamp()
            """),
            {
                "tenant_id": UUID(tenant_id),
                "workspace_id": UUID(workspace_id),
                "job_id": UUID(job_id),
                "worker_id": worker_id,
                "lease_token": UUID(lease_token),
                "lease_seconds": lease_duration_seconds,
            },
        )
        return cast(CursorResult[tuple[object, ...]], res).rowcount == 1

    async def begin_execution(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        workspace_id: str,
        job_id: str,
        run_id: str,
        worker_id: str,
        lease_token: str,
        attempt: int,
        max_wall_time_seconds: int = 180,
        tool_approval_profile: bool = False,
    ) -> BeginExecutionResult:
        """Lock order: iam.workspaces SHARE -> runtime.runs FOR UPDATE -> runtime.jobs FOR UPDATE.

        Rechecks grant, deadline, and fencing. Pins started_at and execution_deadline_at on first begin.
        """
        t_uuid = UUID(tenant_id)
        w_uuid = UUID(workspace_id)
        j_uuid = UUID(job_id)
        r_uuid = UUID(run_id)
        lt_uuid = UUID(lease_token)

        # 1. Lock workspace SHARE
        ws_row = (
            (
                await session.execute(
                    text("""
                        SELECT t.status AS tenant_status, w.status AS workspace_status
                        FROM iam.tenants t
                        JOIN iam.workspaces w ON w.tenant_id = t.id
                        WHERE t.id = :tenant_id AND w.id = :workspace_id
                        FOR SHARE OF t, w
                    """),
                    {"tenant_id": t_uuid, "workspace_id": w_uuid},
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            ws_row is None
            or ws_row["tenant_status"] != "active"
            or ws_row["workspace_status"] != "active"
        ):
            return BeginExecutionResult(
                success=False, started=False, error_code="execution_authority_denied"
            )

        # 2. Lock runtime.runs FOR UPDATE
        run_row = (
            (
                await session.execute(
                    text(f"""
                        SELECT id, status, initiated_by, trace_id, started_at,
                               ({EFFECTIVE_EXECUTION_DEADLINE}) AS execution_deadline_at, queue_expires_at,
                               execution_authority_ciphertext, execution_authority_key_id,
                               authority_expires_at,
                               clock_timestamp() AS db_now
                        FROM runtime.runs
                        WHERE tenant_id = :tenant_id
                          AND workspace_id = :workspace_id
                          AND id = :run_id
                        FOR UPDATE
                    """),
                    {"tenant_id": t_uuid, "workspace_id": w_uuid, "run_id": r_uuid},
                )
            )
            .mappings()
            .one_or_none()
        )
        if run_row is None:
            raise LostLeaseError("Run not found in scope")

        if run_row["status"] in ("succeeded", "failed", "cancelled", "timed_out"):
            raise RunAlreadyTerminalError(f"Run is already terminal ({run_row['status']})")

        # 3. Lock runtime.jobs FOR UPDATE and verify fence
        job_row = (
            (
                await session.execute(
                    text("""
                        SELECT id, status, leased_by, lease_token, attempt, leased_until
                        FROM runtime.jobs
                        WHERE tenant_id = :tenant_id
                          AND workspace_id = :workspace_id
                          AND id = :job_id
                        FOR UPDATE
                    """),
                    {"tenant_id": t_uuid, "workspace_id": w_uuid, "job_id": j_uuid},
                )
            )
            .mappings()
            .one_or_none()
        )
        if job_row is None:
            raise LostLeaseError("Job not found in scope")

        db_now: datetime = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
        if not is_lease_fence_valid(
            job_row,
            worker_id=worker_id,
            lease_token=lt_uuid,
            attempt=attempt,
            db_now=db_now,
        ):
            raise LostLeaseError("Fencing check failed or lease expired")

        # 4. Check deadline after acquiring locks
        # If run is queued, check queue deadline
        if is_queue_deadline_exceeded(run_row["status"], run_row["queue_expires_at"], db_now):
            await self._close_timed_out(
                session,
                tenant_id=t_uuid,
                workspace_id=w_uuid,
                run_id=r_uuid,
                job_id=j_uuid,
                reason_code="queue_deadline_exceeded",
                job_closed_reason="run_timed_out",
            )
            return BeginExecutionResult(
                success=False,
                started=False,
                timed_out=True,
                error_code="execution_deadline_exceeded",
            )

        # If already started, check execution deadline
        if is_execution_deadline_exceeded(
            run_row["started_at"], run_row["execution_deadline_at"], db_now
        ):
            await self._close_timed_out(
                session,
                tenant_id=t_uuid,
                workspace_id=w_uuid,
                run_id=r_uuid,
                job_id=j_uuid,
                reason_code="execution_deadline_exceeded",
                job_closed_reason="execution_timed_out",
            )
            return BeginExecutionResult(
                success=False,
                started=False,
                timed_out=True,
                error_code="execution_deadline_exceeded",
            )

        # 5. First begin: transition to running, pin started_at and execution_deadline_at
        effective_wall_time = max(
            MIN_EXECUTION_WALL_TIME_SECONDS,
            min(max_wall_time_seconds, MAX_EXECUTION_WALL_TIME_SECONDS),
        )
        started_event: RunEventDTO | None = None
        if run_row["status"] == "queued":
            spec_limits: object = (
                await session.execute(
                    text("""
                SELECT v.frozen_spec->'limits' FROM catalog.agent_versions v
                JOIN runtime.runs r ON (r.tenant_id,r.workspace_id,r.agent_version_id)=
                    (v.tenant_id,v.workspace_id,v.id)
                WHERE r.tenant_id=:tenant_id AND r.workspace_id=:workspace_id AND r.id=:run_id
            """),
                    {"tenant_id": t_uuid, "workspace_id": w_uuid, "run_id": r_uuid},
                )
            ).scalar_one()
            wall: object = (
                spec_limits.get("maxWallTimeSeconds", max_wall_time_seconds)
                if isinstance(spec_limits, dict)
                else max_wall_time_seconds
                if spec_limits is None
                else None
            )
            if type(wall) is not int or wall < MIN_EXECUTION_WALL_TIME_SECONDS:
                event = await self.fail_execution(
                    session,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    job_id=job_id,
                    worker_id=worker_id,
                    lease_token=lease_token,
                    attempt=attempt,
                    error_code="invalid_execution_input",
                )
                return BeginExecutionResult(
                    success=False,
                    started=False,
                    terminal=True,
                    terminal_event=event,
                    error_code="invalid_execution_input",
                )
            effective_wall_time = min(wall, MAX_EXECUTION_WALL_TIME_SECONDS)
            await session.execute(
                text("""
                    UPDATE runtime.runs
                    SET status = 'running',
                        started_at = CAST(:started AS timestamptz),
                        execution_deadline_at = CAST(:started AS timestamptz)
                            + make_interval(secs => :wall_time + CASE WHEN :tool_approval THEN 3600 ELSE 0 END),
                        active_budget_seconds = CASE WHEN :tool_approval THEN :wall_time ELSE NULL END,
                        tool_profile_revision = CASE WHEN :tool_approval THEN 'tool_action_v1' ELSE NULL END
                    WHERE tenant_id = :tenant_id
                      AND workspace_id = :workspace_id
                      AND id = :run_id
                """),
                {
                    "tenant_id": t_uuid,
                    "workspace_id": w_uuid,
                    "run_id": r_uuid,
                    "wall_time": effective_wall_time,
                    "tool_approval": tool_approval_profile,
                    "started": db_now,
                },
            )
            # Append run.started event
            started_event = await self._event_repo.append_run_event(
                session,
                tenant_id=str(t_uuid),
                workspace_id=str(w_uuid),
                run_id=str(r_uuid),
                event_type="run.started",
                data={"status": "running"},
                trace_id=run_row["trace_id"],
            )
            await session.execute(
                text("""
                INSERT INTO governance.audit_events (tenant_id,workspace_id,actor_subject,action,
                    resource_type,resource_id,outcome,trace_id,details_redacted)
                VALUES (:tenant,:workspace,'system:run-executor','run.started','run',:run,
                        'succeeded',:trace,CAST(:details AS jsonb))
            """),
                {
                    "tenant": t_uuid,
                    "workspace": w_uuid,
                    "run": str(r_uuid),
                    "trace": run_row["trace_id"],
                    "details": json.dumps(
                        {"status": "running", "sequence": started_event.sequence}
                    ),
                },
            )

        return BeginExecutionResult(
            success=True,
            started=True,
            started_event=started_event,
            authority_ciphertext=run_row["execution_authority_ciphertext"],
            authority_key_id=run_row["execution_authority_key_id"],
            authority_expires_at=run_row["authority_expires_at"],
            initiated_by=str(run_row["initiated_by"]) if run_row["initiated_by"] else None,
            trace_id=run_row["trace_id"],
        )

    async def _close_timed_out(
        self,
        session: AsyncSession,
        *,
        tenant_id: UUID,
        workspace_id: UUID,
        run_id: UUID,
        job_id: UUID,
        reason_code: str,
        job_closed_reason: str,
    ) -> None:
        """Helper to atomically close timed out run and job."""
        await session.execute(
            text("""
                UPDATE runtime.runs
                SET status = 'timed_out',
                    error_code = :error_code,
                    finished_at = clock_timestamp()
                WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :run_id
            """),
            {
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "run_id": run_id,
                "error_code": "execution_deadline_exceeded"
                if reason_code == "execution_deadline_exceeded"
                else None,
            },
        )
        await session.execute(
            text("""
                UPDATE runtime.jobs
                SET status = 'dead',
                    closed_reason = :closed_reason,
                    leased_by = NULL,
                    lease_token = NULL,
                    leased_until = NULL
                WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :job_id
            """),
            {
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "job_id": job_id,
                "closed_reason": job_closed_reason,
            },
        )
        event = await self._event_repo.append_run_event(
            session,
            tenant_id=str(tenant_id),
            workspace_id=str(workspace_id),
            run_id=str(run_id),
            event_type="run.timed_out",
            data={"status": "timed_out", "reasonCode": reason_code},
        )
        await session.execute(
            text("""
            INSERT INTO governance.audit_events (tenant_id,workspace_id,actor_subject,action,
                resource_type,resource_id,outcome,details_redacted)
            VALUES (:tenant,:workspace,'system:run-executor','run.timed_out','run',:run,
                    'succeeded',CAST(:details AS jsonb))
        """),
            {
                "tenant": tenant_id,
                "workspace": workspace_id,
                "run": str(run_id),
                "details": json.dumps(
                    {"status": "timed_out", "reasonCode": reason_code, "sequence": event.sequence}
                ),
            },
        )
        await PostgresOutboxEventBus(lambda: session).publish_in_transaction(
            session,
            OUTBOX_RUN_EVENTS_TOPIC,
            f"{tenant_id}:{workspace_id}",
            event.to_wire_envelope(),
            aggregate_type="run",
            aggregate_id=str(run_id),
            event_id=event.eventId,
            set_rls=False,
        )

    async def complete_execution(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        workspace_id: str,
        job_id: str,
        run_id: str,
        worker_id: str,
        lease_token: str,
        attempt: int,
    ) -> RunEventDTO | None:
        """Lock order: iam.workspaces SHARE -> runtime.runs FOR UPDATE -> runtime.jobs FOR UPDATE."""
        t_uuid = UUID(tenant_id)
        w_uuid = UUID(workspace_id)
        j_uuid = UUID(job_id)
        r_uuid = UUID(run_id)
        lt_uuid = UUID(lease_token)

        # 1. Lock workspace SHARE
        await session.execute(
            text(
                "SELECT 1 FROM iam.workspaces WHERE tenant_id = :tenant_id AND id = :workspace_id FOR SHARE"
            ),
            {"tenant_id": t_uuid, "workspace_id": w_uuid},
        )

        # 2. Lock runtime.runs FOR UPDATE
        run_row = (
            (
                await session.execute(
                    text(
                        f"SELECT id, status, trace_id, started_at, ({EFFECTIVE_EXECUTION_DEADLINE}) AS execution_deadline_at FROM runtime.runs WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :run_id FOR UPDATE"
                    ),
                    {"tenant_id": t_uuid, "workspace_id": w_uuid, "run_id": r_uuid},
                )
            )
            .mappings()
            .one_or_none()
        )
        if run_row is None:
            raise LostLeaseError("Run not found")
        if run_row["status"] in ("succeeded", "failed", "cancelled", "timed_out"):
            raise RunAlreadyTerminalError(f"Run is already terminal ({run_row['status']})")

        # 3. Lock runtime.jobs FOR UPDATE and verify fence
        job_row = (
            (
                await session.execute(
                    text("""
                        SELECT id, status, leased_by, lease_token, attempt, leased_until, clock_timestamp() AS now
                        FROM runtime.jobs
                        WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :job_id
                        FOR UPDATE
                    """),
                    {"tenant_id": t_uuid, "workspace_id": w_uuid, "job_id": j_uuid},
                )
            )
            .mappings()
            .one_or_none()
        )
        if job_row is None:
            raise LostLeaseError("Job not found")

        db_now: datetime = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
        if not is_lease_fence_valid(
            job_row,
            worker_id=worker_id,
            lease_token=lt_uuid,
            attempt=attempt,
            db_now=db_now,
        ):
            raise LostLeaseError("Lost lease fence before complete")

        if run_row["status"] != "running":
            raise LostLeaseError("Completion requires an active running run")
        if (
            run_row["execution_deadline_at"] is not None
            and db_now >= run_row["execution_deadline_at"]
        ):
            await self._close_timed_out(
                session,
                tenant_id=t_uuid,
                workspace_id=w_uuid,
                run_id=r_uuid,
                job_id=j_uuid,
                reason_code="execution_deadline_exceeded",
                job_closed_reason="execution_timed_out",
            )
            return None

        await session.execute(
            text("""
                UPDATE runtime.runs
                SET status = 'succeeded',
                    finished_at = clock_timestamp()
                WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :run_id
            """),
            {"tenant_id": t_uuid, "workspace_id": w_uuid, "run_id": r_uuid},
        )
        await session.execute(
            text("""
                UPDATE runtime.jobs
                SET status = 'done',
                    leased_by = NULL,
                    lease_token = NULL,
                    leased_until = NULL,
                    closed_reason = NULL
                WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :job_id
            """),
            {"tenant_id": t_uuid, "workspace_id": w_uuid, "job_id": j_uuid},
        )
        return await self._event_repo.append_run_event(
            session,
            tenant_id=str(t_uuid),
            workspace_id=str(w_uuid),
            run_id=str(r_uuid),
            event_type="run.completed",
            data={"status": "succeeded"},
            trace_id=run_row["trace_id"],
        )

    async def fail_execution(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        workspace_id: str,
        job_id: str,
        run_id: str,
        worker_id: str,
        lease_token: str,
        attempt: int,
        error_code: str,
        closed_reason: str = "execution_failed",
    ) -> RunEventDTO:
        """Lock order: iam.workspaces SHARE -> runtime.runs FOR UPDATE -> runtime.jobs FOR UPDATE."""
        t_uuid = UUID(tenant_id)
        w_uuid = UUID(workspace_id)
        j_uuid = UUID(job_id)
        r_uuid = UUID(run_id)
        lt_uuid = UUID(lease_token)

        # 1. Lock workspace SHARE
        await session.execute(
            text(
                "SELECT 1 FROM iam.workspaces WHERE tenant_id = :tenant_id AND id = :workspace_id FOR SHARE"
            ),
            {"tenant_id": t_uuid, "workspace_id": w_uuid},
        )

        # 2. Lock runtime.runs FOR UPDATE
        run_row = (
            (
                await session.execute(
                    text(
                        "SELECT id, status, trace_id FROM runtime.runs WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :run_id FOR UPDATE"
                    ),
                    {"tenant_id": t_uuid, "workspace_id": w_uuid, "run_id": r_uuid},
                )
            )
            .mappings()
            .one_or_none()
        )
        if run_row is None:
            raise LostLeaseError("Run not found")
        if run_row["status"] in ("succeeded", "failed", "cancelled", "timed_out"):
            raise RunAlreadyTerminalError(f"Run is already terminal ({run_row['status']})")

        # 3. Lock runtime.jobs FOR UPDATE and verify fence
        job_row = (
            (
                await session.execute(
                    text("""
                        SELECT id, status, leased_by, lease_token, attempt, leased_until, clock_timestamp() AS now
                        FROM runtime.jobs
                        WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :job_id
                        FOR UPDATE
                    """),
                    {"tenant_id": t_uuid, "workspace_id": w_uuid, "job_id": j_uuid},
                )
            )
            .mappings()
            .one_or_none()
        )
        if job_row is None:
            raise LostLeaseError("Job not found")

        # The target-list clock can predate a row-lock wait. Re-sample only
        # after both run and job locks before allowing a terminal writer.
        db_now: datetime = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
        if not is_lease_fence_valid(
            job_row,
            worker_id=worker_id,
            lease_token=lt_uuid,
            attempt=attempt,
            db_now=db_now,
        ):
            raise LostLeaseError("Lost lease fence before fail")

        await session.execute(
            text("""
                UPDATE runtime.runs
                SET status = 'failed',
                    error_code = :error_code,
                    finished_at = clock_timestamp()
                WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :run_id
            """),
            {
                "tenant_id": t_uuid,
                "workspace_id": w_uuid,
                "run_id": r_uuid,
                "error_code": error_code,
            },
        )
        await session.execute(
            text("""
                UPDATE runtime.jobs
                SET status = 'dead',
                    closed_reason = :closed_reason,
                    leased_by = NULL,
                    lease_token = NULL,
                    leased_until = NULL
                WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :job_id
            """),
            {
                "tenant_id": t_uuid,
                "workspace_id": w_uuid,
                "job_id": j_uuid,
                "closed_reason": closed_reason,
            },
        )
        await session.execute(text("""
            UPDATE runtime.run_steps SET status='failed',finished_at=clock_timestamp(),error_code=:error
            WHERE tenant_id=:tenant AND workspace_id=:workspace AND run_id=:run
              AND step_key='tool' AND status IN ('waiting','running')
              AND EXISTS (SELECT 1 FROM runtime.runs WHERE tenant_id=:tenant
                  AND workspace_id=:workspace AND id=:run AND tool_profile_revision='tool_action_v1')
        """), {"tenant": t_uuid, "workspace": w_uuid, "run": r_uuid, "error": error_code})
        event = await self._event_repo.append_run_event(
            session,
            tenant_id=str(t_uuid),
            workspace_id=str(w_uuid),
            run_id=str(r_uuid),
            event_type="run.failed",
            data={
                "status": "failed",
                "errorCode": "run_failed",
                "metadata": {"run": {"error_code": error_code}},
            },
            trace_id=run_row["trace_id"],
        )
        await session.execute(
            text("""
                INSERT INTO governance.audit_events
                    (tenant_id,workspace_id,actor_subject,action,resource_type,
                     resource_id,outcome,trace_id,details_redacted)
                VALUES (:tenant,:workspace,'system:run-executor','run.failed','run',
                        :run,'succeeded',:trace,CAST(:details AS jsonb))
            """),
            {
                "tenant": t_uuid,
                "workspace": w_uuid,
                "run": str(r_uuid),
                "trace": run_row["trace_id"],
                "details": json.dumps(
                    {"status": "failed", "error_code": error_code, "sequence": event.sequence}
                ),
            },
        )
        return event

    async def schedule_retry(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        workspace_id: str,
        job_id: str,
        run_id: str,
        worker_id: str,
        lease_token: str,
        attempt: int,
        delay_seconds: float,
        max_attempts: int = 3,
        outbox_publisher: OutboxPublisherPort | None = None,
    ) -> bool | None:
        """True requeues, False closes exhausted work, None defers to receipt recovery."""
        t_uuid = UUID(tenant_id)
        w_uuid = UUID(workspace_id)
        j_uuid = UUID(job_id)
        r_uuid = UUID(run_id)
        lt_uuid = UUID(lease_token)

        # 1. Lock workspace SHARE
        await session.execute(
            text(
                "SELECT 1 FROM iam.workspaces WHERE tenant_id = :tenant_id AND id = :workspace_id FOR SHARE"
            ),
            {"tenant_id": t_uuid, "workspace_id": w_uuid},
        )

        # 2. Lock runtime.runs FOR UPDATE
        run_row = (
            (
                await session.execute(
                    text(
                        "SELECT id, status, trace_id, tool_profile_revision FROM runtime.runs WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :run_id FOR UPDATE"
                    ),
                    {"tenant_id": t_uuid, "workspace_id": w_uuid, "run_id": r_uuid},
                )
            )
            .mappings()
            .one_or_none()
        )
        if run_row is None:
            raise LostLeaseError("Run not found")
        if run_row["status"] in ("succeeded", "failed", "cancelled", "timed_out"):
            raise RunAlreadyTerminalError(f"Run is already terminal ({run_row['status']})")

        # 3. Lock runtime.jobs FOR UPDATE and verify fence
        job_row = (
            (
                await session.execute(
                    text(f"""
                        SELECT j.id,j.status,j.leased_by,j.lease_token,j.attempt,j.leased_until,
                               ({RUN_ATTEMPT_LIMIT}) AS attempt_limit
                        FROM runtime.jobs j JOIN runtime.runs r ON
                          (r.tenant_id,r.workspace_id,r.id)=(j.tenant_id,j.workspace_id,j.run_id)
                        WHERE j.tenant_id=:tenant AND j.workspace_id=:workspace AND j.id=:job
                          AND j.run_id=:run AND j.job_type='run'
                        FOR UPDATE OF j
                    """),
                    {"tenant": t_uuid, "workspace": w_uuid, "job": j_uuid, "run": r_uuid,
                     "max_attempts": max_attempts},
                )
            )
            .mappings()
            .one_or_none()
        )
        if job_row is None:
            raise LostLeaseError("Job not found")

        db_now: datetime = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
        if not is_lease_fence_valid(
            job_row,
            worker_id=worker_id,
            lease_token=lt_uuid,
            attempt=attempt,
            db_now=db_now,
        ):
            raise LostLeaseError("Lost lease fence before retry")

        if run_row["tool_profile_revision"] == "tool_action_v1":
            operation = (await session.execute(text("""
                SELECT status FROM runtime.tool_operations
                WHERE tenant_id=:tenant AND workspace_id=:workspace AND run_id=:run
                  AND owner_job_id=:job AND step_key='tool' FOR UPDATE
            """), {"tenant": t_uuid, "workspace": w_uuid, "run": r_uuid, "job": j_uuid})).scalar_one_or_none()
            if operation is not None and operation != "reserved":
                # Never turn a dispatched write or a durable receipt into a retry.
                return None

        if attempt >= job_row["attempt_limit"]:
            event = await self.fail_execution(
                session,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                job_id=job_id,
                run_id=run_id,
                worker_id=worker_id,
                lease_token=lease_token,
                attempt=attempt,
                error_code="attempts_exhausted",
                closed_reason="attempts_exhausted",
            )
            bus = outbox_publisher or PostgresOutboxEventBus(lambda: session)
            await bus.publish_in_transaction(
                session,
                OUTBOX_RUN_EVENTS_TOPIC,
                f"{tenant_id}:{workspace_id}",
                event.to_wire_envelope(),
                aggregate_type="run",
                aggregate_id=run_id,
                event_id=event.eventId,
                set_rls=False,
            )
            return False

        # Return to queue with exponential delay
        updated = await session.execute(
            text("""
                UPDATE runtime.jobs
                SET status = 'queued',
                    leased_by = NULL,
                    lease_token = NULL,
                    leased_until = NULL,
                    available_at = clock_timestamp() + make_interval(secs => :delay)
                WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND id = :job_id
                  AND leased_until>clock_timestamp() AND lease_token=:token AND attempt=:attempt
                RETURNING id
            """),
            {
                "tenant_id": t_uuid,
                "workspace_id": w_uuid,
                "job_id": j_uuid,
                "token": lt_uuid, "attempt": attempt, "delay": max(0.1, delay_seconds),
            },
        )
        if updated.scalar_one_or_none() is None:
            raise LostLeaseError("Lease expired while scheduling retry")
        return True

    async def reclaim_expired_leases(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        workspace_id: str,
        max_attempts: int = 3,
        outbox_publisher: OutboxPublisherPort | None = None,
    ) -> int:
        """Recover bounded RUN candidates in run->job order, using the durable model journal."""
        t_uuid, w_uuid = UUID(tenant_id), UUID(workspace_id)
        params = {"tenant": t_uuid, "workspace": w_uuid}
        candidates = (
            (
                await session.execute(
                    text(f"""
            SELECT j.id,j.run_id FROM runtime.jobs j
            JOIN runtime.runs r ON (r.tenant_id,r.workspace_id,r.id)=(j.tenant_id,j.workspace_id,j.run_id)
            WHERE j.tenant_id=:tenant AND j.workspace_id=:workspace
              AND j.job_type='run' AND j.status='leased' AND j.leased_until<=clock_timestamp()
              AND NOT (r.status='running' AND r.tool_profile_revision IS NOT DISTINCT FROM 'tool_action_v1'
                AND ({EFFECTIVE_EXECUTION_DEADLINE})>clock_timestamp() AND EXISTS (
                    SELECT 1 FROM runtime.tool_operations o
                    WHERE (o.tenant_id,o.workspace_id,o.run_id,o.owner_job_id)=
                          (j.tenant_id,j.workspace_id,j.run_id,j.id) AND o.step_key='tool'
                      AND (o.status='succeeded' OR (o.status IN ('executing','unknown')
                           AND (o.reconciliation_attempts<3 OR o.last_attempt_at>clock_timestamp()-interval '10 seconds')))
                ))
            ORDER BY j.run_id,j.id LIMIT 100
        """),
                    params,
                )
            )
            .mappings()
            .all()
        )
        count = 0
        for candidate in candidates:
            current = {**params, "run": candidate["run_id"], "job": candidate["id"]}
            await session.execute(
                text(
                    "SELECT id FROM iam.workspaces WHERE tenant_id=:tenant AND id=:workspace FOR SHARE"
                ),
                params,
            )
            run = (
                (
                    await session.execute(
                        text(f"""
                SELECT status,trace_id,tool_profile_revision,({EFFECTIVE_EXECUTION_DEADLINE}) AS cutoff FROM runtime.runs WHERE tenant_id=:tenant AND workspace_id=:workspace
                  AND id=:run FOR UPDATE
            """),
                        current,
                    )
                )
                .mappings()
                .one()
            )
            job = (
                (
                    await session.execute(
                        text(f"""
                SELECT j.status,j.attempt,j.leased_until,({RUN_ATTEMPT_LIMIT}) AS attempt_limit
                FROM runtime.jobs j JOIN runtime.runs r ON
                  (r.tenant_id,r.workspace_id,r.id)=(j.tenant_id,j.workspace_id,j.run_id)
                WHERE j.tenant_id=:tenant AND j.workspace_id=:workspace AND j.id=:job AND j.run_id=:run
                FOR UPDATE OF j SKIP LOCKED
            """),
                        {**current, "max_attempts": max_attempts},
                    )
                )
                .mappings()
                .one_or_none()
            )
            now: datetime = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            if job is None or job["status"] != "leased" or job["leased_until"] > now:
                continue
            terminal = run["status"] in {"succeeded", "failed", "cancelled", "timed_out"}
            attempts = (
                (
                    await session.execute(
                        text("""
                SELECT r.id,r.status,a.id AS attempt_id,a.dispatch_token,a.response_ref,
                       EXISTS(SELECT 1 FROM ops.model_usage u WHERE u.tenant_id=r.tenant_id
                         AND u.workspace_id=r.workspace_id AND u.reservation_id=r.id AND u.attempt_id=a.id) AS usage,
                       (r.query_base_id IS NOT NULL AND r.job_id=:job AND r.caller_kind='user'
                         AND r.reserved_cost_usd=0 AND a.status='settled'
                         AND r.pricing_snapshot->>'cost_per_prompt_token_usd'='0'
                         AND r.pricing_snapshot->>'cost_per_completion_token_usd'='0'
                         AND EXISTS (
                           SELECT 1 FROM ops.model_usage u JOIN catalog.model_configs m ON
                             (m.tenant_id,m.workspace_id,m.id)=(r.tenant_id,r.workspace_id,r.model_config_id)
                           WHERE u.tenant_id=r.tenant_id AND u.workspace_id=r.workspace_id
                             AND u.reservation_id=r.id AND u.attempt_id=a.id
                             AND u.provider='local' AND u.model_id=:embedding_model
                             AND u.cost_usd=0 AND u.output_tokens=0 AND u.usage_source='estimated'
                             AND m.provider='local' AND m.provider_model_id=:embedding_model
                         )) AS settled_local_query
                FROM ops.model_reservations r JOIN ops.model_attempts a ON
                  (a.tenant_id,a.workspace_id,a.reservation_id)=(r.tenant_id,r.workspace_id,r.id)
                WHERE r.tenant_id=:tenant AND r.workspace_id=:workspace AND r.run_id=:run
            """),
                        {**current, "embedding_model": EMBEDDING_MODEL},
                    )
                )
                .mappings()
                .all()
            )
            ambiguous = any(
                a["status"] in {"dispatched", "unknown"}
                # DEC-09A's settled, scoped zero-tariff E5 query has usage but
                # no generation response receipt. All ambiguous queries and
                # every generation keep the original receipt requirement.
                or (
                    a["status"] == "settled"
                    and (not a["usage"] or (not a["response_ref"] and not a["settled_local_query"]))
                )
                for a in attempts
            )
            if not terminal and ambiguous:
                for a in attempts:
                    if a["status"] == "dispatched":
                        await PostgresModelBudgetLedger().mark_unknown(
                            session,
                            tenant_id=t_uuid,
                            workspace_id=w_uuid,
                            reservation_id=a["id"],
                            attempt_id=a["attempt_id"],
                            dispatch_token=a["dispatch_token"],
                        )
            cap = job["attempt_limit"]
            tool_unknown = False
            if run["tool_profile_revision"] == "tool_action_v1":
                if run["status"] == "running" and now >= run["cutoff"]:
                    from agent_runtime.persistence.run_lifecycle_repository import (
                        RunLifecycleRepository,
                    )

                    await RunLifecycleRepository().cancel_or_expire_run(
                        session, tenant_id=tenant_id, workspace_id=workspace_id,
                        run_id=str(candidate["run_id"]), actor_subject="system:run-recovery",
                        is_system_maintenance=True,
                    )
                    count += 1
                    continue
                operation = (await session.execute(text("""
                    SELECT status,reconciliation_attempts,last_attempt_at FROM runtime.tool_operations
                    WHERE tenant_id=:tenant AND workspace_id=:workspace AND run_id=:run
                      AND owner_job_id=:job AND step_key='tool' FOR UPDATE
                """), current)).mappings().one_or_none()
                if not terminal and operation is not None and operation["status"] == "succeeded":
                    # The receipt-only owner rotates the fence without granting another dispatch attempt.
                    continue
                if operation is not None and operation["status"] in ("executing", "unknown"):
                    # A stale owner cannot claim a new dispatch or mint query authority.
                    # Leave the existing fence expired until the independent GET writer
                    # resolves it or consumes its durable allowance.
                    if not terminal and (operation["reconciliation_attempts"] < 3 or
                            (now - operation["last_attempt_at"]).total_seconds() < 10):
                        continue
                    tool_unknown = True
            exhausted = int(job["attempt"]) >= cap
            close = terminal or ambiguous or exhausted or tool_unknown
            reason = "outcome_unknown" if ambiguous or tool_unknown else "attempts_exhausted"
            if close:
                if not terminal:
                    if outbox_publisher is None:
                        raise RuntimeError("Recovery closure requires transactional outbox owner")
                    error = "model_outcome_unknown" if ambiguous else "attempts_exhausted"
                    if tool_unknown:
                        error = "execution_backend_unavailable"
                    if run["tool_profile_revision"] == "tool_action_v1":
                        await session.execute(text("""
                            UPDATE runtime.run_steps SET status='failed',finished_at=clock_timestamp(),error_code=:error
                            WHERE tenant_id=:tenant AND workspace_id=:workspace AND run_id=:run
                              AND step_key='tool' AND status IN ('waiting','running')
                        """), {**current, "error": error})
                    await session.execute(
                        text("""
                        UPDATE runtime.runs SET status='failed',error_code=:error,finished_at=clock_timestamp()
                        WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:run
                    """),
                        {**current, "error": error},
                    )
                    event = await self._event_repo.append_run_event(
                        session,
                        tenant_id=tenant_id,
                        workspace_id=workspace_id,
                        run_id=str(candidate["run_id"]),
                        event_type="run.failed",
                        data={
                            "status": "failed",
                            "errorCode": "run_failed",
                            "metadata": {"run": {"error_code": error}},
                        },
                        trace_id=run["trace_id"],
                    )
                    await session.execute(
                        text("""
                        INSERT INTO governance.audit_events (tenant_id,workspace_id,actor_subject,action,
                            resource_type,resource_id,outcome,details_redacted)
                        VALUES (:tenant,:workspace,'system:run-recovery','run.failed','run',:resource,
                            'succeeded',CAST(:details AS jsonb))
                    """),
                        {
                            **current,
                            "resource": str(candidate["run_id"]),
                            "details": json.dumps({"error_code": error}),
                        },
                    )
                    await outbox_publisher.publish_in_transaction(
                        session,
                        OUTBOX_RUN_EVENTS_TOPIC,
                        tenant_id + ":" + workspace_id,
                        event.to_wire_envelope(),
                        aggregate_type="run",
                        aggregate_id=str(candidate["run_id"]),
                        event_id=event.eventId,
                        set_rls=False,
                    )
                await session.execute(
                    text("""
                    UPDATE runtime.jobs SET status=:status,closed_reason=:reason,
                        leased_by=NULL,lease_token=NULL,leased_until=NULL
                    WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:job
                """),
                    {
                        **current,
                        "status": "done" if run["status"] == "succeeded" else "dead",
                        "reason": None if run["status"] == "succeeded" else reason,
                    },
                )
            else:
                await session.execute(
                    text("""
                    UPDATE runtime.jobs SET status='queued',closed_reason=NULL,leased_by=NULL,
                        lease_token=NULL,leased_until=NULL,
                        available_at=clock_timestamp()+make_interval(secs=>:delay)
                    WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:job
                """),
                    {**current, "delay": min(2 ** int(job["attempt"]), 60)},
                )
            count += 1
        return count
