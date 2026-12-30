"""PostgreSQL-backed worker for the DB-56 ``runtime.jobs`` queue (DEC-07 / DATA-07).

This worker deliberately has no in-memory queue. A process without a scoped
PostgreSQL connection must fail during boot instead of accepting jobs that it
would lose on restart.
"""

from __future__ import annotations

import asyncio
import enum
import inspect
import logging
import os
import re
import uuid
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import unquote, urlparse
from uuid import UUID

from platform_common.execution import (
    EFFECTIVE_EXECUTION_DEADLINE,
    TOOL_INITIAL_CANDIDATE,
    TOOL_RESUME_CANDIDATE,
    AsyncJobExecutor,
    AsyncRunExecutor,
    ExecutionCommand,
    ExecutionDisposition,
    ExecutionDispositionType,
    LeaseIdentity,
)
from platform_common.ingest_authority import SessionAuthorityUnavailable
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from jobs_worker.db_errors import extract_sqlstate, is_recoverable_db_error
from jobs_worker.knowledge.index_consumer import IndexConsumer
from jobs_worker.knowledge.office_consumer import OfficeProcessingConsumer
from jobs_worker.knowledge.pdf_consumer import PdfProcessingConsumer
from jobs_worker.knowledge.pdf_ocr_consumer import PdfOcrProcessingConsumer
from jobs_worker.knowledge.text_consumer import TextProcessingConsumer
from jobs_worker.leases import LostJobLeaseError, require_current_lease

logger = logging.getLogger("jobs_worker")

if TYPE_CHECKING:
    from agent_runtime.execution_api import ToolRunProfile

    from jobs_worker.knowledge.maintenance import KnowledgeMaintenance

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def parse_bool_env(key: str, default: bool = False) -> bool:
    val = os.environ.get(key, "").strip().lower()
    if not val:
        return default
    return val in {"1", "true", "yes", "on"}


class JobStatus(enum.StrEnum):
    QUEUED = "queued"
    LEASED = "leased"
    DONE = "done"
    DEAD = "dead"


class JobType(enum.StrEnum):
    RUN = "run"
    RESUME = "resume"
    INGEST = "ingest"
    RECONCILE = "reconcile"


class JobExecutionError(RuntimeError):
    """A job could not be completed by a real configured handler."""


class RunExecutor(Protocol):
    """Synchronous executor protocol retained for backward compatibility."""

    def execute(self, job: JobRecord) -> None:
        """Execute the pinned run and raise if it did not reach a real terminal result."""


@dataclass(frozen=True, slots=True)
class JobRecord:
    id: str
    tenant_id: str
    workspace_id: str
    job_type: JobType
    run_id: str | None
    payload_ref: str | None
    status: JobStatus
    available_at: datetime
    leased_until: datetime | None
    leased_by: str | None
    attempt: int
    max_attempts: int
    created_at: datetime
    lease_token: str | None = None
    receipt_only: bool = False

    def to_lease_identity(self) -> LeaseIdentity:
        if not self.lease_token:
            raise JobExecutionError("Job has no lease_token; cannot construct LeaseIdentity")
        return LeaseIdentity(
            tenant_id=self.tenant_id,
            workspace_id=self.workspace_id,
            job_id=self.id,
            run_id=self.run_id,
            leased_by=self.leased_by or "",
            attempt=self.attempt,
            lease_token=self.lease_token,
        )


JobHandler = Callable[[JobRecord], None]
type IngestConsumer = (
    TextProcessingConsumer
    | OfficeProcessingConsumer
    | PdfProcessingConsumer
    | PdfOcrProcessingConsumer
    | IndexConsumer
)


