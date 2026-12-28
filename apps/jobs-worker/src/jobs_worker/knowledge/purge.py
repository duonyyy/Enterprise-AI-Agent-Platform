"""Scoped purge owner. A claim outlives leases and every external deletion."""

import asyncio
import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from datetime import timedelta
from functools import partial
from typing import Any
from uuid import UUID, uuid4

from agent_contracts.knowledge import validate_knowledge
from agent_contracts.knowledge_intake import canonical_intake
from jsonschema import ValidationError
from platform_common.knowledge_index import QdrantVectorIndex
from platform_common.knowledge_types import KnowledgeChunk, RetrievalScope, RetrievalUnavailable
from platform_common.object_contracts import (
    RunDataIntegrityError,
    RunDataNotFoundError,
    RunDataStorageUnavailableError,
)
from platform_common.object_store import S3SigV4ObjectStore
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from .index_consumer import _index_io
from .maintenance import KnowledgeMaintenance, MaintenanceStale

SCOPE = "tenant_id=:tenant_id AND workspace_id=:workspace_id"
logger = logging.getLogger(__name__)


class KnowledgePurge(KnowledgeMaintenance):
    """Requires an explicitly provisioned non-bypass DB role and storage namespace."""

    def __init__(
        self,
        factory: Callable[[], AsyncSession],
        tenant: UUID,
        workspace: UUID,
        store: S3SigV4ObjectStore,
        index: QdrantVectorIndex,
    ) -> None:
        self.factory, self.tenant_id, self.workspace_id = factory, tenant, workspace
        self.store, self.index = store, index
        self._slot = asyncio.Lock()

    async def _role(self, session: AsyncSession) -> None:
        role = (await session.execute(text("SELECT current_user"))).scalar_one()
        if role != "platform_knowledge_purge":
            raise PermissionError("purge_capability_unavailable")
        active = (
            await session.execute(
                text("""
            SELECT 1 FROM iam.workspaces w JOIN iam.tenants t ON t.id=w.tenant_id
            WHERE w.tenant_id=:tenant_id AND w.id=:workspace_id
              AND w.status='active' AND t.status='active' FOR SHARE OF w,t
        """),
                self.params,
            )
        ).scalar_one_or_none()
        if active is None:
            raise MaintenanceStale("purge_scope_inactive")

    async def _snapshot(
        self, session: AsyncSession, document: UUID, *, claim: UUID | None = None
    ) -> tuple[dict[str, Any], list[RowMapping]]:
        await self._role(session)
        params = {**self.params, "document": document}
        await session.execute(
            text("SELECT governance.lock_knowledge_retention(:tenant_id,:workspace_id)"), params
        )
        policy = (
            (
                await session.execute(
                    text(
                        """
            SELECT legal_hold,revision FROM governance.retention_policies
            WHERE """
                        + SCOPE
                        + """ AND data_class='knowledge_content' FOR UPDATE
        """
                    ),
                    params,
                )
            )
            .mappings()
            .one_or_none()
        )
        if policy is None or (claim is None and policy["legal_hold"]):
            raise MaintenanceStale("purge_policy_unavailable")
        base = (
            await session.execute(
                text("""
            SELECT b.id FROM knowledge.bases b JOIN knowledge.documents d
              ON (d.tenant_id,d.workspace_id,d.base_id)=(b.tenant_id,b.workspace_id,b.id)
            WHERE d.tenant_id=:tenant_id AND d.workspace_id=:workspace_id AND d.id=:document FOR UPDATE OF b
        """),
                params,
            )
        ).scalar_one_or_none()
        if base is None:
            raise MaintenanceStale("purge_document_unavailable")
        doc = (
            (
                await session.execute(
                    text(
                        "SELECT *,clock_timestamp() AS db_now FROM knowledge.documents WHERE "
                        + SCOPE
                        + " AND id=:document FOR UPDATE"
                    ),
                    params,
                )
            )
            .mappings()
            .one()
        )
        if (
            doc["deleted_at"] is None
            or doc["purged_at"] is not None
            or doc["db_now"] < doc["deleted_at"] + timedelta(hours=720)
        ):
            raise MaintenanceStale("purge_not_due")
        if doc["purge_claim_id"] != claim:
            raise MaintenanceStale("purge_claim_changed")
        versions = list(
            (
                await session.execute(
                    text(
                        """
            SELECT * FROM knowledge.document_versions WHERE """
                        + SCOPE
                        + """
              AND document_id=:document ORDER BY id FOR UPDATE
        """
                    ),
                    params,
                )
            ).mappings()
        )
        if not versions or any(
            not v["knowledge_write_tracked"]
            or v["knowledge_write_unconfirmed"]
            or v["knowledge_write_token"] is not None
            or v["receipt_phase"] in ("reserved", "unknown")
            for v in versions
        ):
            raise MaintenanceStale("purge_writer_unconfirmed")
        params["versions"] = [v["id"] for v in versions]
        jobs = list(
            (
                await session.execute(
                    text("""
            SELECT r.* FROM runtime.jobs r LEFT JOIN knowledge.ingestion_jobs i
              ON (i.tenant_id,i.workspace_id,i.runtime_job_id)=(r.tenant_id,r.workspace_id,r.id)
            WHERE r.tenant_id=:tenant_id AND r.workspace_id=:workspace_id
              AND (i.document_version_id=ANY(CAST(:versions AS uuid[])) OR r.knowledge_document_id=:document)
            ORDER BY r.id FOR UPDATE OF r
        """),
                    params,
                )
            ).mappings()
        )
        if any(
            j["knowledge_write_token"] is not None
            or j["knowledge_write_unconfirmed"]
            or (j["knowledge_operation_kind"] != "purge" and j["status"] in ("queued", "leased"))
            for j in jobs
        ):
            raise MaintenanceStale("purge_writer_unconfirmed")
        return {**doc, "policy_revision": policy["revision"]}, versions

    async def _plan(
        self, doc: Mapping[str, Any], versions: list[RowMapping], claim: UUID
    ) -> dict[str, Any]:
        points = []
        all_chunks = []
        async with self.transaction() as session:
            await self._role(session)
            for version in versions:
                rows = list(
                    (
                        await session.execute(
                            text(
                                """
                    SELECT id,content FROM knowledge.chunks WHERE """
                                + SCOPE
                                + """
                      AND document_version_id=:version ORDER BY ordinal
                """
                            ),
                            {**self.params, "version": version["id"]},
                        )
                    ).mappings()
                )
                chunks = tuple(
                    KnowledgeChunk(
                        RetrievalScope(self.tenant_id, self.workspace_id),
                        doc["base_id"],
                        doc["id"],
                        version["id"],
                        r["id"],
                        r["content"],
                    )
                    for r in rows
                )
                for chunk in chunks:
                    all_chunks.append(chunk)
                    points.append(
                        {
                            "version": str(version["id"]),
                            "chunk": str(chunk.chunk_id),
                            "point": chunk.point_id,
                            "content_sha256": chunk.content_hash,
                        }
                    )
        await _index_io(
            partial(
                self.index.document_points,
                RetrievalScope(self.tenant_id, self.workspace_id),
                doc["base_id"],
                doc["id"],
                None,
                all_chunks,
            )
        )
        prefix = f"tenants/{self.tenant_id}/workspaces/{self.workspace_id}/knowledge/{doc['base_id']}/{doc['id']}/"
        mode = await self.store.knowledge_bucket_versioning()
        objects = await self.store.knowledge_object_versions(prefix)
        known_versions = {str(v["id"]) for v in versions}
        if any(key[len(prefix) :].split("/", 1)[0] not in known_versions for key, _ in objects):
            raise MaintenanceStale("purge_inventory_owner_unknown")
        for version in versions:
            if (
                version["index_plan"] is not None
                and version["index_plan"]["collection"] != self.index.collection
            ):
                raise MaintenanceStale("purge_collection_unavailable")
        return {
            "schema_version": "1.0",
            "tenant": str(self.tenant_id),
            "workspace": str(self.workspace_id),
            "document": str(doc["id"]),
            "base": str(doc["base_id"]),
            "claim": str(claim),
            "generation": doc["purge_generation"] + 1,
            "policy_revision": doc["policy_revision"],
            "epoch": doc["deletion_epoch"],
            "revision": doc["revision"],
            "versions": sorted(known_versions),
            "mode": mode,
            "bucket": self.store.default_bucket,
            "collection": self.index.collection,
            "objects": [list(pair) for pair in objects],
            "points": points,
        }

    async def discover(self) -> bool:
        async with self.transaction() as session:
            await self._role(session)
            candidates = list(
                (
                    await session.execute(
                        text(
                            """
                SELECT id FROM knowledge.documents WHERE """
                            + SCOPE
                            + """
                  AND deleted_at<=clock_timestamp()-interval '720 hours' AND purge_claim_id IS NULL
                ORDER BY deleted_at,id LIMIT 20
            """
                        ),
                        self.params,
                    )
                ).scalars()
            )
        for document in candidates:
            try:
                async with self.transaction() as session:
                    doc, versions = await self._snapshot(session, document)
                claim = uuid4()
                plan = await self._plan(doc, versions, claim)
                validate_knowledge("KnowledgePurgePlan", plan)
                raw = canonical_intake(plan)
                digest = hashlib.sha256(raw).hexdigest()
                key = f"tenants/{self.tenant_id}/workspaces/{self.workspace_id}/knowledge-maintenance/{claim}/{digest}.json"
                await self.store.put_immutable_object(
                    bucket=self.store.default_bucket, key=key, data=raw, expected_sha256=digest
                )
                async with self.transaction() as session:
                    current, current_versions = await self._snapshot(session, document)
                    if (
                        current["revision"],
                        current["deletion_epoch"],
                        current["policy_revision"],
                        [v["id"] for v in current_versions],
                    ) != (
                        doc["revision"],
                        doc["deletion_epoch"],
                        doc["policy_revision"],
                        [v["id"] for v in versions],
                    ):
                        raise MaintenanceStale("purge_inventory_changed")
                    params = {
                        **self.params,
                        "document": document,
                        "claim": claim,
                        "key": key,
                        "sha": digest,
                        "size": len(raw),
                        "epoch": doc["deletion_epoch"],
                        "revision": doc["revision"],
                    }
                    await session.execute(
                        text(
                            """
                        UPDATE knowledge.documents SET purge_claim_id=:claim,purge_generation=purge_generation+1,
                            purge_plan_ref=:key,purge_plan_sha256=:sha,purge_plan_size_bytes=:size
                        WHERE """
                            + SCOPE
                            + """ AND id=:document
                    """
                        ),
                        params,
                    )
                    await session.execute(
                        text("""
                        INSERT INTO runtime.jobs(tenant_id,workspace_id,job_type,payload_ref,max_attempts,
                            knowledge_operation_kind,knowledge_document_id,knowledge_claim_id,
                            knowledge_expected_epoch,knowledge_expected_revision,knowledge_content_sha256)
                        VALUES(:tenant_id,:workspace_id,'reconcile',:key,3,'purge',:document,:claim,:epoch,:revision,:sha)
                    """),
                        params,
                    )
                    await session.execute(
                        text("""
                        INSERT INTO governance.audit_events(tenant_id,workspace_id,actor_subject,action,
                          resource_type,resource_id,outcome)
                        VALUES(:tenant_id,:workspace_id,'knowledge-purge','knowledge.document.purge_claimed',
                          'knowledge',CAST(CAST(:document AS uuid) AS text),'succeeded')
                    """),
                        params,
                    )
                return True
            except (
                MaintenanceStale,
                RetrievalUnavailable,
                RunDataStorageUnavailableError,
                ValueError,
                ValidationError,
            ):
                logger.info("knowledge_purge_candidate_unavailable")
                continue
        return False

    async def _claim(self, worker: str) -> RowMapping | None:
        async with self.transaction() as session:
            await self._role(session)
            await session.execute(
                text(
                    """
                UPDATE runtime.jobs SET status='dead',knowledge_completed_at=clock_timestamp(),
                  knowledge_error_code='attempts_exhausted',leased_by=NULL,leased_until=NULL,lease_token=NULL
                WHERE """
                    + SCOPE
                    + """ AND knowledge_operation_kind='purge'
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
                WITH target AS (
                  SELECT id FROM runtime.jobs WHERE """
                            + SCOPE
                            + """
                    AND knowledge_operation_kind='purge' AND attempt<max_attempts
                    AND ((status='queued' AND available_at<=clock_timestamp()) OR
                         (status='leased' AND leased_until<=clock_timestamp()))
                  ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE runtime.jobs SET status='leased',leased_by=:worker,lease_token=gen_random_uuid(),
                  leased_until=clock_timestamp()+interval '60 seconds',attempt=attempt+1
                WHERE """
                            + SCOPE
                            + """ AND id=(SELECT id FROM target) RETURNING *
            """
                        ),
                        {**self.params, "worker": worker},
                    )
                )
                .mappings()
                .one_or_none()
            )

    async def _barrier(
        self, job: RowMapping, progress: int | None = None
    ) -> tuple[dict[str, Any], list[RowMapping]]:
        async with self.transaction() as session:
            doc, versions = await self._snapshot(
                session, job["knowledge_document_id"], claim=job["knowledge_claim_id"]
            )
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT * FROM runtime.jobs WHERE " + SCOPE + " AND id=:id FOR UPDATE"
                        ),
                        self._lease(job),
                    )
                )
                .mappings()
                .one()
            )
            now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            if (
                row["lease_token"] != job["lease_token"]
                or row["status"] != "leased"
                or row["leased_until"] <= now
                or row["attempt"] != job["attempt"]
                or doc["deletion_epoch"] != job["knowledge_expected_epoch"]
                or doc["revision"] != job["knowledge_expected_revision"]
            ):
                raise MaintenanceStale("purge_lease_lost")
            if progress is not None:
                progress = max(progress, row["knowledge_progress"])
            await session.execute(
                text(
                    """
                UPDATE runtime.jobs SET leased_until=clock_timestamp()+interval '60 seconds',
                  knowledge_progress=COALESCE(:progress,knowledge_progress)
                WHERE """
                    + SCOPE
                    + " AND id=:id"
                ),
                {**self._lease(job), "progress": progress},
            )
            return doc, versions

    async def _execute(self, job: RowMapping) -> None:
        doc, versions = await self._barrier(job)
        raw = await self.store.get_verified_object(
            bucket=self.store.default_bucket,
            key=job["payload_ref"],
            expected_sha256=job["knowledge_content_sha256"],
            expected_size_bytes=doc["purge_plan_size_bytes"],
            max_bytes=33554432,
        )
        plan = json.loads(raw)
        validate_knowledge("KnowledgePurgePlan", plan)
        if (plan["claim"], plan["generation"], plan["bucket"], plan["versions"]) != (
            str(job["knowledge_claim_id"]),
            doc["purge_generation"],
            self.store.default_bucket,
            sorted(str(v["id"]) for v in versions),
        ):
            raise MaintenanceStale("purge_plan_mismatch")
        if (
            plan["tenant"],
            plan["workspace"],
            plan["document"],
            plan["epoch"],
            plan["revision"],
            plan["collection"],
        ) != (
            str(self.tenant_id),
            str(self.workspace_id),
            str(doc["id"]),
            doc["deletion_epoch"],
            doc["revision"],
            self.index.collection,
        ):
            raise MaintenanceStale("purge_plan_mismatch")
        prefix = f"tenants/{self.tenant_id}/workspaces/{self.workspace_id}/knowledge/{doc['base_id']}/{doc['id']}/"
        current_objects = set(await self.store.knowledge_object_versions(prefix))
        if not current_objects.issubset({tuple(pair) for pair in plan["objects"]}):
            raise MaintenanceStale("purge_unexpected_objects")
        if await self.store.knowledge_bucket_versioning() != plan["mode"]:
            raise MaintenanceStale("purge_versioning_changed")
        chunks = []
        async with self.transaction() as session:
            for v in versions:
                rows = list(
                    (
                        await session.execute(
                            text(
                                "SELECT id,content FROM knowledge.chunks WHERE "
                                + SCOPE
                                + " AND document_version_id=:v"
                            ),
                            {**self.params, "v": v["id"]},
                        )
                    ).mappings()
                )
                chunks.extend(
                    KnowledgeChunk(
                        RetrievalScope(self.tenant_id, self.workspace_id),
                        doc["base_id"],
                        doc["id"],
                        v["id"],
                        r["id"],
                        r["content"],
                    )
                    for r in rows
                )
        actual = {
            (str(c.document_version_id), str(c.chunk_id), c.point_id, c.content_hash)
            for c in chunks
        }
        if actual != {
            (p["version"], p["chunk"], p["point"], p["content_sha256"]) for p in plan["points"]
        }:
            raise MaintenanceStale("purge_chunk_set_changed")
        by_id = {str(c.chunk_id): c for c in chunks}
        chunks = [by_id[p["chunk"]] for p in plan["points"]]
        await _index_io(
            partial(
                self.index.document_points,
                RetrievalScope(self.tenant_id, self.workspace_id),
                doc["base_id"],
                doc["id"],
                None,
                chunks,
            )
        )
        count = 0
        for chunk in chunks:
            await self._barrier(job)
            await _index_io(partial(self.index.delete_document_point, chunk))
            count += 1
            await self._barrier(job, count)
        for key, version in plan["objects"]:
            await self._barrier(job)
            await self.store.delete_knowledge_object_version(key, version, mode=plan["mode"])
            # A durable acknowledgement is recorded only after inventory proves absence.
            if (key, version) in set(await self.store.knowledge_object_versions(prefix)):
                raise RunDataStorageUnavailableError("purge_object_still_present")
            count += 1
            await self._barrier(job, count)
        if await self.store.knowledge_object_versions(prefix):
            raise MaintenanceStale("purge_unexpected_objects")
        if await _index_io(
            partial(
                self.index.document_points,
                RetrievalScope(self.tenant_id, self.workspace_id),
                doc["base_id"],
                doc["id"],
                None,
                chunks,
            )
        ):
            raise MaintenanceStale("purge_points_remaining")
        await self._finish(job, expected_progress=len(plan["points"]) + len(plan["objects"]))

    async def _finish(self, job: RowMapping, *, expected_progress: int) -> None:
        async with self.transaction() as session:
            doc, _ = await self._snapshot(
                session, job["knowledge_document_id"], claim=job["knowledge_claim_id"]
            )
            params = {**self._lease(job), "document": doc["id"]}
            row = (
                (
                    await session.execute(
                        text(
                            "SELECT * FROM runtime.jobs WHERE " + SCOPE + " AND id=:id FOR UPDATE"
                        ),
                        params,
                    )
                )
                .mappings()
                .one()
            )
            now = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            if (
                row["lease_token"] != job["lease_token"]
                or row["status"] != "leased"
                or row["leased_until"] <= now
                or row["attempt"] != job["attempt"]
                or row["knowledge_progress"] != expected_progress
                or doc["deletion_epoch"] != job["knowledge_expected_epoch"]
                or doc["revision"] != job["knowledge_expected_revision"]
            ):
                raise MaintenanceStale("purge_lease_lost")
            await session.execute(
                text("""
                SELECT set_config('app.purge_job',CAST(CAST(:id AS uuid) AS text),true),
                  set_config('app.purge_token',CAST(CAST(:token AS uuid) AS text),true),
                  set_config('app.purge_attempt',CAST(:attempt AS text),true)
            """),
                {**params, "attempt": str(job["attempt"])},
            )
            await session.execute(
                text("""
                DELETE FROM knowledge.vector_refs r USING knowledge.chunks c,knowledge.document_versions v
                WHERE r.tenant_id=:tenant_id AND r.workspace_id=:workspace_id
                  AND (c.tenant_id,c.workspace_id,c.id)=(r.tenant_id,r.workspace_id,r.chunk_id)
                  AND (v.tenant_id,v.workspace_id,v.id)=(c.tenant_id,c.workspace_id,c.document_version_id)
                  AND v.document_id=:document
            """),
                params,
            )
            await session.execute(
                text("""
                DELETE FROM knowledge.chunks c USING knowledge.document_versions v
                WHERE c.tenant_id=:tenant_id AND c.workspace_id=:workspace_id
                  AND (v.tenant_id,v.workspace_id,v.id)=(c.tenant_id,c.workspace_id,c.document_version_id)
                  AND v.document_id=:document
            """),
                params,
            )
            await session.execute(
                text(
                    """
                UPDATE knowledge.document_versions SET upload_metadata='{}'::jsonb
                WHERE """
                    + SCOPE
                    + " AND document_id=:document AND upload_metadata IS NOT NULL"
                ),
                params,
            )
            await session.execute(
                text(
                    """
                UPDATE knowledge.document_versions SET compaction_annotations=NULL
                WHERE """
                    + SCOPE
                    + " AND document_id=:document AND compaction_annotations IS NOT NULL"
                ),
                params,
            )
            await session.execute(
                text(
                    """
                UPDATE knowledge.documents SET title='[purged]',source_uri=NULL,purged_at=clock_timestamp()
                WHERE """
                    + SCOPE
                    + " AND id=:document"
                ),
                params,
            )
            await session.execute(
                text(
                    """
                UPDATE runtime.jobs SET status='done',knowledge_completed_at=clock_timestamp(),
                  knowledge_error_code=NULL,lease_token=NULL,leased_by=NULL,leased_until=NULL
                WHERE """
                    + SCOPE
                    + " AND id=:id"
                ),
                params,
            )
            await session.execute(
                text("""
                INSERT INTO governance.audit_events(tenant_id,workspace_id,actor_subject,action,
                  resource_type,resource_id,outcome)
                VALUES(:tenant_id,:workspace_id,'knowledge-purge','knowledge.document.purged',
                  'knowledge',CAST(CAST(:document AS uuid) AS text),'succeeded')
            """),
                params,
            )

    async def run_once(self, worker: str) -> bool:
        async with self._slot:
            job = await self._claim(worker)
            if job is None:
                return await self.discover()
            try:
                await self._execute(job)
            except (
                MaintenanceStale,
                ValueError,
                ValidationError,
                RunDataIntegrityError,
                RunDataNotFoundError,
            ):
                await self._fail(job, "index_integrity", retry=False)
            except RunDataStorageUnavailableError:
                await self._fail(job, "backend_unavailable", retry=True)
            except RetrievalUnavailable:
                await self._fail(job, "index_integrity", retry=True)
            return True

    async def continue_claim(self, document: UUID) -> UUID:
        """Explicit operator recovery preserves the old dead job and exact claim."""
        async with self.transaction() as session:
            await self._role(session)
            params = {**self.params, "document": document}
            claim = (
                await session.execute(
                    text(
                        "SELECT purge_claim_id FROM knowledge.documents WHERE "
                        + SCOPE
                        + " AND id=:document"
                    ),
                    params,
                )
            ).scalar_one_or_none()
            if claim is None:
                raise MaintenanceStale("purge_claim_unavailable")
            await self._snapshot(session, document, claim=claim)
            previous = (
                (
                    await session.execute(
                        text(
                            """
                SELECT * FROM runtime.jobs WHERE """
                            + SCOPE
                            + """
                 AND knowledge_claim_id=:claim AND knowledge_operation_kind='purge'
                ORDER BY created_at DESC,id DESC LIMIT 1 FOR UPDATE
            """
                        ),
                        {**params, "claim": claim},
                    )
                )
                .mappings()
                .one()
            )
            if previous["status"] != "dead":
                raise MaintenanceStale("purge_continuation_unavailable")
            identifier = uuid4()
            await session.execute(
                text("""
                INSERT INTO runtime.jobs(tenant_id,workspace_id,id,job_type,payload_ref,max_attempts,
                    knowledge_operation_kind,knowledge_document_id,knowledge_claim_id,
                    knowledge_expected_epoch,knowledge_expected_revision,knowledge_content_sha256,knowledge_progress)
                VALUES(:tenant_id,:workspace_id,:id,'reconcile',:ref,3,'purge',:document,:claim,:epoch,:revision,:sha,:progress)
            """),
                {
                    **params,
                    "id": identifier,
                    "claim": claim,
                    "ref": previous["payload_ref"],
                    "epoch": previous["knowledge_expected_epoch"],
                    "revision": previous["knowledge_expected_revision"],
                    "sha": previous["knowledge_content_sha256"],
                    "progress": previous["knowledge_progress"],
                },
            )
            await session.execute(
                text("""
                INSERT INTO governance.audit_events(tenant_id,workspace_id,actor_subject,action,resource_type,resource_id,outcome)
                VALUES(:tenant_id,:workspace_id,'knowledge-purge','knowledge.document.purge_continued',
                  'knowledge',CAST(CAST(:document AS uuid) AS text),'succeeded')
            """),
                params,
            )
            return identifier
