"""Review and Publish with independent content permission and current session."""

from __future__ import annotations

import asyncio
import hashlib
import time
from typing import cast
from uuid import UUID

from agent_contracts.knowledge_compaction import KnowledgeCompactionAnnotations
from agent_contracts.knowledge_indexing import IndexArtifact, Publication
from agent_contracts.knowledge_processing import parse_processing
from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError, Payload
from control_api.modules.knowledge.models.publication import (
    IndexObjectsPort,
    IndexVerifierPort,
    PublicationPort,
    PublicationSnapshot,
    SourcePointer,
)
from platform_common.ingest_authority import SessionAuthorityPort
from platform_common.knowledge_sources import (
    validate_normalized_source,
    validate_parse_manifest,
    validate_source_chunks,
)
from platform_common.knowledge_types import RetrievalUnavailable
from platform_common.object_contracts import RunDataIntegrityError, RunDataNotFoundError
from pydantic import JsonValue


class SourceReader:
    def __init__(self, objects: IndexObjectsPort) -> None:
        self.objects = objects

    async def _read(self, key: str, sha256: str, size: int) -> bytes:
        try:
            return await self.objects.get(key, sha256, size)
        except RunDataNotFoundError:
            raise KnowledgeError("publication_incomplete", 409) from None

    async def _sources(self, snapshot: PublicationSnapshot) -> None:
        manifest = await asyncio.to_thread(
            parse_processing,
            "ParseManifest",
            await self._read(
                snapshot.manifest.key, snapshot.manifest.sha256, snapshot.manifest.size_bytes
            ),
            limit_bytes=33554432,
        )
        identity = {
            "tenant_id": str(snapshot.actor.tenant_id),
            "workspace_id": str(snapshot.actor.workspace_id),
            "base_id": str(snapshot.base_id),
            "document_id": str(snapshot.document_id),
            "document_version_id": str(snapshot.version_id),
        }
        try:
            validate_parse_manifest(manifest, identity)
        except ValueError:
            raise KnowledgeError("index_integrity", 409) from None
        if (
            snapshot.plan.manifest_sha256 != snapshot.manifest.sha256
            or manifest["original"] != snapshot.original.payload()
            or manifest["normalized"] != snapshot.normalized.payload()
        ):
            raise KnowledgeError("index_integrity", 409)
        document = await asyncio.to_thread(
            parse_processing,
            "NormalizedArtifact",
            await self._read(
                snapshot.normalized.key, snapshot.normalized.sha256, snapshot.normalized.size_bytes
            ),
            limit_bytes=33554432,
        )
        try:
            validate_normalized_source(manifest, document)
            for row in snapshot.chunks:
                locators = cast(list[Payload], cast(Payload, row["metadata"])["locators"])
                if not locators or locators[0]["artifact_sha256"] != document["text_sha256"]:
                    raise ValueError("normalized_locator_digest_mismatch")
            await asyncio.to_thread(validate_source_chunks, manifest, document, snapshot.chunks)
        except ValueError:
            raise KnowledgeError("index_integrity", 409) from None
        # A complete derived index cannot replace a missing source file/native artifact.
        await self._read(
            snapshot.original.key, snapshot.original.sha256, snapshot.original.size_bytes
        )
        if manifest["native"] is not None:
            native = cast(dict[str, JsonValue], manifest["native"])
            pointer = SourcePointer(
                str(native["key"]), str(native["sha256"]), int(str(native["size_bytes"]))
            )
            await self._read(pointer.key, pointer.sha256, pointer.size_bytes)

    async def _artifact(self, snapshot: PublicationSnapshot) -> IndexArtifact:
        if not 1 <= snapshot.artifact_size_bytes <= 33554432:
            raise KnowledgeError("index_integrity", 409)
        raw = await self._read(
            snapshot.artifact_ref, snapshot.artifact_sha256, snapshot.artifact_size_bytes
        )
        try:
            artifact = await asyncio.to_thread(IndexArtifact.model_validate_json, raw)
            proof = await asyncio.to_thread(artifact.proof)
        except ValueError:
            raise KnowledgeError("index_integrity", 409) from None
        if (
            artifact.plan != snapshot.plan
            or proof != snapshot.proof
            or (
                artifact.tenant_id,
                artifact.workspace_id,
                artifact.base_id,
                artifact.document_id,
                artifact.document_version_id,
            )
            != (
                snapshot.actor.tenant_id,
                snapshot.actor.workspace_id,
                snapshot.base_id,
                snapshot.document_id,
                snapshot.version_id,
            )
        ):
            raise KnowledgeError("index_integrity", 409)
        if len(artifact.vectors) != len(snapshot.chunks):
            raise KnowledgeError("index_integrity", 409)
        for chunk, member in zip(snapshot.chunks, artifact.vectors, strict=True):
            if (
                str(member.point.chunk_id) != chunk["id"]
                or hashlib.sha256(str(chunk["content"]).encode()).hexdigest()
                != member.point.content_sha256
            ):
                raise KnowledgeError("index_integrity", 409)
        await self._sources(snapshot)
        return artifact


