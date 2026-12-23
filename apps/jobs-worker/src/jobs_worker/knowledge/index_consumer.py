"""One bounded, supervised index stage following the durable 08-C handoff."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from functools import partial
from typing import cast
from uuid import NAMESPACE_URL, UUID, uuid5

from agent_contracts.knowledge_indexing import (
    IndexArtifact,
    IndexedPoint,
    IndexedVector,
    vector_digest,
)
from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import parse_processing
from agent_contracts.model_contracts import ModelEmbeddingRequest
from agent_runtime.knowledge_api import (
    IngestModelScope,
    KnowledgeChunk,
    ModelGateway,
    ModelGatewayError,
    QdrantVectorIndex,
    RetrievalScope,
    RetrievalUnavailable,
)
from platform_common.execution import LeaseIdentity
from platform_common.ingest_authority import IngestAuthorityDenied, SessionAuthorityUnavailable
from platform_common.knowledge_sources import (
    validate_normalized_source,
    validate_parse_manifest,
    validate_source_chunks,
)
from pydantic import JsonValue
from sqlalchemy.exc import SQLAlchemyError

from jobs_worker.leases import LostJobLeaseError

from .index_repository import IndexRepository
from .processing_artifacts import ProcessingIntegrityError, digest, pointer
from .processing_storage import ProcessingCommitUnconfirmed, ProcessingObjectPort

logger = logging.getLogger(__name__)


async def _index_io[T](function: Callable[[], T]) -> T:
    """Drain an in-flight bounded HTTP call before releasing the owned client."""
    task = asyncio.create_task(asyncio.to_thread(function))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except (RetrievalUnavailable, ValueError):
            if cancelled:
                raise asyncio.CancelledError from None
            raise
    if cancelled:
        await asyncio.gather(task, return_exceptions=True)
        raise asyncio.CancelledError
    return task.result()


class IndexConsumer:
    def __init__(
        self,
        repository: IndexRepository,
        objects: ProcessingObjectPort,
        gateway: ModelGateway,
        index: QdrantVectorIndex,
        *,
        model_config_id: UUID,
        collection: str,
        heartbeat_seconds: float = 1,
    ) -> None:
        if (
            index.collection != collection
            or not repository.index_stage
            or "embeddings" not in gateway.ready_capabilities
            or not 0 < heartbeat_seconds < repository.lease_seconds
        ):
            raise ValueError("index_stage_configuration_invalid")
        self.repository, self.objects, self.gateway, self.index = (
            repository,
            objects,
            gateway,
            index,
        )
        self.model_config_id, self.collection = model_config_id, collection
        self.heartbeat_seconds = heartbeat_seconds
        self._active: asyncio.Task[None] | None = None
        self._stopping = False

    def stop(self) -> None:
        self._stopping = True
        if self._active is not None:
            self._active.cancel()

    async def aclose(self) -> None:
        self.stop()
        if self._active is not None:
            await asyncio.gather(self._active, return_exceptions=True)
        await _index_io(self.index.close)

    async def _load(self, lease: LeaseIdentity) -> tuple[KnowledgeChunk, ...]:
        snapshot = await self.repository.barrier(lease)
        r = snapshot.row
        raw = await self.objects.get(
            str(r["parse_manifest_ref"]),
            str(r["parse_manifest_sha256"]),
            int(r["parse_manifest_size_bytes"]),
        )
        manifest = parse_processing("ParseManifest", raw, limit_bytes=33554432)
        normalized = await self.objects.get(
            str(r["normalized_ref"]),
            str(r["normalized_artifact_sha256"]),
            int(r["normalized_size_bytes"]),
        )
        document = parse_processing("NormalizedArtifact", normalized, limit_bytes=33554432)
        identity = {
            key: str(r[key])
            for key in (
                "tenant_id",
                "workspace_id",
                "base_id",
                "document_id",
                "document_version_id",
            )
        }
        try:
            validate_parse_manifest(manifest, identity)
            validate_normalized_source(manifest, document)
        except ValueError:
            raise ProcessingIntegrityError("index_manifest_binding") from None
        if manifest["processing_profile_sha256"] != r["processing_profile_sha256"]:
            raise ProcessingIntegrityError("index_normalized_binding")
        if (
            manifest["normalized"]
            != {
                "key": r["normalized_ref"],
                "sha256": r["normalized_artifact_sha256"],
                "size_bytes": r["normalized_size_bytes"],
            }
            or manifest["original"]
            != {
                "key": r["object_key"],
                "sha256": str(r["checksum_sha256"]).strip(),
                "size_bytes": r["file_size_bytes"],
            }
            or document["text_sha256"] != r["normalized_text_sha256"]
        ):
            raise ProcessingIntegrityError("index_manifest_pointer_mismatch")
        saved = await self.repository.chunks(lease)
        try:
            validate_source_chunks(manifest, document, saved)
        except ValueError:
            raise ProcessingIntegrityError("index_chunk_set_mismatch") from None
        members = cast(list[dict[str, JsonValue]], manifest["chunks"])
        chunks = []
        for row, member in zip(saved, members, strict=True):
            metadata = cast(dict[str, JsonValue], row["metadata"])
            if (
                row["token_count"] != member["token_count"]
                or metadata["embedding_input_hash"] != member["embedding_input_hash"]
            ):
                raise ProcessingIntegrityError("index_chunk_set_mismatch")
            content = str(row["content"])
            chunks.append(
                KnowledgeChunk(
                    RetrievalScope(self.repository.tenant_id, self.repository.workspace_id),
                    UUID(str(r["base_id"])),
                    UUID(str(r["document_id"])),
                    UUID(str(r["document_version_id"])),
                    UUID(str(row["id"])),
                    content,
                )
            )
        return tuple(chunks)

    async def _prepare(self, lease: LeaseIdentity) -> None:
        plan = await self.repository.pin(lease, self.model_config_id, self.collection)
        chunks = await self._load(lease)
        saved = await self.repository.chunks(lease)

        async def revalidate() -> object:
            return await self.repository.barrier(lease)

        snapshot = await self.repository.barrier(lease)
        scope = IngestModelScope(lease, UUID(str(snapshot.row["user_id"])), revalidate)
        vectors = []
        for start in range(0, len(chunks), 32):
            batch = chunks[start : start + 32]
            inputs = []
            for row in saved[start : start + 32]:
                metadata = cast(dict[str, JsonValue], row["metadata"])
                heading = "\n".join(str(x) for x in cast(list[JsonValue], metadata["heading_path"]))
                value = (heading + "\n" if heading else "") + str(row["content"])
                if digest(("passage: " + value).encode()) != metadata["embedding_input_hash"]:
                    raise ProcessingIntegrityError("index_embedding_input_mismatch")
                inputs.append(value)
            request = ModelEmbeddingRequest(
                request_id=uuid5(
                    NAMESPACE_URL,
                    f"ingest:{lease.job_id}:{plan.sha256}:{start}:{digest(canonical_intake(cast(JsonValue, inputs)))}",
                ),
                tenant_id=self.repository.tenant_id,
                workspace_id=self.repository.workspace_id,
                model_config_id=plan.model_config_id,
                model_id=plan.model,
                inputs=inputs,
                purpose="passage",
            )
            async with self.repository.factory() as session:
                response = await self.gateway.embed_ingest(session, request, scope)
            if response.usage.input_tokens != sum(
                int(str(row["token_count"])) for row in saved[start : start + 32]
            ):
                raise ProcessingIntegrityError("index_token_count_mismatch")
            for chunk, vector in zip(batch, response.embeddings, strict=True):
                await self.repository.barrier(lease)
                try:
                    await _index_io(partial(self.index.verify_points, [chunk], [vector]))
                except RetrievalUnavailable as exc:
                    if str(exc) != "qdrant_index_missing_or_stale":
                        raise
                    async with self.repository.remote_write(
                        lease, chunk.point_id, vector_digest(vector), 384 * 4
                    ):
                        await _index_io(partial(self.index.upsert_verified, chunk, vector))
                vectors.append(
                    IndexedVector(
                        point=IndexedPoint(
                            chunk_id=chunk.chunk_id,
                            point_id=UUID(chunk.point_id),
                            content_sha256=chunk.content_hash,
                            vector_sha256=vector_digest(vector),
                        ),
                        vector=tuple(vector),
                    )
                )
        await self.repository.barrier(lease)
        await _index_io(partial(self.index.verify_document_membership, chunks))
        first = chunks[0]
        artifact = IndexArtifact(
            tenant_id=first.scope.tenant_id,
            workspace_id=first.scope.workspace_id,
            base_id=first.base_id,
            document_id=first.document_id,
            document_version_id=first.document_version_id,
            plan=plan,
            vectors=tuple(vectors),
        )
        raw = canonical_intake(artifact.model_dump(mode="json"))
        ref = pointer(snapshot.prefix + "/index/" + plan.sha256, raw)
        async with self.repository.remote_write(lease, ref.key, ref.sha256, ref.size_bytes):
            await self.objects.put(ref.key, raw)
        if await self.objects.get(ref.key, ref.sha256, ref.size_bytes) != raw:
            raise ProcessingIntegrityError("index_artifact_readback_mismatch")
        try:
            await self.repository.activate(lease, artifact, ref.key, raw)
        except SQLAlchemyError:
            if not await self.repository.confirm(UUID(lease.job_id), artifact):
                raise ProcessingCommitUnconfirmed("index_activation_unconfirmed") from None

    async def run_once(self, worker_id: str) -> bool:
        if self._stopping or self._active is not None:
            return False
        extensions = (".txt", ".md", ".pdf", ".docx", ".pptx")
        for job in await self.repository.candidates(expired=True, extensions=extensions):
            await self.repository.reclaim(job)
        for job in await self.repository.candidates(extensions=extensions):
            try:
                lease = await self.repository.claim(job, worker_id)
            except IngestAuthorityDenied as exc:
                logger.warning("Index claim denied (%s), job=%s", str(exc), job)
                await self.repository.deny_unleased(job)
                continue
            if lease is None:
                continue
            task = asyncio.create_task(self._prepare(lease))
            self._active = task

            async def heartbeat(task: asyncio.Task[None], lease: LeaseIdentity) -> None:
                while not task.done():
                    await asyncio.sleep(self.heartbeat_seconds)
                    if not task.done():
                        try:
                            await self.repository.heartbeat(lease)
                        except (
                            IngestAuthorityDenied,
                            SessionAuthorityUnavailable,
                            SQLAlchemyError,
                            LostJobLeaseError,
                        ) as exc:
                            logger.warning(
                                "Index heartbeat interrupted (%s), job=%s attempt=%s",
                                type(exc).__name__,
                                lease.job_id,
                                lease.attempt,
                            )
                            task.cancel()
                            raise

            beat = asyncio.create_task(heartbeat(task, lease))
            try:
                await task
            except (RetrievalUnavailable, ModelGatewayError) as exc:
                logger.warning(
                    "Index attempt deferred (%s), job=%s attempt=%s",
                    exc.code if isinstance(exc, ModelGatewayError) else type(exc).__name__,
                    lease.job_id,
                    lease.attempt,
                )
                if lease.attempt < 3:
                    await self.repository.retry(lease)
                else:
                    await self.repository.fail_index(lease, "outcome_unknown")
            except (ValueError, ProcessingIntegrityError):
                await self.repository.fail_index(lease, "integrity_mismatch")
            except IngestAuthorityDenied as exc:
                logger.warning(
                    "Index execution denied (%s), job=%s attempt=%s",
                    str(exc),
                    lease.job_id,
                    lease.attempt,
                )
                await self.repository.fail_index(lease, "authority_denied")
            except (
                SQLAlchemyError,
                LostJobLeaseError,
                SessionAuthorityUnavailable,
                ProcessingCommitUnconfirmed,
            ) as exc:
                logger.warning(
                    "Index processing deferred to durable lease recovery (%s), job=%s attempt=%s",
                    type(exc).__name__,
                    lease.job_id,
                    lease.attempt,
                    extra={"job_id": lease.job_id},
                )
                return True
            except asyncio.CancelledError:
                if not beat.done():
                    raise
                # Heartbeat denial cancels work; stale owner cannot activate it.
            finally:
                beat.cancel()
                await asyncio.gather(beat, return_exceptions=True)
                self._active = None
            return True
        return False
