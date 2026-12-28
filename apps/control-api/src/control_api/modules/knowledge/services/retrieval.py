"""Verified, version-pinned reads. No generated answer or document execution."""

import asyncio
import json
from typing import TYPE_CHECKING, cast
from uuid import UUID

from agent_contracts.knowledge_retrieval import SearchRequest
from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError, Payload
from control_api.modules.knowledge.models.publication import IndexObjectsPort, PublicationSnapshot
from control_api.modules.knowledge.repositories.index_verifier import (
    PublicationIndexVerifier,
    verified_chunks,
)
from control_api.modules.knowledge.repositories.retrieval import (
    AgentBinding,
    Pin,
    RetrievalRepository,
)
from platform_common.ingest_authority import SessionAuthorityPort
from platform_common.knowledge_index import QdrantVectorIndex
from platform_common.knowledge_types import KnowledgeChunk, RetrievalUnavailable
from pydantic import JsonValue

from .publication import SourceReader

if TYPE_CHECKING:
    from agent_runtime.knowledge_api import ModelGateway, SnapshotRanking


def descriptor(snapshot: PublicationSnapshot, row: Payload) -> Payload:
    meta = cast(Payload, row["metadata"])
    spans = cast(list[Payload], meta["locators"])
    primary = spans[0]
    for span in spans:
        if span["artifact_sha256"] != primary["artifact_sha256"] or not cast(
            int, primary["start"]
        ) <= cast(int, span["start"]) < cast(int, span["end"]) <= cast(int, primary["end"]):
            raise KnowledgeError("index_integrity", 409)
    return {
        "base_id": str(snapshot.base_id),
        "document_id": str(snapshot.document_id),
        "document_version_id": str(snapshot.version_id),
        "chunk_id": row["id"],
        "content_sha256": meta["content_hash"],
        "normalized_sha256": snapshot.normalized.sha256,
        "normalized_text_sha256": primary["artifact_sha256"],
        "locators": meta["locators"],
        "source_trust": "untrusted",
    }


def bounded(result: Payload) -> Payload:
    if len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()) > 1048576:
        raise KnowledgeError("retrieval_capacity_exceeded", 503)
    return result


