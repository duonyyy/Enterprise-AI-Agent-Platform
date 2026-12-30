"""Single state owner for run and job lifecycle transitions under active lease fence (DEC-07 D7-02 / D7-04).

Replaces legacy scattered _set_run_status / _complete / _fail paths for the RUN loop.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from platform_common.approval_intent import ApprovalIntentReader
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.execution import (
    EFFECTIVE_EXECUTION_DEADLINE,
    ExecutionDisposition,
    ExecutionDispositionType,
    LeaseIdentity,
)
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.application.execution.grant import (
    ExecutionGrant,
    ExecutionGrantError,
    decrypt_execution_grant,
    normalize_encryption_key,
    verify_tool_pins,
)
from agent_runtime.application.run_admission import OUTBOX_RUN_EVENTS_TOPIC, OutboxPublisherPort
from agent_runtime.application.run_result import VerifiedFinalization, VerifiedToolFinalization
from agent_runtime.auth import (
    ParentSessionVerifierProtocol,
    RuntimePrincipal,
    get_parent_session_verifier,
    revalidate_runtime_authorization,
)
from agent_runtime.persistence.checkpoint_crypto import (
    CheckpointCorruptError,
    CheckpointTamperError,
)
from agent_runtime.persistence.checkpoint_saver import CheckpointIncompatibleError
from agent_runtime.persistence.database import (
    RuntimeDatabaseUnavailable,
    get_session_factory,
    scoped_session,
)
from agent_runtime.persistence.execution_repository import (
    BeginExecutionResult,
    ClaimedJobRecord,
    ExecutionRepository,
    LostLeaseError,
)
from agent_runtime.persistence.run_result_repository import RunResultRepository
from agent_runtime.settings import RuntimeSettings, get_settings
from agent_runtime.tools.dispatcher import ToolDispatcher, ToolResult

logger = logging.getLogger(__name__)

DEFAULT_MAX_RETRY_BACKOFF_SECONDS: Final[float] = 60.0
DEFAULT_RETRY_BACKOFF_BASE: Final[float] = 2.0
MAX_JITTER_SECONDS: Final[float] = 1.0

SessionFactory = Callable[[str, str, str | None], AbstractAsyncContextManager[AsyncSession]]


class ExecutionStateOwner:
    """Authoritative coordinator for all run/job mutations under active lease fencing."""

    def __init__(
        self,
        *,
        session_factory: SessionFactory = scoped_session,
        repository: ExecutionRepository | None = None,
        outbox_publisher: OutboxPublisherPort | None = None,
        parent_session_verifier: ParentSessionVerifierProtocol | None = None,
        settings: RuntimeSettings | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._repo = repository if repository is not None else ExecutionRepository()
        self._outbox = (
            outbox_publisher
            if outbox_publisher is not None
            else PostgresOutboxEventBus(lambda: get_session_factory()())
        )
        self._verifier = parent_session_verifier
        self._settings = settings or get_settings()

    async def claim_next_job(
        self,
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
        """Atomically claim one due job in workspace under advisory xact lock and capacity cap."""
        if tool_resume_only and self._settings.environment != "test":
            raise ValueError("Tool continuation is disabled")
        async with self._session_factory(tenant_id, workspace_id, None) as session:
            return await self._repo.claim_next_job(
                session,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                worker_id=worker_id,
                lease_token=lease_token,
                lease_duration_seconds=lease_duration_seconds,
                max_attempts=max_attempts,
                workspace_concurrency_cap=workspace_concurrency_cap,
                require_grant=require_grant,
                **({"tool_resume_only": True} if tool_resume_only else {}),
            )

    async def resume_tool(
        self, *, lease: LeaseIdentity, gateway: ToolDispatcher, reader: ApprovalIntentReader,
    ) -> ToolResult:
        """Accept an approved RUN job, release SQL locks, then enter its fixed Tool node."""
        if self._settings.environment != "test" or lease.run_id is None:
            raise ValueError("Tool continuation is disabled")
        async with gateway.locked_continuation(lease, reader) as (db, run, approval, action):
            if run["status"] == "waiting_approval":
                accepted = await db.execute(text("""
                    UPDATE runtime.runs SET status='running'
                    WHERE tenant_id=:tenant AND workspace_id=:workspace AND id=:run
                      AND status='waiting_approval' AND tool_profile_revision='tool_action_v1'
                      AND approval_wait_ended_at IS NOT NULL AND active_checkpoint_id=:head
                      AND checkpoint_revision=:revision
                      AND EXISTS (
                          SELECT 1 FROM runtime.jobs j
                          WHERE j.tenant_id=:tenant AND j.workspace_id=:workspace AND j.id=:job
                            AND j.run_id=:run AND j.status='leased' AND j.attempt=:attempt
                            AND j.lease_token=:token AND j.leased_by=:worker AND j.leased_until>clock_timestamp()
                      )
                    RETURNING id
                """), {
                    "tenant": UUID(lease.tenant_id), "workspace": UUID(lease.workspace_id),
                    "run": UUID(lease.run_id), "job": UUID(lease.job_id), "worker": lease.leased_by,
                    "attempt": lease.attempt, "token": UUID(lease.lease_token),
                    "head": run["active_checkpoint_id"], "revision": run["checkpoint_revision"],
                })
                if accepted.scalar_one_or_none() != UUID(lease.run_id):
                    raise LostLeaseError("Lost approval handoff fence")

        # The saver is restricted to running leases. Never read a parked snapshot.
        try:
            return await gateway.execute(lease, intent=action, approval_id=approval)
        except (CheckpointCorruptError, CheckpointTamperError, CheckpointIncompatibleError) as exc:
            code = "checkpoint_incompatible" if isinstance(exc, CheckpointIncompatibleError) else "checkpoint_corrupt"
            await self.fail_execution(lease_identity=lease, error_code=code)
            raise

    async def revalidate_authority(self, principal: RuntimePrincipal) -> None:
        """Current Redis/IAM scope check before protected checkpoint I/O, outside locks."""
        await revalidate_runtime_authorization(
            principal,
            required_scope="run:start",
            session_factory=self._session_factory,
            settings=self._settings,
            timeout_seconds=self._settings.run_supervision_lookup_timeout_seconds,
        )

    async def supervise_execution(self, lease: LeaseIdentity, principal: RuntimePrincipal) -> bool:
        """Short independent lookup; close expired work through the existing lifecycle owner."""
        if (principal.tenant_id, principal.workspace_id) != (lease.tenant_id, lease.workspace_id):
            return False

        await self.revalidate_authority(principal)
        async with self._session_factory(
            lease.tenant_id, lease.workspace_id, principal.user_id
        ) as session:
            row = (
                (
                    await session.execute(
                        text(f"""
                SELECT r.status,({EFFECTIVE_EXECUTION_DEADLINE}) AS execution_deadline_at,j.status AS job_status,j.leased_by,
                    j.lease_token,j.attempt,j.leased_until,clock_timestamp() AS now
                FROM runtime.runs r JOIN runtime.jobs j ON
                  (j.tenant_id,j.workspace_id,j.run_id)=(r.tenant_id,r.workspace_id,r.id)
                WHERE r.tenant_id=:t AND r.workspace_id=:w AND r.id=:r AND j.id=:j
            """),
                        {
                            "t": UUID(lease.tenant_id),
                            "w": UUID(lease.workspace_id),
                            "r": UUID(str(lease.run_id)),
                            "j": UUID(lease.job_id),
                        },
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                row is None
                or row["status"] != "running"
                or row["job_status"] != "leased"
                or (row["leased_by"], str(row["lease_token"]), row["attempt"])
                != (lease.leased_by, lease.lease_token, lease.attempt)
                or row["now"] >= row["leased_until"]
            ):
                return False
            if row["execution_deadline_at"] is None:
                return False
            if row["now"] >= row["execution_deadline_at"]:
                return False
        return True

    async def expire_execution_if_due(self, lease: LeaseIdentity) -> None:
        """Close a due execution only while this worker still owns its fence."""
        from agent_runtime.persistence.execution_repository import is_lease_fence_valid
        from agent_runtime.persistence.run_lifecycle_repository import RunLifecycleRepository

        params = {
            "t": UUID(lease.tenant_id),
            "w": UUID(lease.workspace_id),
            "r": UUID(str(lease.run_id)),
            "j": UUID(lease.job_id),
        }
        async with self._session_factory(lease.tenant_id, lease.workspace_id, None) as session:
            await RunLifecycleRepository().verify_scope_and_lock_share(
                session,
                tenant_id=lease.tenant_id,
                workspace_id=lease.workspace_id,
                is_system_maintenance=True,
            )
            run = (
                (
                    await session.execute(
                        text(
                            f"SELECT status,({EFFECTIVE_EXECUTION_DEADLINE}) AS execution_deadline_at FROM runtime.runs WHERE tenant_id=:t AND workspace_id=:w AND id=:r FOR UPDATE"
                        ),
                        params,
                    )
                )
                .mappings()
                .one_or_none()
            )
            job = (
                (
                    await session.execute(
                        text(
                            "SELECT * FROM runtime.jobs WHERE tenant_id=:t AND workspace_id=:w AND id=:j AND run_id=:r FOR UPDATE"
                        ),
                        params,
                    )
                )
                .mappings()
                .one_or_none()
            )
            now: datetime = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            if (
                run is None
                or run["status"] != "running"
                or job is None
                or not is_lease_fence_valid(
                    job,
                    worker_id=lease.leased_by,
                    lease_token=UUID(lease.lease_token),
                    attempt=lease.attempt,
                    db_now=now,
                )
            ):
                return
            if run["execution_deadline_at"] is not None and now >= run["execution_deadline_at"]:
                await RunLifecycleRepository().cancel_or_expire_run(
                    session,
                    tenant_id=lease.tenant_id,
                    workspace_id=lease.workspace_id,
                    run_id=str(lease.run_id),
                    actor_subject="system:run-supervisor",
                    is_system_maintenance=True,
                )

    async def heartbeat(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        job_id: str,
        worker_id: str,
        lease_token: str,
        lease_duration_seconds: int = 30,
        principal: RuntimePrincipal | None = None,
    ) -> bool:
        """Dedicated connection heartbeat update. Also rechecks live authority if principal given."""
        if principal is not None and principal.session_id is not None:
            verifier = self._verifier or get_parent_session_verifier(self._settings)
            try:
                status_str, _ = verifier.verify_parent_session(
                    session_id=principal.session_id,
                    user_id=principal.user_id,
                )
                if status_str != "OK":
                    logger.warning(
                        "Heartbeat aborted: parent session revoked (%s)",
                        status_str,
                        extra={
                            "tenant_id": tenant_id,
                            "workspace_id": workspace_id,
                            "job_id": job_id,
                            "worker_id": worker_id,
                            "session_status": status_str,
                        },
                    )
                    return False
            except (ConnectionError, TimeoutError, OSError, ValueError, KeyError) as exc:
                logger.warning(
                    "Heartbeat parent session check failed (%s)",
                    type(exc).__name__,
                    extra={
                        "tenant_id": tenant_id,
                        "workspace_id": workspace_id,
                        "job_id": job_id,
                        "worker_id": worker_id,
                        "error_type": type(exc).__name__,
                    },
                )
                return False

        async with self._session_factory(tenant_id, workspace_id, None) as session:
            return await self._repo.extend_lease(
                session,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                job_id=job_id,
                worker_id=worker_id,
                lease_token=lease_token,
                lease_duration_seconds=lease_duration_seconds,
            )

    async def begin_execution(
        self,
        *,
        lease_identity: LeaseIdentity,
        max_wall_time_seconds: int = 180,
        require_grant: bool = False,
        tool_approval_profile: bool = False,
    ) -> tuple[BeginExecutionResult, ExecutionGrant | None, RuntimePrincipal | None]:
        """Verify fence, deadline, decrypt and revalidate execution grant, transition to running."""
        if tool_approval_profile and (self._settings.environment != "test" or not require_grant):
            raise ValueError("Tool approval lifecycle requires test scope and an execution grant")
        t_id = lease_identity.tenant_id
        w_id = lease_identity.workspace_id
        r_id = lease_identity.run_id
        if r_id is None:
            raise LostLeaseError("Run job requires run_id")

        async with self._session_factory(t_id, w_id, None) as session:
            result = await self._repo.begin_execution(
                session,
                tenant_id=t_id,
                workspace_id=w_id,
                job_id=lease_identity.job_id,
                run_id=r_id,
                worker_id=lease_identity.leased_by,
                lease_token=lease_identity.lease_token,
                attempt=lease_identity.attempt,
                max_wall_time_seconds=max_wall_time_seconds,
                **({"tool_approval_profile": True} if tool_approval_profile else {}),
            )
            if result.terminal_event is not None:
                await self._outbox.publish_in_transaction(
                    session,
                    OUTBOX_RUN_EVENTS_TOPIC,
                    f"{t_id}:{w_id}",
                    result.terminal_event.to_wire_envelope(),
                    aggregate_type="run",
                    aggregate_id=r_id,
                    event_id=result.terminal_event.eventId,
                    set_rls=False,
                )
            if result.started_event is not None:
                await self._outbox.publish_in_transaction(
                    session,
                    OUTBOX_RUN_EVENTS_TOPIC,
                    f"{t_id}:{w_id}",
                    result.started_event.to_wire_envelope(),
                    aggregate_type="run",
                    aggregate_id=r_id,
                    event_id=result.started_event.eventId,
                    set_rls=False,
                )

        if not result.success:
            return result, None, None

        # Re-verify grant if present or required
        grant: ExecutionGrant | None = None
        principal: RuntimePrincipal | None = None
        if result.authority_ciphertext is not None:
            try:
                key_bytes = normalize_encryption_key(self._settings.run_execution_key)
                grant = decrypt_execution_grant(
                    result.authority_ciphertext,
                    key_bytes,
                    tenant_id=t_id,
                    workspace_id=w_id,
                    run_id=r_id,
                )
            except (ExecutionGrantError, ValueError, KeyError) as exc:
                logger.warning(
                    "Execution grant decryption/integrity failed (%s)",
                    exc,
                    extra={
                        "tenant_id": t_id,
                        "workspace_id": w_id,
                        "run_id": r_id,
                        "job_id": lease_identity.job_id,
                        "error_type": type(exc).__name__,
                    },
                )
                await self.fail_execution(
                    lease_identity=lease_identity,
                    error_code="execution_authority_denied",
                    closed_reason="authority_denied",
                    message="Execution grant ciphertext corrupted or tampered",
                )
                return (
                    BeginExecutionResult(
                        success=False,
                        started=False,
                        error_code="execution_authority_denied",
                    ),
                    None,
                    None,
                )

            # Check grant expiry
            now_dt = datetime.now(UTC)
            grant_exp = datetime.fromisoformat(grant.authority_expires_at)
            if now_dt >= grant_exp:
                logger.warning(
                    "Execution grant expired at %s",
                    grant.authority_expires_at,
                    extra={
                        "tenant_id": t_id,
                        "workspace_id": w_id,
                        "run_id": r_id,
                        "job_id": lease_identity.job_id,
                        "expired_at": grant.authority_expires_at,
                    },
                )
                await self.fail_execution(
                    lease_identity=lease_identity,
                    error_code="execution_authority_denied",
                    closed_reason="authority_denied",
                    message="Execution grant has expired",
                )
                return (
                    BeginExecutionResult(
                        success=False,
                        started=False,
                        error_code="execution_authority_denied",
                    ),
                    None,
                    None,
                )

            # Re-verify parent session in Redis
            verifier = self._verifier or get_parent_session_verifier(self._settings)
            try:
                status_str, sess_data = verifier.verify_parent_session(
                    session_id=grant.parent_session_id,
                    user_id=grant.user_id,
                )
            except (ConnectionError, TimeoutError, OSError, ValueError, KeyError) as exc:
                logger.warning(
                    "Parent session verification failed (%s)",
                    type(exc).__name__,
                    extra={
                        "tenant_id": t_id,
                        "workspace_id": w_id,
                        "run_id": r_id,
                        "error_type": type(exc).__name__,
                    },
                )
                status_str = "ERROR"

            if status_str != "OK" or not isinstance(sess_data, dict):
                logger.warning(
                    "Parent session is revoked or inactive (%s)",
                    status_str,
                    extra={
                        "tenant_id": t_id,
                        "workspace_id": w_id,
                        "run_id": r_id,
                        "session_status": status_str,
                    },
                )
                await self.fail_execution(
                    lease_identity=lease_identity,
                    error_code="execution_authority_denied",
                    closed_reason="authority_denied",
                    message="Parent application session revoked or inactive",
                )
                return (
                    BeginExecutionResult(
                        success=False,
                        started=False,
                        error_code="execution_authority_denied",
                    ),
                    None,
                    None,
                )

            async with self._session_factory(t_id, w_id, grant.user_id) as authority_session:
                pins_current = await verify_tool_pins(authority_session, grant)
            if not pins_current:
                await self.fail_execution(
                    lease_identity=lease_identity,
                    error_code="execution_authority_denied",
                    closed_reason="authority_denied",
                    message="Invalid tool authority",
                )
                return (
                    BeginExecutionResult(
                        success=False, started=False, error_code="execution_authority_denied"
                    ),
                    None,
                    None,
                )

            principal = RuntimePrincipal(
                subject=grant.subject,
                user_id=grant.user_id,
                tenant_id=grant.tenant_id,
                workspace_id=grant.workspace_id,
                roles=(),  # Revalidated dynamically
                scopes=frozenset(grant.original_scopes),
                session_id=grant.parent_session_id,
                token_scopes=frozenset(grant.original_scopes),
                token_expires_at=grant_exp.timestamp(),
            )
        elif require_grant:
            logger.warning("Execution grant required but absent on run %s", r_id)
            await self.fail_execution(
                lease_identity=lease_identity,
                error_code="execution_authority_denied",
                closed_reason="authority_denied",
                message="Execution grant missing",
            )
            return (
                BeginExecutionResult(
                    success=False,
                    started=False,
                    error_code="execution_authority_denied",
                ),
                None,
                None,
            )

        return result, grant, principal

    async def complete_execution(
        self,
        *,
        lease_identity: LeaseIdentity,
    ) -> ExecutionDisposition:
        """Mark run succeeded and job done in a single atomic transaction under fence."""
        r_id = lease_identity.run_id
        if r_id is None:
            raise LostLeaseError("Run job requires run_id")

        async with self._session_factory(
            lease_identity.tenant_id, lease_identity.workspace_id, None
        ) as session:
            event = await self._repo.complete_execution(
                session,
                tenant_id=lease_identity.tenant_id,
                workspace_id=lease_identity.workspace_id,
                job_id=lease_identity.job_id,
                run_id=r_id,
                worker_id=lease_identity.leased_by,
                lease_token=lease_identity.lease_token,
                attempt=lease_identity.attempt,
            )
            if event is not None:
                await self._outbox.publish_in_transaction(
                    session,
                    OUTBOX_RUN_EVENTS_TOPIC,
                    f"{lease_identity.tenant_id}:{lease_identity.workspace_id}",
                    event.to_wire_envelope(),
                    aggregate_type="run",
                    aggregate_id=r_id,
                    event_id=event.eventId,
                    set_rls=False,
                )

        return ExecutionDisposition(
            disposition=ExecutionDispositionType.COMPLETED
            if event is not None
            else ExecutionDispositionType.DENIED,
            lease_identity=lease_identity,
            error_code=None if event is not None else "execution_deadline_exceeded",
            terminal=True,
        )

    async def finalize_result(
        self,
        *,
        lease: LeaseIdentity,
        principal: RuntimePrincipal,
        verified: VerifiedFinalization | VerifiedToolFinalization,
    ) -> ExecutionDisposition:
        """The sole production success writer; END alone never grants success."""
        if isinstance(verified, VerifiedToolFinalization) and self._settings.environment != "test":
            raise LostLeaseError("Tool result finalization profile is disabled")
        if (principal.tenant_id, principal.workspace_id) != (lease.tenant_id, lease.workspace_id):
            raise LostLeaseError("Result principal scope mismatch")
        await self.revalidate_authority(principal)
        try:
            async with self._session_factory(
                lease.tenant_id, lease.workspace_id, principal.user_id
            ) as session:
                event = await RunResultRepository().activate(
                    session,
                    lease=lease,
                    principal=principal,
                    verified=verified,
                )
                if event is not None:
                    await self._outbox.publish_in_transaction(
                        session,
                        OUTBOX_RUN_EVENTS_TOPIC,
                        f"{lease.tenant_id}:{lease.workspace_id}",
                        event.to_wire_envelope(),
                        aggregate_type="run",
                        aggregate_id=str(lease.run_id),
                        event_id=event.eventId,
                        set_rls=False,
                    )
                outcome: str = (
                    await session.execute(
                        text(
                            "SELECT status FROM runtime.runs WHERE tenant_id=:t AND workspace_id=:w AND id=:r"
                        ),
                        {
                            "t": UUID(lease.tenant_id),
                            "w": UUID(lease.workspace_id),
                            "r": UUID(str(lease.run_id)),
                        },
                    )
                ).scalar_one()
        except (
            SQLAlchemyError,
            RuntimeDatabaseUnavailable,
            OSError,
            TimeoutError,
            asyncio.CancelledError,
        ):
            # A failed COMMIT ACK is ambiguous. Confirm the exact terminal
            # receipt using a new scoped session; never rerun generation.
            confirmation = asyncio.create_task(
                self._confirm_result(lease=lease, principal=principal, verified=verified)
            )
            while True:
                try:
                    matched = await asyncio.shield(confirmation)
                    break
                except asyncio.CancelledError:
                    if confirmation.done():
                        matched = confirmation.result()
                        break
            if not matched:
                raise
            outcome = "succeeded"
        return ExecutionDisposition(
            disposition=ExecutionDispositionType.COMPLETED
            if outcome == "succeeded"
            else ExecutionDispositionType.DENIED,
            lease_identity=lease,
            terminal=True,
            error_code=None if outcome == "succeeded" else "execution_deadline_exceeded",
        )

    async def _confirm_result(
        self,
        *,
        lease: LeaseIdentity,
        principal: RuntimePrincipal,
        verified: VerifiedFinalization | VerifiedToolFinalization,
    ) -> bool:
        """Read exact committed success within its own budget, without execution or writes."""
        async with (
            asyncio.timeout(self._settings.run_supervision_lookup_timeout_seconds),
            self._session_factory(
                lease.tenant_id, lease.workspace_id, principal.user_id
            ) as confirmation,
        ):
            actual = (
                (
                    await confirmation.execute(
                        text("""
                    SELECT r.status,r.output_ref,r.output_sha256,r.output_size_bytes,
                           r.output_message_id,r.conversation_id,j.status AS job_status,
                           j.lease_token,j.leased_until
                    FROM runtime.runs r JOIN runtime.jobs j ON
                      (j.tenant_id,j.workspace_id,j.run_id)=(r.tenant_id,r.workspace_id,r.id)
                    WHERE r.tenant_id=:t AND r.workspace_id=:w AND r.id=:r AND j.id=:j
                """),
                        {
                            "t": UUID(lease.tenant_id),
                            "w": UUID(lease.workspace_id),
                            "r": UUID(str(lease.run_id)),
                            "j": UUID(lease.job_id),
                        },
                    )
                )
                .mappings()
                .one_or_none()
            )
            return not (
                actual is None
                or actual["status"] != "succeeded"
                or actual["job_status"] != "done"
                or actual["lease_token"] is not None
                or actual["leased_until"] is not None
                or (actual["conversation_id"] is not None and actual["output_message_id"] is None)
                or (actual["output_ref"], actual["output_sha256"], actual["output_size_bytes"])
                != (verified.output.ref, verified.output.sha256, verified.output.size_bytes)
            )

    async def fail_execution(
        self,
        *,
        lease_identity: LeaseIdentity,
        error_code: str,
        closed_reason: str = "execution_failed",
        message: str | None = None,
    ) -> ExecutionDisposition:
        """Mark run failed and job dead under fence with sanitized error code."""
        r_id = lease_identity.run_id
        if r_id is None:
            raise LostLeaseError("Run job requires run_id")

        try:
            async with self._session_factory(
                lease_identity.tenant_id, lease_identity.workspace_id, None
            ) as session:
                event = await self._repo.fail_execution(
                    session,
                    tenant_id=lease_identity.tenant_id,
                    workspace_id=lease_identity.workspace_id,
                    job_id=lease_identity.job_id,
                    run_id=r_id,
                    worker_id=lease_identity.leased_by,
                    lease_token=lease_identity.lease_token,
                    attempt=lease_identity.attempt,
                    error_code=error_code,
                    closed_reason=closed_reason,
                )
                await self._outbox.publish_in_transaction(
                    session,
                    OUTBOX_RUN_EVENTS_TOPIC,
                    f"{lease_identity.tenant_id}:{lease_identity.workspace_id}",
                    event.to_wire_envelope(),
                    aggregate_type="run",
                    aggregate_id=r_id,
                    event_id=event.eventId,
                    set_rls=False,
                )
        except LostLeaseError:
            logger.warning("Stale worker failed to update terminal failure due to lost lease fence")
            return ExecutionDisposition(
                disposition=ExecutionDispositionType.LOST_LEASE,
                lease_identity=lease_identity,
                error_code="lost_lease",
                message="Worker lost lease fence",
                terminal=False,
            )

        return ExecutionDisposition(
            disposition=ExecutionDispositionType.DENIED
            if error_code == "execution_authority_denied"
            else ExecutionDispositionType.BLOCKED_UNKNOWN,
            lease_identity=lease_identity,
            error_code=error_code,
            message=message,
            terminal=True,
        )

    async def schedule_retry(
        self,
        *,
        lease_identity: LeaseIdentity,
        error_code: str = "execution_backend_unavailable",
        message: str | None = None,
        max_attempts: int = 3,
    ) -> ExecutionDisposition:
        """Schedule retry with exponential backoff and jitter if attempt < max_attempts."""
        r_id = lease_identity.run_id
        if r_id is None:
            raise LostLeaseError("Run job requires run_id")

        base_delay = min(
            DEFAULT_RETRY_BACKOFF_BASE**lease_identity.attempt,
            DEFAULT_MAX_RETRY_BACKOFF_SECONDS,
        )
        jitter = random.uniform(0.0, MAX_JITTER_SECONDS)
        delay = base_delay + jitter

        async with self._session_factory(
            lease_identity.tenant_id, lease_identity.workspace_id, None
        ) as session:
            scheduled = await self._repo.schedule_retry(
                session,
                tenant_id=lease_identity.tenant_id,
                workspace_id=lease_identity.workspace_id,
                job_id=lease_identity.job_id,
                run_id=r_id,
                worker_id=lease_identity.leased_by,
                lease_token=lease_identity.lease_token,
                attempt=lease_identity.attempt,
                delay_seconds=delay,
                max_attempts=max_attempts,
                outbox_publisher=self._outbox,
            )

        if scheduled is None:
            return ExecutionDisposition(
                disposition=ExecutionDispositionType.BLOCKED_UNKNOWN, lease_identity=lease_identity,
                error_code="execution_backend_unavailable", terminal=False,
                message="Tool operation requires recovery",
            )
        if not scheduled:
            return ExecutionDisposition(
                disposition=ExecutionDispositionType.BLOCKED_UNKNOWN,
                lease_identity=lease_identity,
                error_code="attempts_exhausted",
                message="Max claim attempts exhausted",
                terminal=True,
            )

        return ExecutionDisposition(
            disposition=ExecutionDispositionType.RETRY_SCHEDULED,
            lease_identity=lease_identity,
            error_code=error_code,
            message=message,
            retry_delay_seconds=delay,
            terminal=False,
        )

    async def reclaim_expired_leases(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        max_attempts: int = 3,
    ) -> int:
        """Sweep expired leased jobs in the workspace."""
        async with self._session_factory(tenant_id, workspace_id, None) as session:
            return await self._repo.reclaim_expired_leases(
                session,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                max_attempts=max_attempts,
                outbox_publisher=self._outbox,
            )
