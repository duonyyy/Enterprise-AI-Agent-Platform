"""Publication ports and a verified in-memory source artifact set."""

from time import monotonic
from types import SimpleNamespace
from uuid import UUID

from agent_contracts.knowledge_indexing import (
    IndexArtifact,
    IndexedPoint,
    IndexedVector,
    IndexPlan,
    Publication,
    vector_digest,
)
from agent_contracts.knowledge_intake import canonical_intake
from control_api.modules.knowledge.models.contracts import Actor
from control_api.modules.knowledge.models.publication import PublicationSnapshot, SourcePointer
from control_api.modules.knowledge.services.publication import PublicationService
from jobs_worker.knowledge.chunking import TextChunk
from jobs_worker.knowledge.processing_artifacts import build_artifacts, digest
from jobs_worker.knowledge.text_core import Span, decode_text
from platform_common.execution import LeaseIdentity
from platform_common.ingest_authority import SessionBinding, SessionEvidence
from platform_common.knowledge_types import KnowledgeChunk, RetrievalScope
from platform_common.object_contracts import RunDataStorageUnavailableError

from tests.fixtures.knowledge_processing_profile import (
    PROCESSING_CASES,
    make_processing_profile,
)

TENANT, WORKSPACE, BASE, DOCUMENT, VERSION, USER, JOB = (UUID(int=n) for n in range(1, 8))
VECTOR = (1.0,) + (0.0,) * 383


def make_publication_fixture():
    _, profile, _, _ = make_processing_profile(PROCESSING_CASES[0])
    original = "Quy định nghỉ phép.\n".encode()
    source = SimpleNamespace(
        artifact_values={
            "tenant_id": TENANT,
            "workspace_id": WORKSPACE,
            "base_id": BASE,
            "document_id": DOCUMENT,
            "document_version_id": VERSION,
            "runtime_job_id": JOB,
            "processing_profile_sha256": digest(canonical_intake(profile)),
            "processing_profile": profile,
            "admission_plan": {"extension": ".txt"},
            "checksum_sha256": digest(original),
            "file_size_bytes": len(original),
            "object_key": "fixture/original.txt",
        },
        prefix="fixture",
    )
    lease = LeaseIdentity(
        str(TENANT), str(WORKSPACE), str(JOB), None, "worker", 1, str(UUID(int=8))
    )
    document = decode_text(original)
    parsed = build_artifacts(
        source, lease, document, (TextChunk(Span(0, len(document.text)), "", 10),)
    )
    member = parsed.chunks[0]
    chunk = KnowledgeChunk(
        RetrievalScope(TENANT, WORKSPACE), BASE, DOCUMENT, VERSION, member.id, member.content
    )
    plan = IndexPlan(
        model_config_id=UUID(int=9), collection="fixture", manifest_sha256=digest(parsed.manifest)
    )
    artifact = IndexArtifact(
        tenant_id=TENANT,
        workspace_id=WORKSPACE,
        base_id=BASE,
        document_id=DOCUMENT,
        document_version_id=VERSION,
        plan=plan,
        vectors=(
            IndexedVector(
                point=IndexedPoint(
                    chunk_id=chunk.chunk_id,
                    point_id=UUID(chunk.point_id),
                    content_sha256=chunk.content_hash,
                    vector_sha256=vector_digest(VECTOR),
                ),
                vector=VECTOR,
            ),
        ),
    )
    raw = canonical_intake(artifact.model_dump(mode="json"))
    binding = SessionBinding("fixture-session", USER, "fixture-issuer", "fixture-subject", 1)
    actor = Actor(TENANT, WORKSPACE, USER, binding)
    from agent_contracts.knowledge_processing import parse_processing

    manifest = parse_processing("ParseManifest", parsed.manifest, limit_bytes=33554432)
    normalized_pointer = manifest["normalized"]
    snapshot = PublicationSnapshot(
        actor,
        BASE,
        DOCUMENT,
        VERSION,
        1,
        plan,
        artifact.proof(),
        "fixture/index.json",
        digest(raw),
        len(raw),
        (
            {
                "id": str(member.id),
                "ordinal": member.ordinal,
                "content": member.content,
                "metadata": member.metadata,
            },
        ),
        SourcePointer("fixture/manifest.json", digest(parsed.manifest), len(parsed.manifest)),
        SourcePointer("fixture/original.txt", digest(original), len(original)),
        SourcePointer(
            normalized_pointer["key"],
            normalized_pointer["sha256"],
            normalized_pointer["size_bytes"],
        ),
    )
    content = {
        snapshot.artifact_ref: raw,
        snapshot.manifest.key: parsed.manifest,
        snapshot.original.key: original,
        snapshot.normalized.key: parsed.normalized,
    }

    class Objects:
        async def get(self, key, sha256, size):
            data = content.get(key)
            if data is None or digest(data) != sha256 or len(data) != size:
                raise RunDataStorageUnavailableError()
            return data

    class Repository:
        published = 0

        async def inspect(self, actor, version):
            return snapshot

        async def publish(self, observed, expected, evidence):
            self.published += 1
            return Publication(document_id=DOCUMENT, document_version_id=VERSION, revision=2)

    class Sessions:
        async def verify(self, value):
            from datetime import UTC, datetime, timedelta

            expires = datetime.now(UTC) + timedelta(minutes=1)
            return SessionEvidence(value, expires, expires, monotonic())

    class Verifier:
        called = 0

        async def verify(self, artifact, chunks):
            self.called += 1

    repo, verifier = Repository(), Verifier()
    return (
        PublicationService(repo, Objects(), verifier, Sessions()),
        snapshot,
        content,
        repo,
        verifier,
    )
