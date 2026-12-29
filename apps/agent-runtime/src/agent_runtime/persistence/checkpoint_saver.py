"""PostgreSQL-backed custom BaseCheckpointSaver with active lease fencing and head CAS (DEC-07 D7-06)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

from agent_contracts.compaction_spec import (
    CompactionRequest,
    CompactionValidationError,
    ContextCompactionState,
)
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    PendingWrite,
    create_checkpoint,
    get_checkpoint_id,
    writes_sort_key,
)
from platform_common.execution import EFFECTIVE_EXECUTION_DEADLINE, LeaseIdentity
from platform_common.runtime_keys import RuntimeKeyResolverPort
from sqlalchemy import text
from sqlalchemy.engine import CursorResult, RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agent_runtime.persistence.checkpoint_crypto import (
    GRAPH_VERSION,
    MAX_RUN_STORAGE_BYTES,
    MAX_SNAPSHOTS_PER_RUN,
    MAX_WRITES_PER_CALL,
    MAX_WRITES_TOTAL_CIPHERTEXT_PER_CALL,
    SERIALIZER_VERSION,
    CheckpointCorruptError,
    CheckpointKeyring,
    CheckpointKeyUnavailableError,
    CheckpointLimitExceededError,
    decrypt_checkpoint_payload,
    decrypt_write_value,
    encrypt_checkpoint_payload,
    encrypt_write_value,
    get_checkpoint_serializer,
)
from agent_runtime.persistence.checkpoint_scope import bind_checkpoint_scope
from agent_runtime.persistence.compaction_attempts import (
    COMPACTION_CHANNEL,
    AttemptIdentity,
    ReservationRecipe,
    ReservationUnknownError,
    read_state,
    reserve_in_state,
)
from agent_runtime.persistence.database import scoped_session
from agent_runtime.persistence.execution_repository import (
    LostLeaseError,
    RunAlreadyTerminalError,
    is_lease_fence_valid,
)

logger = logging.getLogger(__name__)

SessionFactory = Callable[[str, str, str | None], AbstractAsyncContextManager[AsyncSession]]
LIST_CAP_LIMIT: Final[int] = 100


class CheckpointConflictError(Exception):
    """Parent checkpoint mismatch, concurrent head CAS conflict, or conflicting write payload."""


class CheckpointIncompatibleError(Exception):
    """Checkpoint was created with an incompatible graph version or serializer version."""


def _run_scope(lease: LeaseIdentity) -> tuple[str, str, str]:
    if lease.run_id is None:
        raise LostLeaseError("Checkpoint operations require a run lease")
    return lease.tenant_id, lease.workspace_id, lease.run_id


def parse_thread_id(thread_id: str) -> tuple[str, str, str]:
    """Parse canonical thread ID: tenant:<uuid>:workspace:<uuid>:run:<uuid>."""
    parts = thread_id.split(":")
    if len(parts) != 6 or parts[0] != "tenant" or parts[2] != "workspace" or parts[4] != "run":
        raise ValueError(
            f"Invalid thread_id format '{thread_id}'. Expected 'tenant:<uuid>:workspace:<uuid>:run:<uuid>'"
        )
    try:
        t = str(UUID(parts[1]))
        w = str(UUID(parts[3]))
        r = str(UUID(parts[5]))
        return t, w, r
    except ValueError as exc:
        raise ValueError(f"Invalid UUID in thread_id '{thread_id}': {exc}") from exc


def build_thread_id(*, tenant_id: str, workspace_id: str, run_id: str) -> str:
    """Format canonical thread ID."""
    return f"tenant:{UUID(tenant_id)}:workspace:{UUID(workspace_id)}:run:{UUID(run_id)}"


class PostgresCheckpointSaver(BaseCheckpointSaver[int]):
    """Custom BaseCheckpointSaver executing on PostgreSQL with full lease fencing, RLS, and head CAS.

    Guarantees:
    - Same physical transaction for snapshot, reference, head CAS, and quota update.
    - Active worker lease fence verified before every write.
    - Monotonic run head pointer (runs.active_checkpoint_id, checkpoint_revision).
    - Client selection of arbitrary checkpoint IDs is disallowed on resume.
    - Explicit fail-closed denials for sync methods, deletion, and cross-thread access.
    """

    def __init__(
        self,
        *,
        session_factory: SessionFactory = scoped_session,
        keyring: CheckpointKeyring | None = None,
        lease_identity: LeaseIdentity | None = None,
        key_resolver: RuntimeKeyResolverPort | None = None,
        primary_key_id: str | None = None,
    ) -> None:
        super().__init__(serde=get_checkpoint_serializer())
        self._session_factory = session_factory
        self._keyring = keyring
        self._lease_identity = lease_identity
        self._key_resolver = key_resolver
        self._primary_key_id = primary_key_id
        # LangGraph 1.2.19 can schedule ordinary pending writes concurrently
        # with the next snapshot even with durability="sync". Preserve call
        # order inside one invocation; PostgreSQL still owns fence/head CAS
        # across independent savers, workers and processes.
        self._write_lock = asyncio.Lock()
        self._authority_check: Callable[[], Awaitable[None]] | None = None

    def require_current_authority(self, check: Callable[[], Awaitable[None]]) -> None:
        """Bind the current invocation's trusted authority check, never graph state input."""
        self._authority_check = check

    async def _recheck_authority(self) -> None:
        if self._authority_check is not None:
            await self._authority_check()

    def bind_lease(self, lease_identity: LeaseIdentity) -> PostgresCheckpointSaver:
        """Return a copy or new instance bound to the active worker lease identity."""
        return PostgresCheckpointSaver(
            session_factory=self._session_factory,
            keyring=self._keyring,
            lease_identity=lease_identity,
            key_resolver=self._key_resolver,
            primary_key_id=self._primary_key_id,
        )

    def _resolve_keyring(self) -> CheckpointKeyring:
        if self._key_resolver is not None:
            if not self._primary_key_id:
                raise CheckpointKeyUnavailableError(
                    "A primary checkpoint key reference is required"
                )
            return CheckpointKeyring(
                primary_key=self._resolve_scoped_key(self._primary_key_id),
                primary_key_id=self._primary_key_id,
            )
        if self._keyring is not None:
            return self._keyring
        raise CheckpointKeyUnavailableError("A scoped checkpoint keyring must be provided")

    def _resolve_key(self, key_id: str | None = None) -> bytes:
        if self._key_resolver is not None:
            reference = key_id or self._primary_key_id
            if not reference:
                raise CheckpointKeyUnavailableError("A checkpoint key reference is required")
            return self._resolve_scoped_key(reference)
        kr = self._resolve_keyring()
        if key_id is not None:
            return kr.resolve_key(key_id)
        return kr.primary_key

    def _resolve_scoped_key(self, key_id: str) -> bytes:
        lease = self._lease_identity
        if lease is None or self._key_resolver is None:
            raise CheckpointKeyUnavailableError(
                "A trusted scope and runtime key resolver are required"
            )
        try:
            key = self._key_resolver.resolve(
                service="agent-runtime",
                tenant_id=UUID(lease.tenant_id),
                workspace_id=UUID(lease.workspace_id),
                purpose="runtime_execution",
                key_id=key_id,
            )
        except LookupError:
            raise CheckpointKeyUnavailableError(
                "Checkpoint key is unavailable in this scope"
            ) from None
        if len(key) != 32:
            raise CheckpointKeyUnavailableError("Checkpoint key must contain 32 bytes")
        return key

    def _trusted_lease(self, thread_id: str, configurable: dict[str, Any]) -> LeaseIdentity:
        lease = self._lease_identity
        if lease is None or configurable.get("lease_identity", lease) != lease:
            raise LostLeaseError("A bound trusted worker lease is required")
        tenant_id, workspace_id, run_id = parse_thread_id(thread_id)
        if (lease.tenant_id, lease.workspace_id, lease.run_id) != (tenant_id, workspace_id, run_id):
            raise LostLeaseError("Checkpoint thread is outside the bound lease scope")
        return lease

    # -----------------------------------------------------------------------
    # Async Interface (LangGraph 4.3.1 Contract)
    # -----------------------------------------------------------------------

    @asynccontextmanager
    async def _checkpoint_session(self, lease: LeaseIdentity) -> AsyncIterator[AsyncSession]:
        tenant, workspace, _ = _run_scope(lease)
        async with self._session_factory(tenant, workspace, None) as session:
            await bind_checkpoint_scope(session, lease)
            yield session

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        """Fetch checkpoint tuple matching config (or active head if checkpoint_id not specified)."""
        await self._recheck_authority()
        configurable = config.get("configurable", {})
        thread_id = configurable.get("thread_id")
        if not thread_id:
            raise ValueError("Config missing required 'thread_id'")

        lease = self._trusted_lease(thread_id, configurable)

        tenant_id, workspace_id, run_id = parse_thread_id(thread_id)
        checkpoint_ns = configurable.get("checkpoint_ns", "")
        if checkpoint_ns != "":
            raise ValueError(
                f"Checkpoint namespace '{checkpoint_ns}' not supported; single_turn_v1 requires ''"
            )

        target_checkpoint_id = get_checkpoint_id(config)
        is_head_query = target_checkpoint_id is None
        head_revision: int | None = None

        async with self._checkpoint_session(lease) as session:
            job_res = await session.execute(
                text(
                    "SELECT id, status, leased_by, lease_token, attempt, leased_until, "
                    "clock_timestamp() AS db_now FROM runtime.jobs "
                    "WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id "
                    "AND run_id = :run_id AND id = :job_id AND job_type = 'run'"
                ),
                {
                    "tenant_id": tenant_id,
                    "workspace_id": workspace_id,
                    "run_id": run_id,
                    "job_id": lease.job_id,
                },
            )
            job = job_res.mappings().one_or_none()
            if job is None or not is_lease_fence_valid(
                dict(job),
                worker_id=lease.leased_by,
                lease_token=UUID(lease.lease_token),
                attempt=lease.attempt,
                db_now=job["db_now"],
            ):
                raise LostLeaseError("Active lease required to read checkpoints")
            run_res = await session.execute(
                text(
                    f"SELECT active_checkpoint_id, checkpoint_revision, status, ({EFFECTIVE_EXECUTION_DEADLINE}) AS execution_deadline_at, "
                    "clock_timestamp() AS db_now FROM runtime.runs "
                    "WHERE id = :run_id AND tenant_id = :tenant_id AND workspace_id = :workspace_id"
                ),
                {"run_id": run_id, "tenant_id": tenant_id, "workspace_id": workspace_id},
            )
            run_row = run_res.mappings().one_or_none()
            if (
                run_row is None
                or run_row["status"] != "running"
                or run_row["execution_deadline_at"] is None
                or run_row["execution_deadline_at"] <= run_row["db_now"]
            ):
                raise LostLeaseError("An active running execution is required to read checkpoints")
            if is_head_query:
                if (
                    run_row["active_checkpoint_id"] is None
                    and int(run_row["checkpoint_revision"]) == 0
                ):
                    return None
                if (
                    run_row["active_checkpoint_id"] is None
                    or int(run_row["checkpoint_revision"]) == 0
                ):
                    raise CheckpointCorruptError("Inconsistent checkpoint head and revision")
                target_checkpoint_id = str(run_row["active_checkpoint_id"])
                head_revision = int(run_row["checkpoint_revision"])

            if target_checkpoint_id is None:
                raise CheckpointCorruptError("Checkpoint identity is missing")

            snapshot = await self._read_snapshot(
                session, lease, target_checkpoint_id, head_revision
            )
            if snapshot is None:
                return None
            parent_id, payload = snapshot

            # Load pending writes
            writes_res = await session.execute(
                text(
                    "SELECT task_id, task_path, idx, channel, value_ciphertext, key_id, value_sha256 "
                    "FROM runtime.graph_checkpoint_writes "
                    "WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id "
                    "AND run_id = :run_id AND checkpoint_id = :checkpoint_id "
                    "ORDER BY task_path, task_id, idx"
                ),
                {
                    "tenant_id": tenant_id,
                    "workspace_id": workspace_id,
                    "run_id": run_id,
                    "checkpoint_id": target_checkpoint_id,
                },
            )
            write_rows = writes_res.mappings().all()

            pending_items = []
            for w in write_rows:
                w_key = self._resolve_key(w["key_id"])
                val = decrypt_write_value(
                    bytes(w["value_ciphertext"]),
                    w_key,
                    expected_sha256=str(w["value_sha256"]),
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    run_id=run_id,
                    checkpoint_id=target_checkpoint_id,
                    task_id=str(w["task_id"]),
                    idx=int(w["idx"]),
                )
                pending_items.append(
                    (str(w["task_path"]), str(w["task_id"]), int(w["idx"]), str(w["channel"]), val)
                )

            pending_items.sort(key=lambda item: writes_sort_key(item[0], item[1], item[2]))
            pending_writes: list[PendingWrite] = [
                (item[1], item[3], item[4]) for item in pending_items
            ]

            parent_config: RunnableConfig | None = (
                {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": "",
                        "checkpoint_id": str(parent_id),
                    }
                }
                if parent_id
                else None
            )

            return CheckpointTuple(
                config={
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": "",
                        "checkpoint_id": target_checkpoint_id,
                    }
                },
                checkpoint=payload["checkpoint"],
                metadata=payload.get("metadata", {}),
                parent_config=parent_config,
                pending_writes=pending_writes,
            )

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        async with self._write_lock:
            await self._recheck_authority()
            return await self._aput(config, checkpoint, metadata, new_versions)

    async def _aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        """Atomically persist snapshot, reference, head CAS and storage quota under active lease fence."""
        configurable = config.get("configurable", {})
        thread_id = configurable.get("thread_id")
        if not thread_id:
            raise ValueError("Config missing required 'thread_id'")

        checkpoint_ns = configurable.get("checkpoint_ns", "")
        if checkpoint_ns != "":
            raise ValueError(
                f"Checkpoint namespace '{checkpoint_ns}' not supported; single_turn_v1 requires ''"
            )

        parent_checkpoint_id = configurable.get("checkpoint_id")

        lease = self._trusted_lease(thread_id, configurable)

        encrypted = self._encrypt_snapshot(lease, checkpoint, metadata, new_versions)
        async with self._checkpoint_session(lease) as session:
            run_row = await self._lock_run(session, lease)
            return await self._persist_snapshot(
                session, lease, run_row, thread_id, parent_checkpoint_id, checkpoint, encrypted
            )

    async def _read_snapshot(
        self,
        session: AsyncSession,
        lease: LeaseIdentity,
        target_checkpoint_id: str,
        head_revision: int | None,
    ) -> tuple[str | None, dict[str, Any]] | None:
        tenant_id, workspace_id, run_id = _run_scope(lease)
        chk_res = await session.execute(
            text(
                "SELECT checkpoint_id, parent_checkpoint_id, graph_version, serializer_version, revision, "
                "payload_ciphertext, key_id, payload_sha256 "
                "FROM runtime.graph_checkpoints "
                "WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id "
                "AND run_id = :run_id AND checkpoint_id = :checkpoint_id"
            ),
            {
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "run_id": run_id,
                "checkpoint_id": target_checkpoint_id,
            },
        )
        chk_row = chk_res.mappings().one_or_none()
        if chk_row is None:
            if head_revision is not None:
                raise CheckpointCorruptError(
                    f"Active checkpoint '{target_checkpoint_id}' referenced by run head not found in database"
                )
            return None

        if chk_row["graph_version"] != GRAPH_VERSION:
            raise CheckpointIncompatibleError(
                f"Incompatible graph version '{chk_row['graph_version']}', expected '{GRAPH_VERSION}'"
            )
        if chk_row["serializer_version"] != SERIALIZER_VERSION:
            raise CheckpointIncompatibleError("Incompatible checkpoint serializer version")
        if head_revision is not None and int(chk_row["revision"]) != head_revision:
            raise CheckpointCorruptError("Checkpoint head revision does not match snapshot")

        key = self._resolve_key(chk_row["key_id"])
        payload = decrypt_checkpoint_payload(
            bytes(chk_row["payload_ciphertext"]),
            key,
            expected_sha256=str(chk_row["payload_sha256"]),
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            run_id=run_id,
            checkpoint_id=target_checkpoint_id,
        )

        if payload["checkpoint"]["id"] != target_checkpoint_id:
            raise CheckpointCorruptError("Snapshot identity mismatch")
        return chk_row["parent_checkpoint_id"], payload

    def _encrypt_snapshot(
        self,
        lease: LeaseIdentity,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
        reservation_digest: str | None = None,
        reservation_recipe: ReservationRecipe | None = None,
    ) -> tuple[bytes, str, str]:
        tenant_id, workspace_id, run_id = _run_scope(lease)
        checkpoint_id = checkpoint["id"]
        keyring = self._resolve_keyring()
        key = keyring.primary_key
        key_id = keyring.primary_key_id

        snapshot_payload: dict[str, Any] = {
            "checkpoint": checkpoint,
            "metadata": metadata,
            "new_versions": new_versions,
        }
        if reservation_digest is not None:
            snapshot_payload["reservation_digest"] = reservation_digest
        if reservation_recipe is not None:
            snapshot_payload["reservation_recipe_v1"] = reservation_recipe.model_dump(mode="json")
        return encrypt_checkpoint_payload(
            snapshot_payload,
            key,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            run_id=run_id,
            checkpoint_id=checkpoint_id,
            key_id=key_id,
        )

    async def _lock_run(self, session: AsyncSession, lease: LeaseIdentity) -> RowMapping:
        tenant_id, workspace_id, run_id = _run_scope(lease)
        # 1. Lock hierarchy: workspace SHARE -> run FOR UPDATE -> job FOR UPDATE
        await session.execute(
            text(
                "SELECT 1 FROM iam.workspaces WHERE id = :workspace_id AND tenant_id = :tenant_id FOR SHARE"
            ),
            {"workspace_id": workspace_id, "tenant_id": tenant_id},
        )

        run_res = await session.execute(
            text(
                f"SELECT id, status, ({EFFECTIVE_EXECUTION_DEADLINE}) AS execution_deadline_at, initiated_by, agent_version_id, authority_expires_at, "
                "conversation_id, created_at, active_checkpoint_id, checkpoint_revision, checkpoint_storage_bytes "
                "FROM runtime.runs "
                "WHERE id = :run_id AND tenant_id = :tenant_id AND workspace_id = :workspace_id "
                "FOR UPDATE"
            ),
            {"run_id": run_id, "tenant_id": tenant_id, "workspace_id": workspace_id},
        )
        run_row = run_res.mappings().one_or_none()
        if run_row is None:
            raise ValueError(f"Run {run_id} not found")

        if run_row["status"] in ("succeeded", "failed", "cancelled", "timed_out"):
            raise RunAlreadyTerminalError(f"Run {run_id} is already terminal ({run_row['status']})")
        if run_row["status"] != "running":
            raise LostLeaseError("Checkpoint writes require a running run")

        job_res = await session.execute(
            text(
                "SELECT id, status, leased_by, lease_token, attempt, leased_until "
                "FROM runtime.jobs "
                "WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND run_id = :run_id AND job_type = 'run' "
                "FOR UPDATE"
            ),
            {"tenant_id": tenant_id, "workspace_id": workspace_id, "run_id": run_id},
        )
        job_row = job_res.mappings().one_or_none()
        if job_row is None:
            raise LostLeaseError(f"No run job found for run {run_id}")

        if str(job_row["id"]) != lease.job_id:
            raise LostLeaseError("Job does not match bound lease")

        # 2. Verify active lease fence
        db_now: datetime = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
        if run_row["execution_deadline_at"] is None or run_row["execution_deadline_at"] <= db_now:
            raise LostLeaseError("Execution deadline has expired")
        if not is_lease_fence_valid(
            dict(job_row),
            worker_id=lease.leased_by,
            lease_token=UUID(lease.lease_token),
            attempt=lease.attempt,
            db_now=db_now,
        ):
            raise LostLeaseError("Worker lease fence check failed at checkpoint boundary")

        return run_row

    async def _check_carried_state(
        self,
        session: AsyncSession,
        lease: LeaseIdentity,
        run_row: RowMapping,
        checkpoint: Checkpoint,
    ) -> None:
        """Ordinary graph writes may neither initialize nor reset a reservation ledger."""
        head = run_row["active_checkpoint_id"]
        parent: dict[str, Any] = {}
        if head is not None:
            snapshot = await self._read_snapshot(
                session, lease, head, run_row["checkpoint_revision"]
            )
            if snapshot is None:
                raise CheckpointCorruptError("Missing checkpoint parent")
            parent = snapshot[1]["checkpoint"]
        for key in ("channel_values", "channel_versions"):
            before = parent.get(key, {})
            after = cast(dict[str, Any], checkpoint.get(key, {}))
            if (COMPACTION_CHANNEL in before) != (COMPACTION_CHANNEL in after) or (
                before.get(COMPACTION_CHANNEL) != after.get(COMPACTION_CHANNEL)
            ):
                raise CheckpointConflictError("Graph writer changed protected compaction state")
        if COMPACTION_CHANNEL in checkpoint["channel_values"]:
            read_state(checkpoint["channel_values"])

    async def reserve_attempt(self, request: CompactionRequest) -> CompactionRequest:
        """Return pinned planner input only after durable reservation or verified replay."""
        lease = self._lease_identity
        if lease is None:
            raise LostLeaseError("Reservation requires a bound worker")
        request = CompactionRequest.model_validate_json(request.model_dump_json())
        context = request.context
        if (str(context.scope.tenant_id), str(context.scope.workspace_id), context.run_ref) != (
            lease.tenant_id,
            lease.workspace_id,
            lease.run_id,
        ):
            raise LostLeaseError("Compaction scope differs from worker lease")
        identity = AttemptIdentity.from_request(request)
        async with self._write_lock:
            await self._recheck_authority()
            result = None
            try:
                async with self._checkpoint_session(lease) as session:
                    result = await self._reserve_locked(
                        session, lease, request, identity, resolve_only=False
                    )
                return result
            except Exception:
                if result is None:
                    raise
            # The transaction body completed, but COMMIT acknowledgement did not.
            # A fresh scoped transaction can confirm the receipt, never create it.
            try:
                await self._recheck_authority()
                async with self._checkpoint_session(lease) as session:
                    return await self._reserve_locked(
                        session, lease, request, identity, resolve_only=True
                    )
            except Exception:  # noqa: BLE001 - no definitive result after lost commit ACK
                raise ReservationUnknownError("Reservation commit unknown") from None

    async def _reserve_locked(
        self,
        session: AsyncSession,
        lease: LeaseIdentity,
        request: CompactionRequest,
        identity: AttemptIdentity,
        *,
        resolve_only: bool,
        locked_run: RowMapping | None = None,
        expires_at: datetime | None = None,
        message_sources: dict[UUID, tuple[str, str]] | None = None,
    ) -> CompactionRequest:
        run = locked_run if locked_run is not None else await self._lock_run(session, lease)
        head = run["active_checkpoint_id"]
        if not head or not run["checkpoint_revision"]:
            raise CheckpointConflictError("Reservation requires an existing checkpoint")
        if (str(run["initiated_by"]), str(run["agent_version_id"])) != (
            str(request.context.scope.user_id),
            request.context.agent_version_ref,
        ):
            raise LostLeaseError("Compaction user or agent differs from run")
        guard_result = await session.execute(
            text(
                "SELECT clock_timestamp() AS db_now, EXISTS ("
                "SELECT 1 FROM runtime.graph_checkpoint_writes WHERE tenant_id = :tenant "
                "AND workspace_id = :workspace AND run_id = :run AND checkpoint_id = :head"
                ") AS pending"
            ),
            {
                "tenant": lease.tenant_id,
                "workspace": lease.workspace_id,
                "run": lease.run_id,
                "head": head,
            },
        )
        guards = guard_result.mappings().one()
        if guards["pending"]:
            raise CompactionValidationError("unsafe_boundary")
        if (
            not run["authority_expires_at"]
            or run["authority_expires_at"] <= guards["db_now"]
            or datetime.fromisoformat(request.source_valid_until.upper()) <= guards["db_now"]
        ):
            raise CompactionValidationError("source_invalid")

        snapshot = await self._read_snapshot(session, lease, head, run["checkpoint_revision"])
        if snapshot is None:
            raise CheckpointCorruptError("Missing reservation head")
        parent, payload = snapshot
        current: Checkpoint = payload["checkpoint"]
        state = read_state(current["channel_values"])
        expected = request.expected_head
        if state.context_revision != expected.context_revision:
            raise CheckpointConflictError("Stale context revision")
        resume = bool(
            state.attempt_receipts and state.attempt_receipts[-1].request_id == request.request_id
        )
        if resume:
            if (
                expected.checkpoint_ref not in (parent, head)
                or payload.get("reservation_digest") != identity.pinned_digest
                or state.attempt_receipts[-1] != identity.receipt
            ):
                raise CheckpointConflictError("Stale or conflicting reservation")
        elif resolve_only or expected.checkpoint_ref != head:
            raise CheckpointConflictError("Reservation head changed")
        state, request = reserve_in_state(state, request, identity.receipt, resume=resume)
        if not resume:
            recipe = (
                ReservationRecipe.from_request(request, message_sources)
                if message_sources is not None
                else None
            )
            head = await self._write_context(
                session,
                lease,
                run,
                payload,
                state,
                reservation_digest=identity.pinned_digest,
                reservation_recipe=recipe,
                expires_at=expires_at,
            )
        return request.model_copy(
            update={"expected_head": expected.model_copy(update={"checkpoint_ref": head})}
        )

    async def _write_context(
        self,
        session: AsyncSession,
        lease: LeaseIdentity,
        run: RowMapping,
        payload: dict[str, Any],
        state: ContextCompactionState,
        *,
        reservation_digest: str | None = None,
        reservation_recipe: ReservationRecipe | None = None,
        expires_at: datetime | None = None,
    ) -> str:
        """Append a context-only checkpoint without advancing graph tasks."""
        _, _, run_id = _run_scope(lease)
        current: Checkpoint = payload["checkpoint"]
        head = current["id"]
        metadata = payload["metadata"]
        # Keep the same execution step, next tasks, interrupt markers and versions seen.
        fresh = create_checkpoint(current, None, metadata["step"])
        if fresh["id"] <= head:
            raise CheckpointConflictError("Checkpoint identity did not advance")
        next_checkpoint = current.copy()
        next_checkpoint["id"] = fresh["id"]
        next_checkpoint["ts"] = fresh["ts"]
        highest_version = 0
        for existing in current["channel_versions"].values():
            if type(existing) is not int or existing < 0:
                raise CheckpointIncompatibleError("Expected integer channel versions")
            highest_version = max(highest_version, existing)
        version = self.get_next_version(highest_version, None)
        next_checkpoint["channel_values"] = {
            **current["channel_values"],
            COMPACTION_CHANNEL: state.model_dump(mode="json"),
        }
        next_checkpoint["channel_versions"] = {
            **current["channel_versions"],
            COMPACTION_CHANNEL: version,
        }
        encrypted = self._encrypt_snapshot(
            lease,
            next_checkpoint,
            metadata,
            {COMPACTION_CHANNEL: version},
            reservation_digest,
            reservation_recipe,
        )
        thread = build_thread_id(
            tenant_id=lease.tenant_id,
            workspace_id=lease.workspace_id,
            run_id=run_id,
        )
        await self._persist_snapshot(
            session,
            lease,
            run,
            thread,
            head,
            next_checkpoint,
            encrypted,
            context_update=True,
            expires_at=expires_at,
        )
        return fresh["id"]

    async def _persist_snapshot(
        self,
        session: AsyncSession,
        lease: LeaseIdentity,
        run_row: RowMapping,
        thread_id: str,
        parent_checkpoint_id: str | None,
        checkpoint: Checkpoint,
        encrypted: tuple[bytes, str, str],
        *,
        context_update: bool = False,
        expires_at: datetime | None = None,
    ) -> RunnableConfig:
        """Caller owns the scoped transaction and holds workspace, run and job locks."""
        tenant_id, workspace_id, run_id = _run_scope(lease)
        checkpoint_id = checkpoint["id"]
        checkpoint_ns = ""
        ciphertext, key_id, payload_sha256 = encrypted
        current_head = run_row["active_checkpoint_id"]
        current_revision = int(run_row["checkpoint_revision"])

        # 3. Check for idempotent replay
        existing_res = await session.execute(
            text(
                "SELECT payload_sha256, parent_checkpoint_id "
                "FROM runtime.graph_checkpoints "
                "WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id "
                "AND run_id = :run_id AND checkpoint_id = :checkpoint_id"
            ),
            {
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "run_id": run_id,
                "checkpoint_id": checkpoint_id,
            },
        )
        existing = existing_res.mappings().one_or_none()
        if existing is not None:
            if str(existing["payload_sha256"]) == payload_sha256 and (
                existing["parent_checkpoint_id"] or None
            ) == (parent_checkpoint_id or None):
                return {
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": checkpoint_id,
                    }
                }
            raise CheckpointConflictError(
                f"Checkpoint '{checkpoint_id}' already exists with different payload or parent"
            )

        # 4. Expected parent verification
        if parent_checkpoint_id is None:
            if current_head is not None or current_revision != 0:
                raise CheckpointConflictError(
                    f"Initial checkpoint expected head=None, revision=0; found head={current_head}, rev={current_revision}"
                )
            new_revision = 1
        else:
            if current_head != parent_checkpoint_id:
                raise CheckpointConflictError(
                    f"Parent checkpoint mismatch: expected active head '{parent_checkpoint_id}', found '{current_head}'"
                )
            new_revision = current_revision + 1

        if not context_update:
            await self._check_carried_state(session, lease, run_row, checkpoint)

        # 5. Quota bounds check
        count_res = await session.execute(
            text(
                "SELECT count(*) FROM runtime.graph_checkpoints "
                "WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND run_id = :run_id"
            ),
            {"tenant_id": tenant_id, "workspace_id": workspace_id, "run_id": run_id},
        )
        snapshot_count = count_res.scalar() or 0
        if snapshot_count >= MAX_SNAPSHOTS_PER_RUN:
            raise CheckpointLimitExceededError(
                f"Run {run_id} reached maximum limit of {MAX_SNAPSHOTS_PER_RUN} snapshots"
            )

        new_storage_bytes = int(run_row["checkpoint_storage_bytes"]) + len(ciphertext)
        if new_storage_bytes > MAX_RUN_STORAGE_BYTES:
            raise CheckpointLimitExceededError(
                f"Run {run_id} storage exceeds maximum quota of {MAX_RUN_STORAGE_BYTES} bytes"
            )

        # 6. Insert snapshot
        await session.execute(
            text(
                "INSERT INTO runtime.graph_checkpoints ("
                "tenant_id, workspace_id, run_id, namespace, checkpoint_id, parent_checkpoint_id, "
                "graph_version, serializer_version, revision, lease_token, job_id, claim_attempt, "
                "payload_ciphertext, key_id, payload_sha256"
                ") VALUES ("
                ":tenant_id, :workspace_id, :run_id, :namespace, :checkpoint_id, :parent_checkpoint_id, "
                ":graph_version, :serializer_version, :revision, :lease_token, :job_id, :claim_attempt, "
                ":payload_ciphertext, :key_id, :payload_sha256"
                ")"
            ),
            {
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "run_id": run_id,
                "namespace": "",
                "checkpoint_id": checkpoint_id,
                "parent_checkpoint_id": parent_checkpoint_id,
                "graph_version": GRAPH_VERSION,
                "serializer_version": SERIALIZER_VERSION,
                "revision": new_revision,
                "lease_token": str(lease.lease_token),
                "job_id": str(lease.job_id),
                "claim_attempt": lease.attempt,
                "payload_ciphertext": ciphertext,
                "key_id": key_id,
                "payload_sha256": payload_sha256,
            },
        )

        # 7. Insert reference pointer
        await session.execute(
            text(
                "INSERT INTO runtime.checkpoint_refs ("
                "tenant_id, workspace_id, run_id, thread_id, checkpoint_namespace, checkpoint_id, backend"
                ") VALUES ("
                ":tenant_id, :workspace_id, :run_id, :thread_id, :namespace, :checkpoint_id, 'platform_pg_fenced_v1'"
                ")"
            ),
            {
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "run_id": run_id,
                "thread_id": thread_id,
                "namespace": "",
                "checkpoint_id": checkpoint_id,
            },
        )

        # 8. CAS advance run head pointer
        cas_res = await session.execute(
            text(
                "UPDATE runtime.runs "
                "SET active_checkpoint_id = :checkpoint_id, "
                "checkpoint_revision = :new_revision, "
                "checkpoint_storage_bytes = :new_storage_bytes "
                "WHERE id = :run_id AND tenant_id = :tenant_id AND workspace_id = :workspace_id "
                "AND checkpoint_revision = :current_revision "
                "AND active_checkpoint_id IS NOT DISTINCT FROM :parent_checkpoint_id "
                f"AND ({EFFECTIVE_EXECUTION_DEADLINE}) > clock_timestamp() "
                "AND (CAST(:valid_until AS timestamptz) IS NULL OR :valid_until > clock_timestamp()) "
                "AND EXISTS (SELECT 1 FROM runtime.jobs j WHERE j.id = :job_id "
                "AND j.run_id = :run_id AND j.tenant_id = :tenant_id AND j.workspace_id = :workspace_id "
                "AND j.leased_until > clock_timestamp())"
            ),
            {
                "run_id": run_id,
                "tenant_id": tenant_id,
                "workspace_id": workspace_id,
                "checkpoint_id": checkpoint_id,
                "new_revision": new_revision,
                "new_storage_bytes": new_storage_bytes,
                "current_revision": current_revision,
                "valid_until": expires_at,
                "parent_checkpoint_id": parent_checkpoint_id,
                "job_id": lease.job_id,
            },
        )
        if cast(CursorResult[Any], cas_res).rowcount != 1:
            raise CheckpointConflictError(
                "Concurrent run head CAS race detected; aborting checkpoint commit"
            )
        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint_id,
            }
        }

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        async with self._write_lock:
            await self._recheck_authority()
            await self._aput_writes(config, writes, task_id, task_path)

    async def _aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        """Persist intermediate task writes under active lease fence without advancing head."""
        configurable = config.get("configurable", {})
        thread_id = configurable.get("thread_id")
        if not thread_id:
            raise ValueError("Config missing required 'thread_id'")

        tenant_id, workspace_id, run_id = parse_thread_id(thread_id)
        checkpoint_id = configurable.get("checkpoint_id")
        if configurable.get("checkpoint_ns", "") != "":
            raise ValueError("Only the root checkpoint namespace is supported")
        if not checkpoint_id:
            raise ValueError("Config missing required 'checkpoint_id' for writes")

        if any(channel == COMPACTION_CHANNEL for channel, _ in writes):
            raise CheckpointConflictError("Compaction state is reserved for fenced updates")
        if len(writes) > MAX_WRITES_PER_CALL:
            raise CheckpointLimitExceededError(
                f"Exceeded max writes per call ({len(writes)} > {MAX_WRITES_PER_CALL})"
            )

        lease = self._trusted_lease(thread_id, configurable)

        keyring = self._resolve_keyring()
        key = keyring.primary_key
        key_id = keyring.primary_key_id

        prepared = []
        for idx, (channel, value) in enumerate(writes):
            inner_idx = WRITES_IDX_MAP.get(channel, idx)
            ct, kid, sha256 = encrypt_write_value(
                value,
                key,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                run_id=run_id,
                checkpoint_id=checkpoint_id,
                task_id=task_id,
                idx=inner_idx,
                key_id=key_id,
            )
            prepared.append((inner_idx, channel, ct, kid, sha256))
        if sum(len(item[2]) for item in prepared) > MAX_WRITES_TOTAL_CIPHERTEXT_PER_CALL:
            raise CheckpointLimitExceededError("Checkpoint writes exceed per-call storage limit")

        async with self._checkpoint_session(lease) as session:
            run_row = await self._lock_run(session, lease)
            current_storage = int(run_row["checkpoint_storage_bytes"])
            if run_row["active_checkpoint_id"] != checkpoint_id:
                raise CheckpointConflictError("Pending writes require the active checkpoint head")

            # Check snapshot exists
            chk_res = await session.execute(
                text(
                    "SELECT 1 FROM runtime.graph_checkpoints "
                    "WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id "
                    "AND run_id = :run_id AND checkpoint_id = :checkpoint_id"
                ),
                {
                    "tenant_id": tenant_id,
                    "workspace_id": workspace_id,
                    "run_id": run_id,
                    "checkpoint_id": checkpoint_id,
                },
            )
            if chk_res.scalar() is None:
                raise CheckpointConflictError(
                    f"Parent checkpoint '{checkpoint_id}' not found for task writes"
                )

            total_added_bytes = 0
            for inner_idx, channel, ct, kid, sha256 in prepared:
                existing_res = await session.execute(
                    text(
                        "SELECT value_sha256, channel, task_path, octet_length(value_ciphertext) AS size FROM runtime.graph_checkpoint_writes "
                        "WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id "
                        "AND run_id = :run_id AND checkpoint_id = :checkpoint_id "
                        "AND task_id = :task_id AND idx = :idx"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "workspace_id": workspace_id,
                        "run_id": run_id,
                        "checkpoint_id": checkpoint_id,
                        "task_id": task_id,
                        "idx": inner_idx,
                    },
                )
                existing = existing_res.mappings().one_or_none()

                if existing is not None:
                    if existing["channel"] != channel or existing["task_path"] != task_path:
                        raise CheckpointConflictError("Write channel or task path changed")
                    if inner_idx < 0:
                        added = max(0, len(ct) - int(existing["size"]))
                        if current_storage + total_added_bytes + added > MAX_RUN_STORAGE_BYTES:
                            raise CheckpointLimitExceededError("Write storage exceeds run quota")
                        total_added_bytes += added
                        # Special index idempotent update
                        await session.execute(
                            text(
                                "UPDATE runtime.graph_checkpoint_writes "
                                "SET value_ciphertext = :ct, key_id = :kid, value_sha256 = :sha256, "
                                "task_path = :tp, channel = :ch "
                                "WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id "
                                "AND run_id = :run_id AND checkpoint_id = :checkpoint_id "
                                "AND task_id = :task_id AND idx = :idx"
                            ),
                            {
                                "tenant_id": tenant_id,
                                "workspace_id": workspace_id,
                                "run_id": run_id,
                                "checkpoint_id": checkpoint_id,
                                "task_id": task_id,
                                "idx": inner_idx,
                                "ct": ct,
                                "kid": kid,
                                "sha256": sha256,
                                "tp": task_path,
                                "ch": channel,
                            },
                        )
                    else:
                        if (
                            str(existing["value_sha256"]) == sha256
                            and str(existing["channel"]) == channel
                            and str(existing["task_path"]) == task_path
                        ):
                            continue
                        raise CheckpointConflictError(
                            f"Write conflict: ordinary write already exists at task_id='{task_id}', idx={inner_idx}"
                        )
                else:
                    if current_storage + total_added_bytes + len(ct) > MAX_RUN_STORAGE_BYTES:
                        raise CheckpointLimitExceededError(
                            f"Write storage exceeds quota of {MAX_RUN_STORAGE_BYTES} bytes"
                        )
                    await session.execute(
                        text(
                            "INSERT INTO runtime.graph_checkpoint_writes ("
                            "tenant_id, workspace_id, run_id, checkpoint_id, task_id, task_path, idx, "
                            "channel, value_ciphertext, key_id, value_sha256"
                            ") VALUES ("
                            ":tenant_id, :workspace_id, :run_id, :checkpoint_id, :task_id, :task_path, :idx, "
                            ":channel, :ct, :kid, :sha256"
                            ")"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "workspace_id": workspace_id,
                            "run_id": run_id,
                            "checkpoint_id": checkpoint_id,
                            "task_id": task_id,
                            "task_path": task_path,
                            "idx": inner_idx,
                            "channel": channel,
                            "ct": ct,
                            "kid": kid,
                            "sha256": sha256,
                        },
                    )
                    total_added_bytes += len(ct)

            if total_added_bytes > 0:
                await session.execute(
                    text(
                        "UPDATE runtime.runs "
                        "SET checkpoint_storage_bytes = checkpoint_storage_bytes + :added "
                        "WHERE id = :run_id AND tenant_id = :tenant_id AND workspace_id = :workspace_id"
                    ),
                    {
                        "added": total_added_bytes,
                        "run_id": run_id,
                        "tenant_id": tenant_id,
                        "workspace_id": workspace_id,
                    },
                )

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        """List checkpoints for a specific bounded thread. Global list(None) is explicitly denied."""
        await self._recheck_authority()
        if config is None or not config.get("configurable", {}).get("thread_id"):
            raise ValueError(
                "Global checkpoint enumeration is denied; config with thread_id is required"
            )

        configurable = config["configurable"]
        thread_id = configurable["thread_id"]
        lease = self._trusted_lease(thread_id, configurable)
        if configurable.get("checkpoint_ns", "") != "":
            raise ValueError("Only the root checkpoint namespace is supported")
        if filter is not None or before is not None:
            raise NotImplementedError("Checkpoint list filtering and pagination are not supported")
        tenant_id, workspace_id, run_id = parse_thread_id(thread_id)

        if limit is not None and limit <= 0:
            return

        effective_limit = min(
            limit if limit is not None and limit > 0 else LIST_CAP_LIMIT, LIST_CAP_LIMIT
        )
        before_id = get_checkpoint_id(before) if before else None

        async with self._checkpoint_session(lease) as session:
            sql = (
                "SELECT checkpoint_id FROM runtime.graph_checkpoints "
                "WHERE tenant_id = :tenant_id AND workspace_id = :workspace_id AND run_id = :run_id "
                "ORDER BY revision DESC LIMIT :limit"
            )
            rows = (
                (
                    await session.execute(
                        text(sql),
                        {
                            "tenant_id": tenant_id,
                            "workspace_id": workspace_id,
                            "run_id": run_id,
                            "limit": effective_limit,
                        },
                    )
                )
                .mappings()
                .all()
            )

            for row in rows:
                cid = str(row["checkpoint_id"])
                if before_id and cid >= before_id:
                    continue
                tuple_res = await self.aget_tuple(
                    {"configurable": {"thread_id": thread_id, "checkpoint_id": cid}}
                )
                if tuple_res is not None:
                    yield tuple_res

    # -----------------------------------------------------------------------
    # Explicit Denials for Unsupported Methods
    # -----------------------------------------------------------------------

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        raise NotImplementedError("Synchronous execution is disabled; use aget_tuple")

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        raise NotImplementedError("Synchronous execution is disabled; use aput")

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        raise NotImplementedError("Synchronous execution is disabled; use aput_writes")

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Any:
        raise NotImplementedError("Synchronous execution is disabled; use alist")

    async def acopy_thread(self, source_thread_id: str, target_thread_id: str) -> None:
        raise NotImplementedError("Thread copying is not supported")

    def copy_thread(self, source_thread_id: str, target_thread_id: str) -> None:
        raise NotImplementedError("Thread copying is not supported")

    async def adelete_thread(self, thread_id: str) -> None:
        raise NotImplementedError("Thread deletion is not supported")

    def delete_thread(self, thread_id: str) -> None:
        raise NotImplementedError("Thread deletion is not supported")

    async def adelete_for_runs(self, run_ids: Sequence[str]) -> None:
        raise NotImplementedError("Run checkpoint deletion is not supported")

    def delete_for_runs(self, run_ids: Sequence[str]) -> None:
        raise NotImplementedError("Run checkpoint deletion is not supported")

    async def aprune(self, thread_ids: Sequence[str], *, strategy: str = "keep_latest") -> None:
        raise NotImplementedError("Checkpoint pruning is not supported")

    def prune(self, thread_ids: Sequence[str], *, strategy: str = "keep_latest") -> None:
        raise NotImplementedError("Checkpoint pruning is not supported")
