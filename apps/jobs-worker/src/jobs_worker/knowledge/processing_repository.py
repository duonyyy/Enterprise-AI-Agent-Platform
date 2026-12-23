"""Knowledge parse-stage SQL owner. Network/crypto precede short domain locks.

This owner is intentionally not registered as a parser in the worker: admission
and storage do not qualify an execution backend. No generic queue completion,
fake Run, implicit backlog authorization, vector writes or ingestion success.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import cast
from uuid import UUID, uuid4

from agent_contracts.knowledge_intake import canonical_intake
from platform_common.execution import LeaseIdentity
from platform_common.ingest_authority import (
    IngestAuthorityDenied,
    IngestEnvelope,
    IngestGrantCipher,
    SessionAuthorityPort,
    SessionEvidence,
    grant_parent,
)
from platform_common.rls import set_rls_context
from pydantic import JsonValue
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from jobs_worker.leases import LostJobLeaseError, require_current_lease


@dataclass(frozen=True, slots=True)
class ProcessingSnapshot:
    row: RowMapping = field(repr=False)

    @property
    def artifact_values(self) -> Mapping[str, object]:
        return {str(key): value for key, value in self.row.items()}

    def aad(self) -> dict[str, JsonValue]:
        r = self.row
        return {
            **{
                key: str(r[key])
                for key in (
                    "tenant_id",
                    "workspace_id",
                    "base_id",
                    "document_id",
                    "document_version_id",
                    "ingestion_job_id",
                    "runtime_job_id",
                    "user_id",
                )
            },
            "purpose": "knowledge_parse_chunk",
            "revision": "1.0",
            "key_id": str(r["ingest_authority_key_id"]),
            "deletion_epoch": cast(int, r["deletion_epoch"]),
            "original_sha256": str(r["checksum_sha256"]).strip(),
            "intake_sha256": str(r["intake_sha256"]),
            "payload_sha256": str(r["ingest_payload_sha256"]),
            "admission_plan_sha256": str(r["profile_sha256"]),
            "processing_profile_sha256": str(r["processing_profile_sha256"]),
        }

    @property
    def envelope(self) -> IngestEnvelope:
        r = self.row
        return IngestEnvelope(
            bytes(r["ingest_authority_ciphertext"]),
            str(r["ingest_authority_key_id"]),
            cast(datetime, r["ingest_authority_issued_at"]),
            cast(datetime, r["ingest_authority_expires_at"]),
        )

    @property
    def prefix(self) -> str:
        r = self.row
        return f"tenants/{r['tenant_id']}/workspaces/{r['workspace_id']}/knowledge/{r['base_id']}/{r['document_id']}/{r['document_version_id']}"


SELECT_SNAPSHOT = """SELECT
 j.*,j.id AS runtime_job_id,i.id AS ingestion_job_id,i.status AS ingestion_status,
 i.attempt AS ingestion_attempt,v.id AS document_version_id,v.document_id,v.base_id,
 COALESCE(i.retry_actor_id,v.uploader_id) AS user_id,v.uploader_id,i.retry_actor_id,
 original_job.runtime_job_id AS intake_runtime_job_id,
 v.checksum_sha256,v.profile_sha256,v.processing_profile,
 v.processing_profile_sha256,v.intake_contract_version,v.receipt_phase,v.object_key,
 v.intake_ref,v.intake_sha256,v.intake_size_bytes,v.file_size_bytes,v.admission_plan,
 v.parse_manifest_ref,v.parse_manifest_sha256,v.normalized_ref,v.normalized_artifact_sha256,
 v.parse_manifest_size_bytes,v.normalized_size_bytes,v.normalized_text_sha256,v.parse_activated_at,
 v.status AS version_status,v.initial_ingestion_job_id,v.knowledge_write_tracked,d.deletion_epoch,d.deleted_at,
 clock_timestamp() AS db_now
 FROM runtime.jobs j JOIN knowledge.ingestion_jobs i
 ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(j.tenant_id,j.workspace_id,j.id)
 JOIN knowledge.document_versions v
 ON (v.tenant_id,v.workspace_id,v.id,COALESCE(v.active_ingestion_job_id,v.initial_ingestion_job_id))=
    (i.tenant_id,i.workspace_id,i.document_version_id,i.id)
 JOIN knowledge.ingestion_jobs original_job ON
 (original_job.tenant_id,original_job.workspace_id,original_job.document_version_id,original_job.id)=
 (v.tenant_id,v.workspace_id,v.id,v.initial_ingestion_job_id)
 JOIN knowledge.documents d ON (d.tenant_id,d.workspace_id,d.id)=(v.tenant_id,v.workspace_id,v.document_id)
 WHERE j.tenant_id=:tenant_id AND j.workspace_id=:workspace_id AND j.id=:job_id
 AND j.job_type='ingest' AND j.run_id IS NULL AND j.ingest_authority_ciphertext IS NOT NULL
 AND v.intake_contract_version='2.0' AND v.receipt_phase='accepted'"""


class ProcessingRepository:
    def __init__(
        self,
        factory: Callable[[], AsyncSession],
        *,
        tenant_id: UUID,
        workspace_id: UUID,
        cipher: IngestGrantCipher,
        sessions: SessionAuthorityPort,
        profile_sha256: str,
        enabled: bool = False,
        backend_available: bool = False,
        lease_seconds: float = 30,
        index_stage: bool = False,
    ) -> None:
        if not 0 < lease_seconds <= 900:
            raise ValueError("parse_lease_limit")
        self.factory, self.tenant_id, self.workspace_id = factory, tenant_id, workspace_id
        self.cipher, self.sessions = cipher, sessions
        self.profile_sha256 = profile_sha256
        self.enabled, self.backend_available = enabled, backend_available
        self.lease_seconds = lease_seconds
        self.index_stage = index_stage

    def params(self, job: UUID) -> dict[str, object]:
        return {"tenant_id": self.tenant_id, "workspace_id": self.workspace_id, "job_id": job}

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncSession]:
        async with self.factory() as s, s.begin():
            try:
                # asyncpg may raise a raw socket/timeout exception while
                # opening the connection for the first statement.
                await set_rls_context(
                    s, tenant_id=str(self.tenant_id), workspace_id=str(self.workspace_id)
                )
            except (ConnectionError, TimeoutError) as exc:
                raise OperationalError(None, None, exc) from exc
            await s.execute(text("SET LOCAL statement_timeout='2s'"))
            await s.execute(text("SET LOCAL lock_timeout='1s'"))
            await s.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            yield s

    async def _snapshot(self, s: AsyncSession, job: UUID) -> ProcessingSnapshot:
        row = (await s.execute(text(SELECT_SNAPSHOT), self.params(job))).mappings().one_or_none()
        if row is None:
            raise IngestAuthorityDenied("ingest_authority_absent")
        return ProcessingSnapshot(row)

    async def inspect(self, job: UUID) -> ProcessingSnapshot:
        async with self.transaction() as s:
            return await self._snapshot(s, job)

    async def deny_unleased(self, job: UUID) -> None:
        """Record a current denial without stealing a lease or authorizing work."""
        before = await self.inspect(job)
        async with self.transaction() as session:
            current = await self._lock_domain(session, before, None, permissions=False)
            if current.row["status"] == "queued":
                await self._close_unleased(session, current, "authority_denied")

    async def authorize(self, job: UUID) -> tuple[ProcessingSnapshot, SessionEvidence]:
        snapshot = await self.inspect(job)
        r = snapshot.row
        if r["processing_profile_sha256"] != self.profile_sha256:
            raise IngestAuthorityDenied("processing_profile_unavailable")
        if (
            hashlib.sha256(
                canonical_intake(cast(dict[str, JsonValue], r["processing_profile"]))
            ).hexdigest()
            != self.profile_sha256
        ):
            raise IngestAuthorityDenied("processing_profile_invalid")
        claims = self.cipher.open(
            snapshot.envelope, snapshot.aad(), now=cast(datetime, r["db_now"])
        )
        parent = await self.sessions.verify(grant_parent(claims))
        return snapshot, parent

    async def _lock_domain(
        self,
        s: AsyncSession,
        before: ProcessingSnapshot,
        parent: SessionEvidence | None,
        *,
        permissions: bool = True,
    ) -> ProcessingSnapshot:
        r = before.row
        p = {
            **self.params(UUID(str(r["runtime_job_id"]))),
            "user_id": r["user_id"],
            "base_id": r["base_id"],
            "document_id": r["document_id"],
            "version_id": r["document_version_id"],
            "ingestion_id": r["ingestion_job_id"],
        }
        # Workspace lock serializes admission to the per-workspace concurrency cap.
        # All owners use IAM -> base -> document -> version -> ingestion -> queue.
        tenant = (
            await s.execute(text("SELECT status FROM iam.tenants WHERE id=:tenant_id FOR SHARE"), p)
        ).scalar_one_or_none()
        workspace = (
            await s.execute(
                text(
                    "SELECT status FROM iam.workspaces WHERE tenant_id=:tenant_id AND id=:workspace_id FOR UPDATE"
                ),
                p,
            )
        ).scalar_one_or_none()
        user = (
            (
                await s.execute(
                    text("SELECT issuer,subject FROM iam.users WHERE id=:user_id FOR SHARE"), p
                )
            )
            .mappings()
            .one_or_none()
        )
        member = (
            (
                await s.execute(
                    text(
                        "SELECT role,status FROM iam.memberships WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND user_id=:user_id FOR SHARE"
                    ),
                    p,
                )
            )
            .mappings()
            .one_or_none()
        )
        await s.execute(
            text(
                "SELECT id FROM knowledge.bases WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:base_id FOR UPDATE"
            ),
            p,
        )
        grants = (
            (
                await s.execute(
                    text("""SELECT permission FROM knowledge.base_grants
          WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND base_id=:base_id
            AND ((principal_kind='user' AND principal_key=:user_key)
            OR (principal_kind='role' AND principal_key=:role)) ORDER BY id FOR SHARE"""),
                    {
                        **p,
                        "user_key": str(r["user_id"]),
                        "role": str(member["role"]) if member else "",
                    },
                )
            )
            .scalars()
            .all()
        )
        await s.execute(
            text(
                "SELECT id FROM knowledge.documents WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:document_id FOR UPDATE"
            ),
            p,
        )
        await s.execute(
            text(
                "SELECT id FROM knowledge.document_versions WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:version_id FOR UPDATE"
            ),
            p,
        )
        await s.execute(
            text(
                "SELECT id FROM knowledge.ingestion_jobs WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:ingestion_id FOR UPDATE"
            ),
            p,
        )
        await s.execute(
            text(
                "SELECT id FROM runtime.jobs WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:job_id FOR UPDATE"
            ),
            p,
        )
        current = await self._snapshot(s, UUID(str(r["runtime_job_id"])))
        if canonical_intake(current.aad()) != canonical_intake(before.aad()):
            raise IngestAuthorityDenied("ingest_binding_changed")
        if permissions:
            if parent is None:
                raise IngestAuthorityDenied("parent_session_absent")
            parent.require_fresh()
            if (
                tenant != "active"
                or workspace != "active"
                or member is None
                or member["status"] != "active"
                or "write" not in grants
                or (
                    current.row["retry_actor_id"] is not None
                    and current.row["user_id"] != current.row["uploader_id"]
                    and "manage" not in grants
                )
                or user is None
                or (user["issuer"], user["subject"])
                != (parent.binding.issuer, parent.binding.subject)
                or current.row["deleted_at"] is not None
                or current.row["version_status"] not in ("draft", "ingesting")
                or current.row["ingestion_status"] not in ("queued", "running")
            ):
                raise IngestAuthorityDenied("current_ingest_permission_denied")
            self.cipher.open(
                current.envelope, current.aad(), now=cast(datetime, current.row["db_now"])
            )
        return current

    async def barrier(self, lease: LeaseIdentity) -> ProcessingSnapshot:
        before, parent = await self.authorize(UUID(lease.job_id))
        async with self.transaction() as s:
            result = await self._lock_domain(s, before, parent)
            await self._fence(s, lease)
            return result

    async def _fence(self, s: AsyncSession, lease: LeaseIdentity) -> None:
        await s.run_sync(lambda sync: require_current_lease(sync.connection(), lease))
        await s.execute(
            text("""SELECT set_config('app.ingest_job',:job,true),
          set_config('app.ingest_worker',:worker,true),set_config('app.ingest_token',:token,true),
          set_config('app.ingest_attempt',:attempt,true)"""),
            {
                "job": lease.job_id,
                "worker": lease.leased_by,
                "token": lease.lease_token,
                "attempt": str(lease.attempt),
            },
        )

    @asynccontextmanager
    async def remote_write(
        self,
        lease: LeaseIdentity,
        ref: str,
        sha256: str,
        size: int,
        *,
        diagnostics: bool = False,
    ) -> AsyncIterator[None]:
        job = UUID(lease.job_id)
        before = await self.inspect(job)
        if not before.row["knowledge_write_tracked"]:
            yield
            return
        parent = None
        if not diagnostics:
            before, parent = await self.authorize(job)
        token = uuid4()
        params = {**self.params(job), "write_token": token, "ref": ref, "sha": sha256, "size": size}
        async with self.transaction() as session:
            snapshot = await self._lock_domain(session, before, parent, permissions=not diagnostics)
            await self._fence(session, lease)
            if snapshot.row["deleted_at"] is not None:
                raise IngestAuthorityDenied("document_deleted")
            await session.execute(
                text("""
                UPDATE runtime.jobs SET
                    knowledge_write_unconfirmed=knowledge_write_unconfirmed OR knowledge_write_token IS NOT NULL,
                    knowledge_write_token=:write_token,knowledge_write_epoch=:epoch,
                    knowledge_write_ref=:ref,knowledge_write_sha256=:sha,knowledge_write_size_bytes=:size
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:job_id
            """),
                {**params, "epoch": snapshot.row["deletion_epoch"]},
            )
        yield
        async with self.transaction() as session:
            await self._lock_domain(session, before, None, permissions=False)
            await self._fence(session, lease)
            await session.execute(
                text("""
                UPDATE runtime.jobs SET knowledge_write_token=NULL,knowledge_write_epoch=NULL,
                    knowledge_write_ref=NULL,knowledge_write_sha256=NULL,knowledge_write_size_bytes=NULL
                WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:job_id
                  AND knowledge_write_token=:write_token
            """),
                params,
            )

    async def claim(self, job: UUID, worker: str) -> LeaseIdentity | None:
        # Missing handler/feature/profile must not consume attempts.
        if not self.enabled or not self.backend_available:
            return None
        preview = await self.inspect(job)
        if preview.row["processing_profile_sha256"] != self.profile_sha256:
            return None
        try:
            before, parent = await self.authorize(job)
        except IngestAuthorityDenied:
            async with self.transaction() as s:
                current = await self._lock_domain(s, preview, None, permissions=False)
                if current.row["status"] == "queued" and (
                    (current.row["parse_manifest_ref"] is not None) == self.index_stage
                ):
                    code = (
                        "authority_expired"
                        if current.row["attempt"] == 0
                        and current.row["ingest_authority_expires_at"] <= current.row["db_now"]
                        else "authority_denied"
                    )
                    await self._close_unleased(s, current, code)
            raise
        async with self.transaction() as s:
            # Share the EXISTING queue coordinator with RUN/reconcile claims.
            # A workspace row lock alone would not serialize their capacity check.
            acquired = (
                await s.execute(
                    text("SELECT pg_try_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
                    {"lock_key": f"run_claim_ws:{self.tenant_id}:{self.workspace_id}"},
                )
            ).scalar_one()
            if not acquired:
                return None
            current = await self._lock_domain(s, before, parent)
            r = current.row
            if (
                r["status"] != "queued"
                or r["available_at"] > r["db_now"]
                or (r["parse_manifest_ref"] is not None) != self.index_stage
            ):
                return None
            if int(r["attempt"]) >= min(int(r["max_attempts"]), 3):
                await self._close_unleased(s, current, "attempts_exhausted")
                return None
            active = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM runtime.jobs WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND status='leased' AND leased_until>clock_timestamp()"
                    ),
                    self.params(job),
                )
            ).scalar_one()
            if active >= 2:
                return None
            if r["processing_profile"]["ocr"] is not None:
                active_ocr = (
                    await s.execute(
                        text("""SELECT count(*) FROM runtime.jobs j
                  JOIN knowledge.ingestion_jobs i ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(j.tenant_id,j.workspace_id,j.id)
                  JOIN knowledge.document_versions v ON (v.tenant_id,v.workspace_id,v.id)=(i.tenant_id,i.workspace_id,i.document_version_id)
                  WHERE j.tenant_id=:tenant_id AND j.workspace_id=:workspace_id
                  AND j.status='leased' AND j.leased_until>clock_timestamp()
                  AND v.processing_profile->'ocr'<>CAST('null' AS jsonb)"""),
                        self.params(job),
                    )
                ).scalar_one()
                if active_ocr >= 1:
                    return None
            token = uuid4()
            p = {
                **self.params(job),
                "worker": worker,
                "token": token,
                "seconds": self.lease_seconds,
            }
            attempt = (
                await s.execute(
                    text("""UPDATE runtime.jobs SET status='leased',leased_by=:worker,
              lease_token=:token,knowledge_protocol_lease_token=:token,
              attempt=attempt+1,leased_until=LEAST(clock_timestamp()+:seconds*interval '1 second',ingest_authority_expires_at)
              WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:job_id RETURNING attempt"""),
                    p,
                )
            ).scalar_one()
            await s.execute(
                text(
                    "UPDATE knowledge.document_versions SET status='ingesting' WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id"
                ),
                {**p, "id": r["document_version_id"]},
            )
            await s.execute(
                text(
                    "UPDATE knowledge.ingestion_jobs SET status='running',attempt=:attempt WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id"
                ),
                {**p, "id": r["ingestion_job_id"], "attempt": attempt},
            )
            parent.require_fresh()
            return LeaseIdentity(
                str(self.tenant_id),
                str(self.workspace_id),
                str(job),
                None,
                worker,
                attempt,
                str(token),
            )

    async def candidates(
        self, *, expired: bool = False, extensions: tuple[str, ...] = (".pdf",)
    ) -> tuple[UUID, ...]:
        """Bounded scoped discovery only; claim/reclaim perform all live checks.

        Legacy NULL authority and already activated C→D jobs are never offered.
        The generic queue consumer remains unable to mutate ingestion jobs.
        """
        if not extensions or any(
            value not in (".txt", ".md", ".pdf", ".docx", ".pptx") for value in extensions
        ):
            raise ValueError("processing_extensions_invalid")
        if not self.enabled or not self.backend_available:
            return ()
        condition = (
            "j.status='leased' AND j.leased_until<=clock_timestamp()"
            if expired
            else """j.status='queued' AND j.available_at<=clock_timestamp()
                AND (SELECT count(*) FROM runtime.jobs active
                     WHERE active.tenant_id=j.tenant_id AND active.workspace_id=j.workspace_id
                       AND active.status='leased' AND active.leased_until>clock_timestamp()) < 2"""
        )
        async with self.transaction() as s:
            values = (
                (
                    await s.execute(
                        text(
                            """SELECT j.id FROM runtime.jobs j
                JOIN knowledge.ingestion_jobs i ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(j.tenant_id,j.workspace_id,j.id)
                JOIN knowledge.document_versions v ON (v.tenant_id,v.workspace_id,v.id,COALESCE(v.active_ingestion_job_id,v.initial_ingestion_job_id))=(i.tenant_id,i.workspace_id,i.document_version_id,i.id)
                WHERE j.tenant_id=:tenant_id AND j.workspace_id=:workspace_id
                AND j.job_type='ingest' AND j.run_id IS NULL AND j.ingest_authority_ciphertext IS NOT NULL
                AND v.intake_contract_version='2.0' AND v.receipt_phase='accepted'
                AND v.processing_profile_sha256=:profile
                AND (v.parse_manifest_ref IS NOT NULL)=:index_stage
                AND v.status IN ('draft','ingesting')
                AND v.admission_plan->>'extension'=ANY(CAST(:extensions AS text[])) AND """
                            + condition
                            + " ORDER BY j.available_at,j.id LIMIT 32"
                        ),
                        {
                            "tenant_id": self.tenant_id,
                            "workspace_id": self.workspace_id,
                            "profile": self.profile_sha256,
                            "extensions": list(extensions),
                            "index_stage": self.index_stage,
                        },
                    )
                )
                .scalars()
                .all()
            )
            return tuple(UUID(str(value)) for value in values)

    async def heartbeat(self, lease: LeaseIdentity) -> None:
        before, parent = await self.authorize(UUID(lease.job_id))
        async with self.transaction() as s:
            current = await self._lock_domain(s, before, parent)
            if (current.row["parse_manifest_ref"] is not None) != self.index_stage:
                raise LostJobLeaseError("Parse stage already activated")
            await self._fence(s, lease)
            await s.execute(
                text("""UPDATE runtime.jobs SET leased_until=LEAST(clock_timestamp()+:seconds*interval '1 second',ingest_authority_expires_at)
              WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:job_id"""),
                {**self.params(UUID(lease.job_id)), "seconds": self.lease_seconds},
            )
            parent.require_fresh()

    async def retry(self, lease: LeaseIdentity) -> None:
        before, parent = await self.authorize(UUID(lease.job_id))
        async with self.transaction() as s:
            r = (await self._lock_domain(s, before, parent)).row
            await self._fence(s, lease)
            if (
                lease.attempt >= min(int(r["max_attempts"]), 3)
                or (r["parse_manifest_ref"] is not None) != self.index_stage
            ):
                raise IngestAuthorityDenied("parse_retry_not_allowed")
            await s.execute(
                text("""UPDATE runtime.jobs SET status='queued',leased_by=NULL,lease_token=NULL,leased_until=NULL,
              available_at=clock_timestamp()+:delay*interval '1 second'
              WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:job_id"""),
                {**self.params(UUID(lease.job_id)), "delay": 5 * lease.attempt},
            )
            parent.require_fresh()

    async def reclaim(self, job: UUID) -> bool:
        denied = False
        before = await self.inspect(job)
        parent = None
        try:
            before, parent = await self.authorize(job)
        except IngestAuthorityDenied:
            denied = True
        async with self.transaction() as s:
            current = await self._lock_domain(s, before, parent, permissions=not denied)
            r = current.row
            if (
                (r["parse_manifest_ref"] is not None) != self.index_stage
                or r["status"] != "leased"
                or r["leased_until"] > r["db_now"]
            ):
                return False
            if denied:
                await self._close_unleased(s, current, "authority_denied")
                return True
            exhausted = int(r["attempt"]) >= min(int(r["max_attempts"]), 3)
            p = {**self.params(job), "dead": exhausted}
            await s.execute(
                text("""UPDATE runtime.jobs SET status=CASE WHEN :dead THEN 'dead' ELSE 'queued' END,
              closed_reason=CASE WHEN :dead THEN 'attempts_exhausted' ELSE NULL END,
              leased_by=NULL,lease_token=NULL,leased_until=NULL
              WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:job_id"""),
                p,
            )
            if exhausted:
                await s.execute(
                    text(
                        "UPDATE knowledge.ingestion_jobs SET status='failed',error_code='attempts_exhausted',finished_at=clock_timestamp() WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id"
                    ),
                    {**p, "id": r["ingestion_job_id"]},
                )
                await s.execute(
                    text(
                        "UPDATE knowledge.document_versions SET status='failed' WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id"
                    ),
                    {**p, "id": r["document_version_id"]},
                )
            if parent is not None:
                parent.require_fresh()
            return True

    async def _close_unleased(
        self, s: AsyncSession, snapshot: ProcessingSnapshot, code: str
    ) -> None:
        """Recovery/admission denial only after domain locks; never steal a live lease."""
        r = snapshot.row
        if (r["parse_manifest_ref"] is not None) != self.index_stage or (
            r["status"] == "leased" and r["leased_until"] > r["db_now"]
        ):
            raise LostJobLeaseError("Cannot close active processing claim")
        p = self.params(UUID(str(r["runtime_job_id"])))
        await s.execute(
            text(
                "UPDATE knowledge.ingestion_jobs SET status='failed',error_code=:code,finished_at=clock_timestamp() WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id"
            ),
            {**p, "code": code, "id": r["ingestion_job_id"]},
        )
        if r["deleted_at"] is None and r["version_status"] in ("draft", "ingesting"):
            await s.execute(
                text(
                    "UPDATE knowledge.document_versions SET status='failed' WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id"
                ),
                {**p, "id": r["document_version_id"]},
            )
        await s.execute(
            text(
                "UPDATE runtime.jobs SET status='dead',closed_reason=:code,leased_by=NULL,leased_until=NULL,lease_token=NULL WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:job_id"
            ),
            {**p, "code": "authority_denied" if code == "authority_expired" else code},
        )

    async def fail(
        self, lease: LeaseIdentity, *, code: str, error_ref: str, error_hash: str, error_size: int
    ) -> None:
        # A denial can be recorded after revocation. It never authorizes content
        # access or activation, and STILL requires the exact current lease.
        if code not in {
            "authority_denied",
            "document_deleted",
            "invalid_encoding",
            "empty_document",
            "unsupported_content",
            "parser_limit",
            "embedding_limit",
            "backend_unavailable",
            "integrity_mismatch",
            "attempts_exhausted",
            "outcome_unknown",
        }:
            raise ValueError("processing_error_code_invalid")
        before = await self.inspect(UUID(lease.job_id))
        expected_error_ref = (
            f"{before.prefix}/processing/{before.row['processing_profile_sha256']}"
            f"/jobs/{lease.job_id}/attempts/{lease.lease_token}/{error_hash}.json"
        )
        if (
            not re.fullmatch(r"[a-f0-9]{64}", error_hash)
            or error_ref != expected_error_ref
            or not 1 <= error_size <= 33554432
        ):
            raise ValueError("processing_error_reference_invalid")
        async with self.transaction() as s:
            r = (await self._lock_domain(s, before, None, permissions=False)).row
            await self._fence(s, lease)
            if r["parse_manifest_ref"] is not None:
                raise LostJobLeaseError("Parse stage already activated")
            p = {
                **self.params(UUID(lease.job_id)),
                "code": code,
                "ref": error_ref,
                "hash": error_hash,
                "size": error_size,
            }
            await s.execute(
                text(
                    "UPDATE knowledge.ingestion_jobs SET status='failed',finished_at=clock_timestamp(),error_code=:code,processing_error_ref=:ref,processing_error_sha256=:hash,processing_error_size_bytes=:size WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id"
                ),
                {**p, "id": r["ingestion_job_id"]},
            )
            if r["deleted_at"] is None and r["version_status"] in ("draft", "ingesting"):
                await s.execute(
                    text(
                        "UPDATE knowledge.document_versions SET status='failed' WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:id"
                    ),
                    {**p, "id": r["document_version_id"]},
                )
            await s.execute(
                text("""UPDATE runtime.jobs SET status='dead',closed_reason=:reason,leased_by=NULL,lease_token=NULL,leased_until=NULL
              WHERE tenant_id=:tenant_id AND workspace_id=:workspace_id AND id=:job_id"""),
                {
                    **p,
                    "reason": "authority_denied"
                    if code in ("authority_denied", "document_deleted")
                    else "outcome_unknown"
                    if code == "outcome_unknown"
                    else "attempts_exhausted"
                    if code == "attempts_exhausted"
                    else "execution_failed",
                },
            )