class JobWorker:
    """Claim jobs transactionally with ``FOR UPDATE SKIP LOCKED`` in one scope."""

    def __init__(
        self,
        database_url: str,
        tenant_id: str,
        workspace_id: str,
        *,
        worker_id: str | None = None,
        lease_duration_seconds: int = 30,
        heartbeat_interval_seconds: float = 5.0,
        workspace_concurrency_cap: int = 2,
        max_attempts: int = 3,
        require_execution_authority: bool = False,
        engine: Engine | None = None,
        run_executor: RunExecutor | None = None,
        async_run_executor: AsyncRunExecutor | None = None,
        tool_resume_only: bool = False,
        tool_profile: ToolRunProfile | None = None,
        handlers: dict[JobType, JobHandler] | None = None,
        async_handlers: dict[JobType, AsyncJobExecutor] | None = None,
        extension_timeout_seconds: float = 900.0,
        pdf_processing: PdfProcessingConsumer | None = None,
        text_processing: TextProcessingConsumer | None = None,
        office_processing: OfficeProcessingConsumer | None = None,
        pdf_ocr_processing: PdfOcrProcessingConsumer | None = None,
        index_processing: IndexConsumer | None = None,
        knowledge_maintenance: KnowledgeMaintenance | None = None,
        knowledge_purge: KnowledgeMaintenance | None = None,
    ) -> None:
        if not database_url.startswith(("postgresql://", "postgresql+psycopg://")):
            raise ValueError("JobWorker requires a PostgreSQL DATABASE_URL")
        self.tenant_id = str(UUID(tenant_id))
        self.workspace_id = str(UUID(workspace_id))
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:12]}"
        self.lease_duration_seconds = lease_duration_seconds
        self.heartbeat_interval_seconds = heartbeat_interval_seconds
        self.workspace_concurrency_cap = workspace_concurrency_cap
        self.max_attempts = max_attempts
        self.require_execution_authority = require_execution_authority
        if lease_duration_seconds <= 0:
            raise ValueError("lease_duration_seconds must be positive")
        if not 0 < heartbeat_interval_seconds <= lease_duration_seconds / 3:
            raise ValueError("heartbeat_interval_seconds must be positive and <= lease/3")
        if not 0 < extension_timeout_seconds <= 900:
            raise ValueError("extension_timeout_seconds must be in (0, 900]")
        self.extension_timeout_seconds = extension_timeout_seconds
        self._engine = engine or create_engine(database_url, pool_pre_ping=True)
        if tool_profile is not None:
            if (run_executor is not None or async_run_executor is not None or tool_resume_only
                    or (str(tool_profile.tenant_id), str(tool_profile.workspace_id)) !=
                       (self.tenant_id, self.workspace_id)):
                raise ValueError("Tool profile needs a dedicated worker in the same scope")
            async_run_executor = tool_profile
        self._tool_profile = tool_profile
        self._run_executor = run_executor
        if tool_resume_only and (async_run_executor is None or run_executor is not None):
            raise ValueError("Tool continuation requires a dedicated async executor")
        self._tool_resume_only = tool_resume_only
        self._async_run_executor = async_run_executor
        self._handlers = handlers or {}
        self._async_handlers = async_handlers or {}
        self._knowledge_maintenance = knowledge_maintenance
        self._knowledge_purge = knowledge_purge
        if knowledge_purge is not None and (
            str(knowledge_purge.tenant_id),
            str(knowledge_purge.workspace_id),
        ) != (self.tenant_id, self.workspace_id):
            raise ValueError("purge_worker_scope_mismatch")
        if knowledge_maintenance is not None and (
            str(knowledge_maintenance.tenant_id),
            str(knowledge_maintenance.workspace_id),
        ) != (self.tenant_id, self.workspace_id):
            raise ValueError("maintenance_worker_scope_mismatch")
        if pdf_processing is not None and (
            str(pdf_processing.repository.tenant_id) != tenant_id
            or str(pdf_processing.repository.workspace_id) != workspace_id
        ):
            raise ValueError("pdf_worker_scope_mismatch")
        if text_processing is not None and (
            str(text_processing.repository.tenant_id) != self.tenant_id
            or str(text_processing.repository.workspace_id) != self.workspace_id
        ):
            raise ValueError("text_worker_scope_mismatch")
        if office_processing is not None and (
            str(office_processing.repository.tenant_id) != self.tenant_id
            or str(office_processing.repository.workspace_id) != self.workspace_id
        ):
            raise ValueError("office_worker_scope_mismatch")
        if pdf_ocr_processing is not None and (
            str(pdf_ocr_processing.repository.tenant_id) != self.tenant_id
            or str(pdf_ocr_processing.repository.workspace_id) != self.workspace_id
        ):
            raise ValueError("ocr_worker_scope_mismatch")
        if index_processing is not None and (
            str(index_processing.repository.tenant_id) != self.tenant_id
            or str(index_processing.repository.workspace_id) != self.workspace_id
        ):
            raise ValueError("index_worker_scope_mismatch")
        if pdf_processing is not None and pdf_ocr_processing is not None:
            raise ValueError("pdf_worker_routing_ambiguous")
        # Preserve the existing dispatch and shutdown orders explicitly. Each
        # consumer still owns its claim/heartbeat/fence; this is not a queue owner.
        self._ingest_dispatch: tuple[IngestConsumer, ...] = tuple(
            consumer
            for consumer in (
                text_processing,
                office_processing,
                pdf_ocr_processing,
                pdf_processing,
                index_processing,
            )
            if consumer is not None
        )
        self._ingest_shutdown: tuple[IngestConsumer, ...] = tuple(
            consumer
            for consumer in (
                index_processing,
                pdf_processing,
                text_processing,
                office_processing,
                pdf_ocr_processing,
            )
            if consumer is not None
        )
        self._active_extension_task: asyncio.Task[ExecutionDisposition] | None = None
        self._running = False

    @classmethod
    def from_environment(
        cls,
        *,
        pdf_processing: PdfProcessingConsumer | None = None,
        text_processing: TextProcessingConsumer | None = None,
        office_processing: OfficeProcessingConsumer | None = None,
        pdf_ocr_processing: PdfOcrProcessingConsumer | None = None,
        index_processing: IndexConsumer | None = None,
        knowledge_maintenance: KnowledgeMaintenance | None = None,
        knowledge_purge: KnowledgeMaintenance | None = None,
    ) -> JobWorker:
        # Composition boundary: Runtime owns validation; worker imports only its public facade.
        from agent_runtime.execution_api import (
            create_receipt_worker_executor,
            get_worker_configuration,
            validate_execution_configuration,
        )

        configuration = get_worker_configuration()
        run_consumer_enabled = parse_bool_env("RUN_WORKER_EXECUTION_ENABLED", default=False)
        pdf_enabled = parse_bool_env("KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED", default=False)
        if pdf_enabled and pdf_processing is None:
            raise RuntimeError("PDF processing requires trusted execution-host resources")
        if not pdf_enabled:
            pdf_processing = None
        ocr_enabled = parse_bool_env("KNOWLEDGE_PDF_OCR_PROCESSING_ENABLED", default=False)
        if ocr_enabled and pdf_enabled:
            raise RuntimeError("PDF text and OCR admission must select one trusted profile")
        if ocr_enabled and pdf_ocr_processing is None:
            raise RuntimeError("OCR processing requires trusted execution-host resources")
        if not ocr_enabled:
            pdf_ocr_processing = None
        text_enabled = parse_bool_env("KNOWLEDGE_TEXT_PROCESSING_ENABLED", default=False)
        if text_enabled and text_processing is None:
            raise RuntimeError("Text processing requires trusted execution-host resources")
        if not text_enabled:
            text_processing = None
        office_enabled = parse_bool_env("KNOWLEDGE_OFFICE_PROCESSING_ENABLED", default=False)
        if office_enabled and office_processing is None:
            raise RuntimeError("Office processing requires trusted execution-host resources")
        if not office_enabled:
            office_processing = None
        index_enabled = parse_bool_env("KNOWLEDGE_INDEX_PROCESSING_ENABLED", default=False)
        if index_enabled and index_processing is None:
            raise RuntimeError("Index processing requires trusted host resources")
        if not index_enabled:
            index_processing = None
        async_executor: AsyncRunExecutor | None = None

        if run_consumer_enabled:
            validate_execution_configuration()
            async_executor = create_receipt_worker_executor(
                os.environ.get("WORKER_TENANT_ID", ""), os.environ.get("WORKER_WORKSPACE_ID", "")
            )

        return cls(
            database_url=os.environ.get("DATABASE_URL", ""),
            tenant_id=os.environ.get("WORKER_TENANT_ID", ""),
            workspace_id=os.environ.get("WORKER_WORKSPACE_ID", ""),
            lease_duration_seconds=configuration.lease_duration_seconds,
            heartbeat_interval_seconds=configuration.heartbeat_interval_seconds,
            max_attempts=configuration.max_attempts,
            workspace_concurrency_cap=configuration.workspace_concurrency_cap,
            async_run_executor=async_executor,
            require_execution_authority=True,
            pdf_processing=pdf_processing,
            text_processing=text_processing,
            office_processing=office_processing,
            pdf_ocr_processing=pdf_ocr_processing,
            index_processing=index_processing,
            knowledge_maintenance=knowledge_maintenance,
            knowledge_purge=knowledge_purge,
        )

    @property
    def has_run_executor(self) -> bool:
        """Return True only when a real run executor is configured."""
        return self._async_run_executor is not None or self._run_executor is not None

    def _claimable_job_types(self) -> tuple[str, ...]:
        """Claimable types: RUN only if executor present (RESUME is not auto-claimed; RD-09 disabled)."""
        types: list[str] = []
        if self.has_run_executor:
            # DEC-07: RESUME does NOT claim automatically when executor is present
            types.append(JobType.RUN.value)
        # No reviewed non-run authority issuer/verifier exists yet. A registered
        # callable or a non-NULL payload reference must never enable ingestion.
        # Legacy synchronous handlers also cannot supply cancellation semantics.
        reconcile = self._async_handlers.get(JobType.RECONCILE)
        if (
            not self.require_execution_authority
            and reconcile is not None
            and inspect.iscoroutinefunction(getattr(reconcile, "execute", None))
        ):
            types.append(JobType.RECONCILE.value)
        return tuple(types)

    @staticmethod
    def validate_run_payload_ref(
        job: JobRecord, *, expected_bucket: str | None = None
    ) -> tuple[str, str, str, int]:
        """Validate that a run/resume job payload_ref matches the 06-A scoped S3 contract."""
        ref = job.payload_ref
        if not ref or "\\" in ref or "\x00" in ref:
            raise JobExecutionError("Run job is missing a valid payload_ref")
        decoded = unquote(ref)
        if ".." in decoded or "\\" in decoded:
            raise JobExecutionError("Job payload_ref contains forbidden path traversal")
        parsed = urlparse(ref)
        if parsed.scheme != "s3" or parsed.query or parsed.fragment or parsed.params:
            raise JobExecutionError("Job payload_ref must use canonical s3:// format")
        bucket = parsed.netloc
        if not bucket or (expected_bucket is not None and bucket != expected_bucket.strip()):
            raise JobExecutionError("Job payload_ref bucket mismatch")
        parts = parsed.path.lstrip("/").split("/")
        if (
            len(parts) != 8
            or parts[0] != "tenants"
            or parts[2] != "workspaces"
            or parts[4] != "runs"
            or parts[6] != "input"
            or not parts[7].endswith(".json")
        ):
            raise JobExecutionError("Job payload_ref does not match canonical scoped layout")
        if (
            str(UUID(parts[1])) != job.tenant_id
            or str(UUID(parts[3])) != job.workspace_id
            or (job.run_id is not None and str(UUID(parts[5])) != job.run_id)
        ):
            raise JobExecutionError("Job payload_ref scope mismatch")
        stem = parts[7].removesuffix(".json")
        if "-" not in stem:
            raise JobExecutionError("Job payload_ref missing sha256-size integrity binding")
        sha_part, size_part = stem.split("-", 1)
        if not _SHA256_RE.match(sha_part) or not size_part.isdigit():
            raise JobExecutionError("Job payload_ref has invalid sha256-size binding")
        return bucket, parsed.path.lstrip("/"), sha_part, int(size_part)

    def _set_scope(self, connection: Any) -> None:
        connection.execute(text("SET LOCAL statement_timeout = '2s'"))
        connection.execute(text("SET LOCAL lock_timeout = '1s'"))
        connection.execute(
            text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
            {"tenant_id": self.tenant_id},
        )
        connection.execute(
            text("SELECT set_config('app.workspace_id', :workspace_id, true)"),
            {"workspace_id": self.workspace_id},
        )

    @staticmethod
    def _record(row: Any) -> JobRecord:
        data = row._mapping
        return JobRecord(
            id=str(data["id"]),
            tenant_id=str(data["tenant_id"]),
            workspace_id=str(data["workspace_id"]),
            job_type=JobType(data["job_type"]),
            run_id=str(data["run_id"]) if data["run_id"] else None,
            payload_ref=data["payload_ref"],
            status=JobStatus(data["status"]),
            available_at=data["available_at"],
            leased_until=data["leased_until"],
            leased_by=data["leased_by"],
            attempt=data["attempt"],
            max_attempts=data["max_attempts"],
            created_at=data["created_at"],
            lease_token=str(data["lease_token"]) if data.get("lease_token") else None,
            receipt_only=bool(data.get("receipt_only", False)),
        )

    def lease_next_job(self) -> JobRecord | None:
        """Atomically claim one due job under workspace advisory xact lock and workspace limit cap.

        Locks ONLY runtime.jobs via FOR UPDATE OF j SKIP LOCKED and commits immediately.
        """
        claimable = self._claimable_job_types()
        if not claimable:
            return None

        lease_token = str(uuid.uuid4())
        with self._engine.begin() as connection:
            self._set_scope(connection)

            # 1. Scoped advisory xact lock per workspace
            connection.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                {"lock_key": f"run_claim_ws:{self.tenant_id}:{self.workspace_id}"},
            )

            # 2. Workspace concurrency cap: max 2 active leased jobs in this workspace
            active_val: int = connection.execute(
                text("""
                    SELECT COUNT(*)
                    FROM runtime.jobs
                    WHERE tenant_id = CAST(:tenant_id AS uuid)
                      AND workspace_id = CAST(:workspace_id AS uuid)
                      AND status = 'leased'
                      AND leased_until > clock_timestamp()
                """),
                {"tenant_id": self.tenant_id, "workspace_id": self.workspace_id},
            ).scalar_one()

            if int(active_val) >= self.workspace_concurrency_cap:
                return None

            profile = self._tool_profile
            if profile is not None:
                # A committed receipt needs only a fresh fence for END. This is
                # never a claim for execution, even at the final allowed attempt.
                recovered = connection.execute(text(f"""
                    WITH expired AS (
                        SELECT j.id FROM runtime.jobs j JOIN runtime.runs r ON
                          (r.tenant_id,r.workspace_id,r.id)=(j.tenant_id,j.workspace_id,j.run_id)
                        WHERE j.tenant_id=:tenant AND j.workspace_id=:workspace AND j.run_id=:run
                          AND j.job_type='run' AND j.status='leased' AND j.leased_until<=clock_timestamp()
                          AND r.status='running' AND r.tool_profile_revision='tool_action_v1'
                          AND r.authority_expires_at>clock_timestamp()
                          AND ({EFFECTIVE_EXECUTION_DEADLINE})>clock_timestamp()
                          AND EXISTS (SELECT 1 FROM runtime.tool_operations o
                              WHERE (o.tenant_id,o.workspace_id,o.run_id,o.owner_job_id)=
                                    (j.tenant_id,j.workspace_id,j.run_id,j.id)
                                AND o.step_key='tool' AND o.status='succeeded' AND o.result_ref IS NOT NULL)
                        FOR UPDATE OF j SKIP LOCKED
                    )
                    UPDATE runtime.jobs j SET leased_by=:worker,lease_token=:token,
                        leased_until=clock_timestamp()+make_interval(secs=>:seconds)
                    FROM expired WHERE j.tenant_id=:tenant AND j.workspace_id=:workspace AND j.id=expired.id
                    RETURNING j.*,true AS receipt_only
                """), {"tenant": profile.tenant_id, "workspace": profile.workspace_id, "run": profile.run_id,
                       "worker": self.worker_id, "token": UUID(lease_token), "seconds": self.lease_duration_seconds}).first()
                if recovered is not None:
                    return self._record(recovered)
                if not profile.gateway.dispatch_enabled:
                    return None

            # 3. Candidate job selection with SKIP LOCKED on runtime.jobs only
            result = connection.execute(
                text(f"""
                    WITH candidate AS (
                        SELECT j.id
                        FROM runtime.jobs AS j
                        LEFT JOIN runtime.runs AS r
                          ON r.tenant_id = j.tenant_id
                         AND r.workspace_id = j.workspace_id
                         AND r.id = j.run_id
                        WHERE j.tenant_id = CAST(:tenant_id AS uuid)
                          AND j.workspace_id = CAST(:workspace_id AS uuid)
                          AND j.status = 'queued'
                          AND j.job_type = ANY(:claimable_types)
                          AND (CAST(:tool_run AS uuid) IS NULL OR (
                              j.job_type='run' AND r.id=CAST(:tool_run AS uuid)
                              AND r.execution_authority_ciphertext IS NOT NULL
                              AND r.authority_expires_at>clock_timestamp()
                              AND r.input_ref IS NOT DISTINCT FROM j.payload_ref
                              AND j.attempt < LEAST(j.max_attempts, :max_attempts, 3)
                                  + CASE WHEN j.resume_decision_id IS NULL THEN 0 ELSE 1 END
                          ))
                          AND j.knowledge_operation_kind IS NULL
                          AND j.available_at <= clock_timestamp()
                          AND (
                              ((:resume_only OR CAST(:tool_run AS uuid) IS NOT NULL) AND ({TOOL_RESUME_CANDIDATE}))
                              OR (NOT :resume_only
                                  AND (
                                      (CAST(:tool_run AS uuid) IS NULL AND r.tool_profile_revision IS NULL
                                       AND NOT ({TOOL_INITIAL_CANDIDATE}))
                                      OR (CAST(:tool_run AS uuid) IS NOT NULL AND ({TOOL_INITIAL_CANDIDATE})
                                          AND r.approval_wait_started_at IS NULL
                                          AND j.approval_attempt_base IS NULL
                                          AND j.resume_decision_id IS NULL)
                                  )
                                  AND j.attempt < CASE
                                      WHEN r.tool_profile_revision = 'tool_action_v1'
                                          THEN LEAST(j.max_attempts, :max_attempts, 3)
                                      ELSE LEAST(j.max_attempts, :max_attempts)
                                  END
                                  AND (
                                      NOT :require_authority OR j.job_type <> 'run'
                                      OR (r.execution_authority_ciphertext IS NOT NULL
                                          AND r.authority_expires_at > clock_timestamp()
                                          AND r.input_ref IS NOT NULL AND j.payload_ref = r.input_ref)
                                  )
                                  AND (
                                      j.run_id IS NULL
                                      OR (
                                          r.status = 'queued'
                                          AND (r.queue_expires_at IS NULL OR r.queue_expires_at > clock_timestamp())
                                      )
                                      OR (
                                          r.status = 'running'
                                          AND (({EFFECTIVE_EXECUTION_DEADLINE}) IS NULL OR ({EFFECTIVE_EXECUTION_DEADLINE}) > clock_timestamp())
                                      )
                                  )
                              )
                          )
                      ORDER BY j.available_at, j.id
                        FOR UPDATE OF j SKIP LOCKED
                        LIMIT 1
                    )
                    UPDATE runtime.jobs AS job
                    SET status = 'leased',
                        leased_by = :worker_id,
                        lease_token = CAST(:lease_token AS uuid),
                        leased_until = clock_timestamp() + make_interval(secs => :lease_seconds),
                        attempt = attempt + 1
                    FROM candidate
                    WHERE job.id = candidate.id
                    RETURNING job.id, job.tenant_id, job.workspace_id, job.run_id, job.job_type,
                              job.payload_ref, job.status, job.available_at, job.leased_until,
                              job.leased_by, job.attempt, job.max_attempts, job.created_at, job.lease_token
                """),
                {
                    "tenant_id": self.tenant_id,
                    "workspace_id": self.workspace_id,
                    "worker_id": self.worker_id,
                    "lease_token": lease_token,
                    "lease_seconds": self.lease_duration_seconds,
                    "resume_only": self._tool_resume_only,
                    "tool_run": profile.run_id if profile is not None else None,
                    "max_attempts": self.max_attempts,
                    "require_authority": self.require_execution_authority,
                    "claimable_types": list(claimable),
                },
            ).first()

        return self._record(result) if result is not None else None

    def extend_lease(self, job: JobRecord) -> bool:
        """Heartbeat extension. Valid only if lease is currently active and held by this worker."""
        if job.job_type is JobType.INGEST or not self._matches_worker(job):
            return False
        try:
            with self._engine.begin() as connection:
                self._set_scope(connection)
                require_current_lease(connection, job.to_lease_identity())
                result = connection.execute(
                    text("""UPDATE runtime.jobs
                        SET leased_until=clock_timestamp()+make_interval(secs => :seconds)
                        WHERE tenant_id=CAST(:tenant AS uuid)
                          AND workspace_id=CAST(:workspace AS uuid) AND id=CAST(:job AS uuid)
                          AND status='leased' AND leased_by=:worker
                          AND lease_token=CAST(:token AS uuid) AND attempt=:attempt
                          AND leased_until > clock_timestamp()"""),
                    {
                        "tenant": self.tenant_id,
                        "workspace": self.workspace_id,
                        "job": job.id,
                        "seconds": self.lease_duration_seconds,
                        "worker": self.worker_id,
                        "token": job.lease_token,
                        "attempt": job.attempt,
                    },
                )
                return bool(result.rowcount == 1)
        except LostJobLeaseError:
            return False

    def _matches_worker(self, job: JobRecord) -> bool:
        return (
            (job.tenant_id, job.workspace_id, job.leased_by)
            == (self.tenant_id, self.workspace_id, self.worker_id)
            and job.status == JobStatus.LEASED
            and job.attempt > 0
            and job.lease_token is not None
        )

    def _require_worker(self, job: JobRecord) -> None:
        if job.job_type is JobType.INGEST:
            raise JobExecutionError("Knowledge processing owner required")
        if not self._matches_worker(job):
            raise JobExecutionError("Job scope or claim identity mismatch")

    def reclaim_expired_leases(self) -> int:
        """Return expired leases to the queue or dead-letter them at their attempt limit."""
        from concurrent.futures import ThreadPoolExecutor

        from agent_runtime.execution_api import reclaim_run_leases

        with ThreadPoolExecutor(max_workers=1) as pool:
            run_count = pool.submit(
                asyncio.run,
                reclaim_run_leases(
                    self.tenant_id,
                    self.workspace_id,
                    self._engine.url.render_as_string(hide_password=False),
                    max_attempts=self.max_attempts,
                ),
            ).result()
        with self._engine.begin() as connection:
            self._set_scope(connection)
            result = connection.execute(
                text("""
                    UPDATE runtime.jobs
                    SET status = CASE WHEN attempt >= LEAST(max_attempts, :max_attempts) THEN 'dead' ELSE 'queued' END,
                        closed_reason = CASE WHEN attempt >= LEAST(max_attempts, :max_attempts) THEN 'attempts_exhausted' ELSE NULL END,
                        leased_by = NULL,
                        lease_token = NULL,
                        leased_until = NULL,
                        available_at = CASE
                            WHEN attempt >= LEAST(max_attempts, :max_attempts) THEN available_at
                            ELSE clock_timestamp() + make_interval(secs => LEAST(POWER(2, attempt)::integer, 60))
                        END
                    WHERE tenant_id = CAST(:tenant_id AS uuid)
                      AND workspace_id = CAST(:workspace_id AS uuid)
                      AND job_type = 'reconcile' AND run_id IS NULL
                      AND knowledge_operation_kind IS NULL
                      AND status = 'leased'
                      AND leased_until <= clock_timestamp()
                """),
                {
                    "tenant_id": self.tenant_id,
                    "workspace_id": self.workspace_id,
                    "max_attempts": self.max_attempts,
                },
            )
            count = int(result.rowcount or 0)

            # Runtime owns all run transitions. Ingest/RESUME recovery requires
            # its approved state owner; this generic sweep cannot supply one.
            return count + run_count

    def _set_run_status(self, job: JobRecord, status: str, *, terminal: bool = False) -> None:
        """Retained for extension job backwards compatibility."""
        if not job.run_id:
            raise JobExecutionError("Run and resume jobs require run_id")
        with self._engine.begin() as connection:
            self._set_scope(connection)
            result = connection.execute(
                text("""
                    UPDATE runtime.runs
                    SET status = :status,
                        started_at = CASE WHEN :status = 'running' THEN coalesce(started_at, now()) ELSE started_at END,
                        finished_at = CASE WHEN :terminal THEN now() ELSE finished_at END
                    WHERE id = CAST(:run_id AS uuid)
                      AND tenant_id = CAST(:tenant_id AS uuid)
                      AND workspace_id = CAST(:workspace_id AS uuid)
                      AND status IN ('queued', 'running', 'waiting_approval')
                """),
                {
                    "status": status,
                    "terminal": terminal,
                    "run_id": job.run_id,
                    "tenant_id": self.tenant_id,
                    "workspace_id": self.workspace_id,
                },
            )
            if result.rowcount != 1:
                raise JobExecutionError("Run is not available for the requested state transition")

    def _complete(self, job: JobRecord) -> None:
        """Extension job complete path."""
        self._require_worker(job)
        with self._engine.begin() as connection:
            self._set_scope(connection)
            require_current_lease(connection, job.to_lease_identity())
            result = connection.execute(
                text("""
                    UPDATE runtime.jobs
                    SET status = 'done', leased_by = NULL, leased_until = NULL, lease_token = NULL
                    WHERE id = CAST(:job_id AS uuid)
                      AND tenant_id = CAST(:tenant_id AS uuid)
                      AND workspace_id = CAST(:workspace_id AS uuid)
                      AND status = 'leased' AND leased_by = :worker_id
                      AND lease_token = CAST(:token AS uuid) AND attempt = :attempt
                      AND leased_until > clock_timestamp()
                """),
                {
                    "job_id": job.id,
                    "tenant_id": self.tenant_id,
                    "workspace_id": self.workspace_id,
                    "worker_id": self.worker_id,
                    "token": job.lease_token,
                    "attempt": job.attempt,
                },
            )
            if result.rowcount != 1:
                raise JobExecutionError("Lost job lease before completion")

    def _fail(self, job: JobRecord, error: Exception, *, retry: bool = True) -> None:
        """Extension job fail path."""
        self._require_worker(job)
        if job.run_id is not None:
            raise JobExecutionError("Runtime owns run failure transitions")
        next_status = (
            "dead"
            if not retry or job.attempt >= min(job.max_attempts, self.max_attempts)
            else "queued"
        )
        with self._engine.begin() as connection:
            self._set_scope(connection)
            require_current_lease(connection, job.to_lease_identity())
            result = connection.execute(
                text("""
                    UPDATE runtime.jobs
                    SET status = :status,
                        closed_reason = CASE WHEN :status='dead' THEN :reason ELSE NULL END,
                        leased_by = NULL,
                        lease_token = NULL,
                        leased_until = NULL,
                        available_at = CASE WHEN :status = 'queued'
                            THEN now() + make_interval(secs => LEAST(POWER(2, :attempt)::integer, 60))
                            ELSE available_at END
                    WHERE id = CAST(:job_id AS uuid)
                      AND tenant_id = CAST(:tenant_id AS uuid)
                      AND workspace_id = CAST(:workspace_id AS uuid)
                      AND status = 'leased' AND leased_by = :worker_id
                      AND lease_token = CAST(:token AS uuid) AND attempt = :attempt
                      AND leased_until > clock_timestamp()
                """),
                {
                    "status": next_status,
                    "reason": "attempts_exhausted" if retry else "outcome_unknown",
                    "attempt": job.attempt,
                    "job_id": job.id,
                    "tenant_id": self.tenant_id,
                    "workspace_id": self.workspace_id,
                    "worker_id": self.worker_id,
                    "token": job.lease_token,
                },
            )
            if result.rowcount != 1:
                raise JobExecutionError("Lost job lease before failure transition") from error

    async def process_job_async(self, job: JobRecord) -> bool:
        """Pure async execution path with dedicated heartbeat loop task."""
        if job.job_type is JobType.RUN:
            if self._async_run_executor is not None:
                lease_identity = job.to_lease_identity()
                command = ExecutionCommand(
                    lease_identity=lease_identity,
                    payload_ref=job.payload_ref or "",
                )

                # Dedicated heartbeat loop task
                cancel_heartbeat = asyncio.Event()
                lease_lost = asyncio.Event()
                if job.receipt_only:
                    if self._tool_profile is None or job.run_id != str(self._tool_profile.run_id):
                        raise JobExecutionError("Missing Tool receipt recovery profile")
                    execution_task = asyncio.create_task(self._tool_profile.execute(command, receipt_only=True))
                else:
                    execution_task = asyncio.create_task(self._async_run_executor.execute(command))

                async def _heartbeat_loop() -> None:
                    while not cancel_heartbeat.is_set():
                        try:
                            await asyncio.sleep(self.heartbeat_interval_seconds)
                            if cancel_heartbeat.is_set():
                                break
                            ok = await asyncio.to_thread(self.extend_lease, job)
                            if not ok:
                                lease_lost.set()
                                execution_task.cancel()
                                logger.warning(
                                    "Heartbeat failed for job %s: lease lost or taken over",
                                    job.id,
                                    extra={
                                        "tenant_id": self.tenant_id,
                                        "workspace_id": self.workspace_id,
                                        "job_id": job.id,
                                        "run_id": job.run_id,
                                        "worker_id": self.worker_id,
                                    },
                                )
                                break
                        except asyncio.CancelledError:
                            break
                        except (OSError, RuntimeError, Exception) as exc:  # noqa: BLE001
                            lease_lost.set()
                            execution_task.cancel()
                            logger.warning(
                                "Heartbeat error on job %s (%s)",
                                job.id,
                                exc,
                                extra={
                                    "tenant_id": self.tenant_id,
                                    "workspace_id": self.workspace_id,
                                    "job_id": job.id,
                                    "run_id": job.run_id,
                                    "error_type": type(exc).__name__,
                                },
                            )
                            break

                hb_task = asyncio.create_task(_heartbeat_loop())
                try:
                    try:
                        disposition = await execution_task
                    except asyncio.CancelledError:
                        if lease_lost.is_set():
                            return False
                        raise
                finally:
                    cancel_heartbeat.set()
                    hb_task.cancel()
                    try:
                        await hb_task
                    except asyncio.CancelledError:
                        pass
                    if not execution_task.done():
                        execution_task.cancel()
                    await asyncio.gather(execution_task, return_exceptions=True)

                if disposition is None:
                    raise JobExecutionError("Run executor returned None; None is never success")

                if disposition.disposition == ExecutionDispositionType.COMPLETED:
                    return True
                if disposition.disposition == ExecutionDispositionType.LOST_LEASE:
                    logger.warning(
                        "Worker lost lease fence during execution of job %s",
                        job.id,
                        extra={
                            "tenant_id": self.tenant_id,
                            "workspace_id": self.workspace_id,
                            "job_id": job.id,
                            "run_id": job.run_id,
                            "worker_id": self.worker_id,
                        },
                    )
                    return False
                if disposition.disposition == ExecutionDispositionType.RETRY_SCHEDULED:
                    logger.info(
                        "Job %s retry scheduled in %s seconds",
                        job.id,
                        disposition.retry_delay_seconds,
                        extra={
                            "tenant_id": self.tenant_id,
                            "workspace_id": self.workspace_id,
                            "job_id": job.id,
                            "run_id": job.run_id,
                            "retry_delay_seconds": disposition.retry_delay_seconds,
                        },
                    )
                    return False
                logger.warning(
                    "Job %s terminal non-success disposition: %s (%s)",
                    job.id,
                    disposition.disposition,
                    disposition.error_code,
                    extra={
                        "tenant_id": self.tenant_id,
                        "workspace_id": self.workspace_id,
                        "job_id": job.id,
                        "run_id": job.run_id,
                        "disposition": disposition.disposition.value,
                        "error_code": disposition.error_code,
                    },
                )
                return False

            if self._run_executor is not None:
                self._set_run_status(job, "running")
                self._run_executor.execute(job)
                self._set_run_status(job, "succeeded", terminal=True)
                self._complete(job)
                return True

            raise JobExecutionError("No run executor configured")

        if job.job_type is JobType.RESUME:
            if self._run_executor is not None:
                self._set_run_status(job, "running")
                self._run_executor.execute(job)
                self._set_run_status(job, "succeeded", terminal=True)
                self._complete(job)
                return True
            raise JobExecutionError("No resume executor configured")

        return await self._process_extension(job)

    async def _process_extension(self, job: JobRecord) -> bool:
        """Supervise cooperative extensions; an exception never implies safe retry.

        No ingest issuer/verifier is approved. Even direct dispatch must deny it.
        This boundary is exercised with benign RECONCILE adapters in tests only.
        """
        handler = self._async_handlers.get(job.job_type)
        if (
            job.job_type != JobType.RECONCILE
            or job.run_id is not None
            or self.require_execution_authority
            or handler is None
            or not inspect.iscoroutinefunction(getattr(handler, "execute", None))
        ):
            return False
        self._require_worker(job)
        if not await asyncio.to_thread(self.extend_lease, job):
            return False
        command = ExecutionCommand(job.to_lease_identity(), job.payload_ref or "")
        task = asyncio.create_task(handler.execute(command))
        self._active_extension_task = task
        lease_lost = asyncio.Event()

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(self.heartbeat_interval_seconds)
                try:
                    valid = await asyncio.to_thread(self.extend_lease, job)
                except (SQLAlchemyError, OSError, RuntimeError):
                    valid = False
                if not valid:
                    lease_lost.set()
                    task.cancel()
                    return

        heartbeat_task = asyncio.create_task(heartbeat())
        try:
            try:
                async with asyncio.timeout(self.extension_timeout_seconds):
                    disposition = await task
            except asyncio.CancelledError:
                if lease_lost.is_set():
                    return False
                raise
            except (RuntimeError, ValueError, OSError, SQLAlchemyError) as exc:
                # Untrusted handler exceptions can contain document content. Only
                # type/IDs reach logs; unknown effects must not be blind-retried.
                logger.warning(
                    "Extension execution failed",
                    extra={
                        "job_id": job.id,
                        "tenant_id": self.tenant_id,
                        "workspace_id": self.workspace_id,
                        "error_type": type(exc).__name__,
                    },
                )
                await asyncio.to_thread(
                    self._fail, job, JobExecutionError("Unknown outcome"), retry=False
                )
                return False
            if disposition is None or disposition.lease_identity != command.lease_identity:
                await asyncio.to_thread(
                    self._fail, job, JobExecutionError("Invalid disposition"), retry=False
                )
                raise JobExecutionError("Extension requires an exact fenced disposition")
            if disposition.disposition == ExecutionDispositionType.COMPLETED:
                await asyncio.to_thread(self._complete, job)
                return True
            if disposition.disposition == ExecutionDispositionType.RETRY_SCHEDULED:
                await asyncio.to_thread(self._fail, job, JobExecutionError("Safe retry"))
            elif disposition.disposition in (
                ExecutionDispositionType.BLOCKED_UNKNOWN,
                ExecutionDispositionType.DENIED,
            ):
                await asyncio.to_thread(
                    self._fail, job, JobExecutionError("Unsuccessful disposition"), retry=False
                )
            return False
        except LostJobLeaseError:
            return False
        finally:
            heartbeat_task.cancel()
            task.cancel()
            await asyncio.gather(heartbeat_task, task, return_exceptions=True)
            self._active_extension_task = None

    def process_job(self, job: JobRecord) -> bool:
        """Synchronous wrapper for process_job_async."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, self.process_job_async(job)).result()
        return asyncio.run(self.process_job_async(job))

    async def run_forever(self, poll_interval_seconds: float = 1.0) -> None:
        self._running = True
        try:
            while self._running:
                try:
                    if self._tool_profile is not None:
                        await self._tool_profile.recover()
                    job = await asyncio.to_thread(self.lease_next_job)
                    if job is None:
                        if await self.process_ingest_once():
                            continue
                        await asyncio.to_thread(self.reclaim_expired_leases)
                except SessionAuthorityUnavailable as exc:
                    # No session proof means no claim/dispatch. The next poll
                    # rechecks authority with the durable queue still intact.
                    logger.warning(
                        "Ingestion session authority unavailable (%s); deferring poll", str(exc)
                    )
                except SQLAlchemyError as exc:
                    if not is_recoverable_db_error(exc):
                        raise
                    logger.warning(
                        "Database unavailable during queue poll (%s, sqlstate=%s)",
                        type(exc).__name__,
                        extract_sqlstate(exc),
                    )
                else:
                    if job is not None:
                        await self.process_job_async(job)
                        continue
                await asyncio.sleep(poll_interval_seconds)
        except asyncio.CancelledError:
            pass
        finally:
            self._running = False

    def stop(self) -> None:
        self._running = False
        for consumer in self._ingest_shutdown:
            consumer.stop()
        if self._active_extension_task is not None:
            self._active_extension_task.cancel()

    async def process_ingest_once(self) -> bool:
        """Processing owner handles its own claim, heartbeat and C→D disposition.

        Never put INGEST in generic lease/complete/fail paths. Missing injected
        backend does not claim jobs or consume attempts, even with a handler.
        """
        for consumer in self._ingest_dispatch:
            if await consumer.run_once(self.worker_id):
                return True
        if self._knowledge_maintenance and await self._knowledge_maintenance.run_once(
            self.worker_id
        ):
            return True
        return (
            await self._knowledge_purge.run_once(self.worker_id) if self._knowledge_purge else False
        )

    async def aclose(self) -> None:
        """Close pools on the same event loop after active execution has drained."""
        async with AsyncExitStack() as cleanup:
            # LIFO callbacks retain PDF -> text -> Office -> OCR -> engine,
            # including when runtime close, a consumer or cancellation raises.
            cleanup.callback(self._engine.dispose)
            if self._knowledge_maintenance is not None:
                cleanup.push_async_callback(self._knowledge_maintenance.aclose)
            if self._knowledge_purge is not None:
                cleanup.push_async_callback(self._knowledge_purge.aclose)
            for consumer in reversed(self._ingest_shutdown):
                cleanup.push_async_callback(consumer.aclose)
            if self._async_run_executor is not None:
                from agent_runtime.execution_api import close_execution_resources

                await close_execution_resources()
