"""Read-only Qdrant checks for a private artifact; never creates or mutates an index."""

import asyncio
from threading import Event
from uuid import UUID

from agent_contracts.knowledge_indexing import IndexArtifact
from control_api.modules.knowledge.models.contracts import KnowledgeError, Payload
from platform_common.knowledge_index import QdrantVectorIndex
from platform_common.knowledge_types import KnowledgeChunk, RetrievalScope, RetrievalUnavailable


def verified_chunks(
    artifact: IndexArtifact, chunks: tuple[Payload, ...]
) -> tuple[KnowledgeChunk, ...]:
    sources = tuple(
        KnowledgeChunk(
            RetrievalScope(artifact.tenant_id, artifact.workspace_id),
            artifact.base_id,
            artifact.document_id,
            artifact.document_version_id,
            UUID(str(row["id"])),
            str(row["content"]),
        )
        for row in chunks
    )

    if any(
        source.point_id != str(member.point.point_id)
        or source.content_hash != member.point.content_sha256
        for source, member in zip(sources, artifact.vectors, strict=True)
    ):
        raise KnowledgeError("index_integrity", 409)

    return sources


class PublicationIndexVerifier:
    def __init__(self, index: QdrantVectorIndex) -> None:
        self.index = index

    async def verify(self, artifact: IndexArtifact, chunks: tuple[Payload, ...]) -> None:
        sources = verified_chunks(artifact, chunks)
        cancelled = Event()

        def verify() -> None:
            for offset in range(0, len(sources), 32):
                if cancelled.is_set():
                    raise RetrievalUnavailable("index_verification_cancelled")
                self.index.verify_points(
                    sources[offset : offset + 32],
                    [v.vector for v in artifact.vectors[offset : offset + 32]],
                )
            if cancelled.is_set():
                raise RetrievalUnavailable("index_verification_cancelled")
            self.index.verify_document_membership(sources)

        task = asyncio.create_task(asyncio.to_thread(verify))
        # Repeated request/shutdown cancellation must not cancel the future while
        # its native HTTP thread still uses the caller-owned Qdrant client.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled.set()
            except Exception:
                if not cancelled.is_set():
                    raise
                break
        if cancelled.is_set():
            # Retrieve any error only after the thread finished; cancellation
            # remains the result even if the in-flight request also failed.
            await asyncio.gather(task, return_exceptions=True)
            raise asyncio.CancelledError
        task.result()