class PublicationService(SourceReader):
    def __init__(
        self,
        repository: PublicationPort,
        objects: IndexObjectsPort,
        verifier: IndexVerifierPort,
        sessions: SessionAuthorityPort,
    ) -> None:
        self.repository, self.objects, self.verifier, self.sessions = (
            repository,
            objects,
            verifier,
            sessions,
        )

    async def review(
        self, actor: Actor, version: UUID, *, offset: int = 0, limit: int = 20
    ) -> Payload:
        if actor.session is None:
            raise KnowledgeError("unauthenticated", 401)
        await self.sessions.verify(actor.session)
        snapshot = await self.repository.inspect(actor, version)
        await self._artifact(snapshot)
        if not 0 <= offset < 10000 or not 1 <= limit <= 20:
            raise KnowledgeError("invalid_request", 422)
        page = snapshot.chunks[offset : offset + limit]
        # Recheck after object I/O before releasing any draft text.
        await self.sessions.verify(actor.session)
        if await self.repository.inspect(actor, version) != snapshot:
            raise KnowledgeError("stale_version", 409)
        return {
            "schema_version": "1.0",
            "document_id": str(snapshot.document_id),
            "document_version_id": str(version),
            "revision": snapshot.revision,
            "chunks": [
                {
                    "chunk_id": row["id"],
                    "ordinal": row["ordinal"],
                    "text": row["content"],
                    "locators": cast(dict[str, JsonValue], row["metadata"])["locators"],
                }
                for row in page
            ],
            "next_offset": offset + len(page)
            if offset + len(page) < len(snapshot.chunks)
            else None,
        }

    async def publish(
        self,
        actor: Actor,
        version: UUID,
        expected: int,
        annotations: KnowledgeCompactionAnnotations | None = None,
    ) -> Publication:
        if actor.session is None:
            raise KnowledgeError("unauthenticated", 401)
        await self.sessions.verify(actor.session)
        snapshot = await self.repository.inspect(actor, version)
        if snapshot.revision != expected:
            raise KnowledgeError("revision_stale", 412)
        artifact = await self._artifact(snapshot)
        await self.verifier.verify(artifact, snapshot.chunks)
        evidence = await self.sessions.verify(actor.session)
        if annotations is not None:
            return await self.repository.publish(snapshot, expected, evidence, annotations)
        return await self.repository.publish(snapshot, expected, evidence)

    async def restore(self, actor: Actor, document: UUID, expected: int) -> Payload:
        if actor.session is None:
            raise KnowledgeError("unauthenticated", 401)
        await self.sessions.verify(actor.session)
        try:
            snapshot = await self.repository.inspect_restore(actor, document, expected)
            for source in snapshot.pending_sources:
                await self._read(source.key, source.sha256, source.size_bytes)
            for version in snapshot.indexed:
                artifact = await self._artifact(version)
                await self.verifier.verify(artifact, version.chunks)
        except KnowledgeError as error:
            if error.code in {"publication_incomplete", "index_integrity", "version_not_ready"}:
                raise KnowledgeError("restore_not_ready", 409) from error
            raise
        except RunDataIntegrityError as error:
            raise KnowledgeError("restore_not_ready", 409) from error
        except RetrievalUnavailable as error:
            if str(error) in {
                "qdrant_index_missing_or_stale",
                "qdrant_index_document_membership_mismatch",
            }:
                raise KnowledgeError("restore_not_ready", 409) from error
            raise
        verified_at = time.monotonic()
        evidence = await self.sessions.verify(actor.session)
        return await self.repository.restore(actor, snapshot, evidence, verified_at)