class RetrievalService(SourceReader):
    def __init__(
        self,
        repo: RetrievalRepository,
        objects: IndexObjectsPort,
        sessions: SessionAuthorityPort,
        gateway: "ModelGateway|None",
        url: str,
        key: str | None,
        binding: AgentBinding | None = None,
    ) -> None:
        super().__init__(objects)
        self.repo, self.sessions, self.gateway = repo, sessions, gateway
        self.url, self.key, self.binding = url, key, binding

    async def _session(self, actor: Actor) -> None:
        if actor.session is None or actor.session.user_id != actor.user_id:
            raise KnowledgeError("unauthenticated", 401)
        await self.sessions.verify(actor.session)

    async def source(self, actor: Actor, version: UUID, chunk: UUID) -> Payload:
        result, _ = await self.source_snapshot(actor, version, chunk)
        return result

    async def source_snapshot(
        self, actor: Actor, version: UUID, chunk: UUID
    ) -> tuple[Payload, PublicationSnapshot]:
        await self._session(actor)
        snapshot = await self.repo.read(actor, version, self.binding)
        row = next((r for r in snapshot.chunks if r["id"] == str(chunk)), None)
        if row is None:
            raise KnowledgeError("not_found", 404)
        await self._sources(snapshot)
        result = bounded(
            {"schema_version": "1.0", "source": descriptor(snapshot, row), "text": row["content"]}
        )
        if await self.repo.read(actor, version, self.binding) != snapshot:
            raise KnowledgeError("stale_version", 409)
        await self._session(actor)
        return result, snapshot

    async def _rank_version(
        self, actor: Actor, base: UUID, pin: Pin, vector: list[float], ranking: "SnapshotRanking"
    ) -> dict[str, tuple[Pin, int]]:
        await self._session(actor)
        snapshot = await self.repo.read(actor, pin.version, self.binding)
        pin.check(snapshot)
        if snapshot.base_id != base:
            raise KnowledgeError("not_found", 404)
        artifact = await self._artifact(snapshot)
        chunks = verified_chunks(artifact, snapshot.chunks)
        with QdrantVectorIndex(
            url=self.url, collection=snapshot.plan.collection, api_key=self.key, timeout_seconds=5
        ) as index:
            await PublicationIndexVerifier(index).verify(artifact, snapshot.chunks)
        for offset in range(0, len(chunks), 256):
            batch = chunks[offset : offset + 256]

            # Each thread owns its HTTP client through close, even on cancellation.
            def score(batch: tuple[KnowledgeChunk, ...]) -> None:
                with QdrantVectorIndex(
                    url=self.url,
                    collection=snapshot.plan.collection,
                    api_key=self.key,
                    timeout_seconds=5,
                ) as selected:
                    hits = selected.search(batch[0].scope, batch, vector, limit=min(len(batch), 20))
                    ranking.add(batch, hits)

            await asyncio.to_thread(score, batch)
        return {ch.point_id: (pin, j) for j, ch in enumerate(chunks)}

    async def search(
        self,
        actor: Actor,
        base: UUID,
        request: SearchRequest,
        *,
        query_id: UUID | None = None,
        run_identity: tuple[UUID, UUID] | None = None,
    ) -> Payload:
        from agent_runtime.knowledge_api import (
            ModelBudgetExceededError,
            ModelContextTooLargeError,
            ModelGatewayError,
            QueryModelScope,
            SnapshotRanking,
        )

        await self._session(actor)
        pins = await self.repo.pins(actor, base, self.binding)

        async def check() -> None:
            await self.repo.pins(actor, base, self.binding, pins)
            await self._session(actor)

        if not pins:
            await check()
            return {"schema_version": "1.0", "hits": []}
        if self.gateway is None or not self.url:
            raise KnowledgeError("backend_unavailable", 503)
        scope = QueryModelScope(
            actor.tenant_id,
            actor.workspace_id,
            actor.user_id,
            base,
            pins[0].model,
            check,
            query_id,
            run_identity[0] if run_identity else None,
            run_identity[1] if run_identity else None,
        )
        try:
            async with self.repo.repository.factory() as session:
                vector = await self.gateway.embed_query(session, request.query, scope)
        except ModelContextTooLargeError:
            raise KnowledgeError("invalid_request", 422) from None
        except ModelBudgetExceededError:
            raise KnowledgeError("quota_exceeded", 429) from None
        except ModelGatewayError:
            raise KnowledgeError("backend_unavailable", 503) from None
        ranking = SnapshotRanking(request.query)
        locations: dict[str, tuple[Pin, int]] = {}
        for pin in pins:
            locations.update(await self._rank_version(actor, base, pin, vector, ranking))
        ranked = await asyncio.to_thread(ranking.finish, request.top_k)
        if not ranked:
            raise RetrievalUnavailable("retrieval_empty_index")
        # Read and validate each winning source once, even for several hits.
        by_version: dict[Pin, list[tuple[str, int, float]]] = {}
        for point, score in ranked:
            pin, ordinal = locations[point]
            by_version.setdefault(pin, []).append((point, ordinal, score))
        selected: dict[str, JsonValue] = {}
        for pin, matches in by_version.items():
            await self._session(actor)
            snapshot = await self.repo.read(actor, pin.version, self.binding)
            pin.check(snapshot)
            await self._sources(snapshot)
            for point, ordinal, score in matches:
                row = snapshot.chunks[ordinal]
                if str(snapshot.proof.points[ordinal].point_id) != point:
                    raise KnowledgeError("index_integrity", 409)
                selected[point] = {
                    "source": descriptor(snapshot, row),
                    "snippet": str(row["content"])[:512],
                    "rrf_score": score,
                }
                bounded({"hits": list(selected.values())})
        hits = [selected[point] for point, _ in ranked]
        result = bounded({"schema_version": "1.0", "hits": hits})
        await check()
        return result
