"""Owns Knowledge reconcile leases and exact index repair."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from functools import partial
from uuid import UUID

from agent_contracts.knowledge_indexing import IndexArtifact
from agent_contracts.knowledge_processing import parse_processing
from platform_common.ingest_authority import (
    IngestAuthorityDenied,
    IngestGrantCipher,
    SessionAuthorityPort,
    SessionAuthorityUnavailable,
)
from platform_common.knowledge_index import QdrantVectorIndex
from platform_common.knowledge_maintenance import rebuild_binding
from platform_common.knowledge_sources import (
    validate_normalized_source,
    validate_parse_manifest,
    validate_source_chunks,
)
from platform_common.knowledge_types import KnowledgeChunk, RetrievalScope, RetrievalUnavailable
from platform_common.object_contracts import (
    RunDataIntegrityError,
    RunDataNotFoundError,
    RunDataStorageUnavailableError,
)
from platform_common.rls import set_rls_context
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from .index_consumer import _index_io
from .processing_storage import ProcessingObjectPort

SCOPE = "tenant_id=:tenant_id AND workspace_id=:workspace_id"
JOB = " FROM runtime.jobs WHERE " + SCOPE + " AND id=:id AND knowledge_operation_kind='rebuild'"


class MaintenanceStale(RuntimeError):
    """The pinned state or lease is no longer current."""


class KnowledgeMaintenance:
    def __init__(
        self,
        factory: Callable[[], AsyncSession],
        tenant: UUID,
        workspace: UUID,
        cipher: IngestGrantCipher,
        sessions: SessionAuthorityPort,
        objects: ProcessingObjectPort,
        index: QdrantVectorIndex,
    ) -> None:
        self.factory, self.tenant_id, self.workspace_id = factory, tenant, workspace
        self.cipher, self.sessions, self.objects, self.index = cipher, sessions, objects, index
        self._slot = asyncio.Lock()

    @property
    def params(self) -> dict[str, object]:
        return {"tenant_id": self.tenant_id, "workspace_id": self.workspace_id}

    @asynccontextmanager
    async def transaction(self, user: UUID | None = None) -> AsyncIterator[AsyncSession]:
        async with self.factory() as session, session.begin():
            await session.execute(text("SET LOCAL lock_timeout='2s'"))
            await session.execute(text("SET LOCAL statement_timeout='10s'"))
            await set_rls_context(
                session,
                tenant_id=str(self.tenant_id),
                workspace_id=str(self.workspace_id),
                user_id=str(user) if user else None,
            )
            yield session

    async def _claim(self, worker: str) -> RowMapping | None:
        async with self.transaction() as session:
            await session.execute(
                text(
                    """
                UPDATE runtime.jobs SET status='dead', knowledge_completed_at=clock_timestamp(),
                  knowledge_error_code='attempts_exhausted',leased_by=NULL,leased_until=NULL,lease_token=NULL
                WHERE """
                    + SCOPE
                    + """ AND knowledge_operation_kind='rebuild'
                  AND status='leased' AND leased_until<=clock_timestamp() AND attempt>=max_attempts
            """
                ),
                self.params,
            )
            return (
                (
                    await session.execute(
                        text(
                            """
                WITH candidate AS (
                    SELECT id FROM runtime.jobs WHERE """
                            + SCOPE
                            + """
                      AND knowledge_operation_kind='rebuild' AND attempt<max_attempts
                      AND ((status='queued' AND available_at<=clock_timestamp())
                        OR (status='leased' AND leased_until<=clock_timestamp()))
                    ORDER BY available_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE runtime.jobs SET status='leased',leased_by=:worker,
                    knowledge_write_unconfirmed=knowledge_write_unconfirmed OR knowledge_write_token IS NOT NULL,
                    lease_token=gen_random_uuid(),leased_until=clock_timestamp()+interval '60 seconds',attempt=attempt+1
                WHERE """
                            + SCOPE
                            + """ AND id=(SELECT id FROM candidate)
                RETURNING *,clock_timestamp() AS db_now
            """
                        ),
                        {**self.params, "worker": worker},
                    )
                )
                .mappings()
                .one_or_none()
            )

    def _lease(self, job: RowMapping) -> dict[str, object]:
        return {
            **self.params,
            "id": job["id"],
            "token": job["lease_token"],
            "worker": job["leased_by"],
            "attempt": job["attempt"],
        }

    async def _current(
        self,
        job: RowMapping,
        *,
        permit: tuple[str, str, int] | None = None,
        clear: str | None = None,
        complete: bool = False,
        sources: bool = False,
    ) -> tuple[RowMapping, list[RowMapping]]:
        binding = self.cipher.open_rebuild(
            job["knowledge_authority"],
            rebuild_binding(job),
            job["knowledge_expires_at"],
            now=job["db_now"],
        )
        evidence = await self.sessions.verify(binding)
        params = {
            **self._lease(job),
            "user": binding.user_id,
            "issuer": binding.issuer,
            "subject": binding.subject,
            "doc": job["knowledge_document_id"],
            "version": job["knowledge_version_id"],
        }
        async with self.transaction(binding.user_id) as session:
            role = (
                await session.execute(
                    text("""
                SELECT m.role FROM iam.memberships m JOIN iam.users u ON u.id=m.user_id
                JOIN iam.workspaces w ON (w.tenant_id,w.id)=(m.tenant_id,m.workspace_id)
                JOIN iam.tenants t ON t.id=m.tenant_id
                WHERE m.tenant_id=:tenant_id AND m.workspace_id=:workspace_id AND m.user_id=:user
                    AND u.issuer=:issuer AND u.subject=:subject
                    AND m.status='active' AND w.status='active' AND t.status='active' FOR SHARE OF m,w,t,u
            """),
                    params,
                )
            ).scalar_one_or_none()
            if role is None:
                raise IngestAuthorityDenied("maintenance_membership_denied")
            base = (
                (
                    await session.execute(
                        text(
                            """
                SELECT id,visibility FROM knowledge.bases WHERE """
                            + SCOPE
                            + """
                  AND id=(SELECT base_id FROM knowledge.documents WHERE """
                            + SCOPE
                            + """ AND id=:doc)
                FOR UPDATE
            """
                        ),
                        params,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if base is None:
                raise MaintenanceStale("maintenance_document_missing")
            permissions = set(
                (
                    await session.execute(
                        text(
                            """
                SELECT permission FROM knowledge.base_grants WHERE """
                            + SCOPE
                            + """
                  AND base_id=:base AND ((principal_kind='role' AND principal_key=:role)
                  OR (principal_kind='user' AND principal_key=:principal)) ORDER BY id FOR SHARE
            """
                        ),
                        {
                            **params,
                            "role": role,
                            "base": base["id"],
                            "principal": str(binding.user_id),
                        },
                    )
                ).scalars()
            )
            if "manage" not in permissions or (
                "read" not in permissions and base["visibility"] != "workspace"
            ):
                raise IngestAuthorityDenied("maintenance_grant_denied")
            document = (
                (
                    await session.execute(
                        text(
                            """
                SELECT revision,deletion_epoch,deleted_at,purge_claim_id FROM knowledge.documents
                  WHERE """
                            + SCOPE
                            + """ AND id=:doc FOR UPDATE
            """
                        ),
                        params,
                    )
                )
                .mappings()
                .one()
            )
            version = (
                (
                    await session.execute(
                        text(
                            """
                SELECT * FROM knowledge.document_versions
                  WHERE """
                            + SCOPE
                            + """ AND id=:version AND document_id=:doc FOR UPDATE
            """
                        ),
                        params,
                    )
                )
                .mappings()
                .one_or_none()
            )
            locked = (
                (await session.execute(text("SELECT *" + JOB + " FOR UPDATE"), params))
                .mappings()
                .one()
            )
            now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            evidence.require_fresh()
            if (
                locked["status"] != "leased"
                or locked["lease_token"] != job["lease_token"]
                or locked["leased_by"] != job["leased_by"]
                or locked["attempt"] != job["attempt"]
                or locked["leased_until"] <= now
                or locked["knowledge_expires_at"] <= now
                or min(evidence.idle_expires_at, evidence.absolute_expires_at) <= now
                or document["revision"] != job["knowledge_expected_revision"]
                or document["deletion_epoch"] != job["knowledge_expected_epoch"]
                or document["purge_claim_id"] is not None
                or (
                    document["deleted_at"] is not None
                    and now >= document["deleted_at"] + timedelta(hours=720)
                )
                or version is None
                or version["intake_contract_version"] != "2.0"
                or version["status"] not in ("ready", "published", "superseded")
                or not version["knowledge_write_tracked"]
                or version["knowledge_write_unconfirmed"]
                or version["knowledge_write_token"] is not None
                or version["index_artifact_ref"] != job["payload_ref"]
                or version["index_artifact_sha256"] != job["knowledge_content_sha256"]
            ):
                raise MaintenanceStale("maintenance_snapshot_changed")
            unresolved = (
                await session.execute(
                    text("""
                SELECT 1 FROM runtime.jobs r JOIN knowledge.ingestion_jobs i
                  ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(r.tenant_id,r.workspace_id,r.id)
                WHERE r.tenant_id=:tenant_id AND r.workspace_id=:workspace_id AND i.document_version_id=:version
                  AND (r.knowledge_write_token IS NOT NULL OR r.knowledge_write_unconfirmed
                    OR r.status IN ('queued','leased')) LIMIT 1
            """),
                    params,
                )
            ).scalar_one_or_none()
            if unresolved is not None:
                raise MaintenanceStale("maintenance_writer_unconfirmed")
            if permit is not None:
                ref, digest, size = permit
                if (
                    locked["knowledge_write_ref"] is not None
                    and (
                        locked["knowledge_write_ref"],
                        locked["knowledge_write_sha256"],
                        locked["knowledge_write_size_bytes"],
                    )
                    != permit
                ):
                    raise MaintenanceStale("maintenance_write_unresolved")
                await session.execute(
                    text(
                        """
                    UPDATE runtime.jobs SET knowledge_write_token=:token,knowledge_write_epoch=:epoch,
                      knowledge_write_ref=:ref,knowledge_write_sha256=:digest,knowledge_write_size_bytes=:size
                    WHERE """
                        + SCOPE
                        + """ AND id=:id
                """
                    ),
                    {
                        **params,
                        "epoch": document["deletion_epoch"],
                        "ref": ref,
                        "digest": digest,
                        "size": size,
                    },
                )
            if clear is not None:
                if locked["knowledge_write_ref"] != clear:
                    raise MaintenanceStale("maintenance_write_unresolved")
                await self._clear(session, params)
            if complete:
                if locked["knowledge_write_ref"] is not None:
                    raise MaintenanceStale("maintenance_write_unresolved")
                await self._complete(session, params)
            else:
                await session.execute(
                    text(
                        """
                    UPDATE runtime.jobs SET leased_until=clock_timestamp()+interval '60 seconds'
                    WHERE """
                        + SCOPE
                        + """ AND id=:id
                """
                    ),
                    params,
                )
            chunk_rows: list[RowMapping] = []
            if sources:
                chunk_rows = list(
                    (
                        await session.execute(
                            text("""
                    SELECT c.id,c.ordinal,c.content,c.metadata,r.collection_name,r.embedding_model,
                      r.embedding_revision,r.state,r.point_id,r.content_sha256,r.vector_sha256
                    FROM knowledge.chunks c LEFT JOIN knowledge.vector_refs r
                      ON (r.tenant_id,r.workspace_id,r.chunk_id)=(c.tenant_id,c.workspace_id,c.id)
                    WHERE c.tenant_id=:tenant_id AND c.workspace_id=:workspace_id AND c.document_version_id=:version
                    ORDER BY c.ordinal LIMIT 10001
                """),
                            params,
                        )
                    ).mappings()
                )
            return version, chunk_rows

    async def _clear(self, session: AsyncSession, params: dict[str, object]) -> None:
        await session.execute(
            text(
                """
            UPDATE runtime.jobs SET knowledge_write_token=NULL,knowledge_write_epoch=NULL,
                knowledge_write_ref=NULL,knowledge_write_sha256=NULL,knowledge_write_size_bytes=NULL
            WHERE """
                + SCOPE
                + """ AND id=:id
        """
            ),
            params,
        )

    async def _complete(self, session: AsyncSession, params: dict[str, object]) -> None:
        await session.execute(
            text(
                """
            UPDATE runtime.jobs SET status='done',knowledge_completed_at=clock_timestamp(),
                knowledge_error_code=NULL,leased_by=NULL,leased_until=NULL,lease_token=NULL
            WHERE """
                + SCOPE
                + """ AND id=:id
        """
            ),
            params,
        )
        await session.execute(
            text("""
            INSERT INTO governance.audit_events(tenant_id,workspace_id,actor_subject,action,
              resource_type,resource_id,outcome)
            VALUES(:tenant_id,:workspace_id,CAST(CAST(:user AS uuid) AS text),'knowledge.index.rebuild.completed',
              'knowledge_maintenance',CAST(CAST(:id AS uuid) AS text),'succeeded')
        """),
            params,
        )

    async def _fail(self, job: RowMapping, code: str, *, retry: bool) -> None:
        async with self.transaction() as session:
            await session.execute(
                text(
                    """
                UPDATE runtime.jobs SET
                  status=CASE WHEN :retry AND attempt<max_attempts THEN 'queued' ELSE 'dead' END,
                  knowledge_completed_at=CASE WHEN :retry AND attempt<max_attempts THEN NULL ELSE clock_timestamp() END,
                  knowledge_error_code=:error, leased_by=NULL,leased_until=NULL,lease_token=NULL,
                  available_at=clock_timestamp()+make_interval(secs=>LEAST(60,POWER(2,attempt)::int))
                WHERE """
                    + SCOPE
                    + """ AND id=:id AND status='leased'
                  AND lease_token=:token AND leased_by=:worker AND attempt=:attempt AND leased_until>clock_timestamp()
            """
                ),
                {**self._lease(job), "error": code, "retry": retry},
            )

    async def _artifact(
        self, job: RowMapping, version: RowMapping, rows: list[RowMapping]
    ) -> tuple[IndexArtifact, tuple[KnowledgeChunk, ...]]:
        data = await self.objects.get(
            job["payload_ref"],
            job["knowledge_content_sha256"],
            version["index_artifact_size_bytes"],
        )
        artifact = IndexArtifact.model_validate_json(data)
        proof = artifact.proof()
        if (
            (
                artifact.tenant_id,
                artifact.workspace_id,
                artifact.document_id,
                artifact.document_version_id,
                artifact.base_id,
            )
            != (
                self.tenant_id,
                self.workspace_id,
                job["knowledge_document_id"],
                job["knowledge_version_id"],
                version["base_id"],
            )
            or artifact.plan.collection != self.index.collection
            or artifact.plan.sha256 != version["index_plan_sha256"]
            or artifact.plan.manifest_sha256 != version["parse_manifest_sha256"]
            or proof.sha256 != version["index_verified_sha256"]
            or proof.model_dump(mode="json") != version["index_proof"]
            or len(rows) != len(artifact.vectors)
        ):
            raise ValueError("maintenance_index_proof_mismatch")
        manifest = parse_processing(
            "ParseManifest",
            await self.objects.get(
                version["parse_manifest_ref"],
                version["parse_manifest_sha256"],
                version["parse_manifest_size_bytes"],
            ),
            limit_bytes=33554432,
        )
        normalized = parse_processing(
            "NormalizedArtifact",
            await self.objects.get(
                version["normalized_ref"],
                version["normalized_artifact_sha256"],
                version["normalized_size_bytes"],
            ),
            limit_bytes=33554432,
        )
        validate_parse_manifest(
            manifest,
            {
                "tenant_id": str(self.tenant_id),
                "workspace_id": str(self.workspace_id),
                "base_id": str(artifact.base_id),
                "document_id": str(artifact.document_id),
                "document_version_id": str(artifact.document_version_id),
            },
        )
        validate_normalized_source(manifest, normalized)
        await asyncio.to_thread(
            validate_source_chunks,
            manifest,
            normalized,
            tuple(
                {
                    "id": str(row["id"]),
                    "ordinal": row["ordinal"],
                    "content": row["content"],
                    "metadata": row["metadata"],
                }
                for row in rows
            ),
        )
        chunks = tuple(
            KnowledgeChunk(
                RetrievalScope(self.tenant_id, self.workspace_id),
                artifact.base_id,
                artifact.document_id,
                artifact.document_version_id,
                row["id"],
                row["content"],
            )
            for row in rows
        )
        for chunk, row, member in zip(chunks, rows, artifact.vectors, strict=True):
            point = member.point
            if (str(point.point_id), point.chunk_id, point.content_sha256, point.vector_sha256) != (
                chunk.point_id,
                chunk.chunk_id,
                chunk.content_hash,
                row["vector_sha256"],
            ) or (
                row["point_id"],
                row["content_sha256"],
                row["collection_name"],
                row["state"],
                row["embedding_model"],
                row["embedding_revision"],
            ) != (
                point.point_id,
                point.content_sha256,
                artifact.plan.collection,
                "indexed",
                artifact.plan.model,
                artifact.plan.revision,
            ):
                raise ValueError("maintenance_point_binding_mismatch")
        return artifact, chunks

    async def _rebuild(self, job: RowMapping) -> None:
        version, rows = await self._current(job, sources=True)
        artifact, chunks = await self._artifact(job, version, rows)
        await self._current(job)
        await _index_io(self.index.ensure_collection)
        await _index_io(partial(self.index.verify_document_membership, chunks, allow_missing=True))
        missing = []
        # Preflight every expected point before writing any. A corrupt point never
        # gets converted into an absence and no foreign point is overwritten.
        for start in range(0, len(chunks), 32):
            await self._current(job)
            batch = chunks[start : start + 32]
            entries = artifact.vectors[start : start + 32]
            present = await _index_io(
                partial(
                    self.index.verify_points,
                    batch,
                    [entry.vector for entry in entries],
                    allow_missing=True,
                )
            )
            missing.extend(
                (chunk, entry)
                for chunk, entry in zip(batch, entries, strict=True)
                if chunk.point_id not in present
            )
        pending = job["knowledge_write_ref"]
        if pending is not None:
            match = next(
                (
                    (chunk, entry)
                    for chunk, entry in zip(chunks, artifact.vectors, strict=True)
                    if pending == chunk.point_id
                    and job["knowledge_write_sha256"] == entry.point.vector_sha256
                ),
                None,
            )
            if match is None:
                raise ValueError("maintenance_pending_point_mismatch")
            # This is the same pinned ID, vector and payload even when the old
            # transport outcome is unknown. No later operation may overwrite it.
            chunk, entry = match
            if any(chunk.point_id == item[0].point_id for item in missing):
                await self._current(
                    job, permit=(chunk.point_id, entry.point.vector_sha256, 384 * 4)
                )
                await _index_io(partial(self.index.upsert_verified, chunk, entry.vector))
            await self._current(job, clear=chunk.point_id)
            missing = [item for item in missing if item[0].point_id != pending]
        for chunk, entry in missing:
            await self._current(job, permit=(chunk.point_id, entry.point.vector_sha256, 384 * 4))
            if not await _index_io(
                partial(self.index.verify_points, [chunk], [entry.vector], allow_missing=True)
            ):
                await _index_io(partial(self.index.upsert_verified, chunk, entry.vector))
            await self._current(job, clear=chunk.point_id)
        for start in range(0, len(chunks), 32):
            await self._current(job)
            await _index_io(
                partial(
                    self.index.verify_points,
                    chunks[start : start + 32],
                    [v.vector for v in artifact.vectors[start : start + 32]],
                )
            )
        await _index_io(partial(self.index.verify_document_membership, chunks))
        await self._current(job, complete=True)

    async def run_once(self, worker: str) -> bool:
        async with self._slot:
            job = await self._claim(worker)
            if job is None:
                return False
            try:
                await self._rebuild(job)
            except IngestAuthorityDenied:
                await self._fail(job, "authority_denied", retry=False)
            except MaintenanceStale:
                await self._fail(job, "stale_version", retry=False)
            except (SessionAuthorityUnavailable, RunDataStorageUnavailableError, TimeoutError):
                await self._fail(job, "backend_unavailable", retry=True)
            except RetrievalUnavailable as error:
                transient = str(error) in {
                    "qdrant_request_unconfirmed",
                    "qdrant_write_not_confirmed",
                }
                await self._fail(
                    job, "backend_unavailable" if transient else "index_integrity", retry=transient
                )
            except (ValueError, RunDataIntegrityError, RunDataNotFoundError):
                await self._fail(job, "index_integrity", retry=False)
            return True

    async def aclose(self) -> None:
        async with self._slot:
            await _index_io(self.index.close)
