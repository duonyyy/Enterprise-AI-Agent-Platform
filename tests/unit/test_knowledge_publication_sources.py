"""Source-loss and cancellation regressions; ports below are explicit unit fixtures."""

import asyncio
from dataclasses import replace
from threading import Event
from time import monotonic
from types import SimpleNamespace
from uuid import UUID

import pytest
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
from jobs_worker.knowledge.index_consumer import _index_io
from jobs_worker.knowledge.processing_artifacts import build_artifacts, digest
from jobs_worker.knowledge.text_core import Span, decode_text
from platform_common.execution import LeaseIdentity
from platform_common.ingest_authority import SessionBinding, SessionEvidence
from platform_common.knowledge_types import KnowledgeChunk, RetrievalScope, RetrievalUnavailable
from platform_common.object_contracts import RunDataStorageUnavailableError

from tests.unit.test_step08c_refactor import CASES, fixture

TENANT, WORKSPACE, BASE, DOCUMENT, VERSION, USER, JOB = (UUID(int=n) for n in range(1, 8))
VECTOR = (1.0,) + (0.0,) * 383


def make_fixture():
    _, profile, _, _ = fixture(CASES[0])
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


def test_publish_checks_original_manifest_and_normalized_before_index_and_transaction():
    service, snapshot, _content, repo, verifier = make_fixture()
    result = asyncio.run(service.publish(snapshot.actor, VERSION, 1))
    assert result.status == "published" and repo.published == verifier.called == 1


@pytest.mark.parametrize("pointer", ["artifact_ref", "manifest", "original", "normalized"])
@pytest.mark.parametrize("fault", ["missing", "corrupt"])
def test_missing_or_corrupt_source_prevents_publish_and_preview(pointer, fault):
    service, snapshot, content, repo, verifier = make_fixture()
    reference = getattr(snapshot, pointer)
    key = reference if isinstance(reference, str) else reference.key
    if fault == "missing":
        del content[key]
    else:
        content[key] = b"corrupt fixture object"
    for operation in (service.publish, service.review):
        args = (
            (snapshot.actor, VERSION, 1)
            if operation == service.publish
            else (snapshot.actor, VERSION)
        )
        with pytest.raises(RunDataStorageUnavailableError):
            asyncio.run(operation(*args))
    assert repo.published == verifier.called == 0


def test_scope_changed_artifact_is_rejected_before_source_reads():
    service, snapshot, content, repo, verifier = make_fixture()
    from control_api.modules.knowledge.models.contracts import KnowledgeError

    changed = replace(snapshot, base_id=UUID(int=99))
    with pytest.raises(KnowledgeError, match="index_integrity"):
        asyncio.run(service._artifact(changed))
    assert repo.published == verifier.called == 0 and content


@pytest.mark.parametrize("failure", [False, True])
def test_cancelled_index_io_drains_thread_and_preserves_cancellation(failure):
    async def scenario():
        started, release, finished = Event(), Event(), Event()

        def request():
            started.set()
            try:
                assert release.wait(3), "Unit fixture release did not arrive"
                if failure:
                    raise RetrievalUnavailable("synthetic network failure")
                return 1
            finally:
                finished.set()

        task = asyncio.create_task(_index_io(request))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done() and not finished.is_set()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert finished.is_set()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["scope", "coverage", "profile", "text", "ordinal", "span"])
def test_shared_source_validation_rejects_corruption(fault):
    import copy
    import json

    from platform_common.knowledge_sources import (
        validate_normalized_source,
        validate_parse_manifest,
        validate_source_chunks,
    )

    _service, snapshot, content, _repo, _verifier = make_fixture()
    manifest = json.loads(content[snapshot.manifest.key])
    normalized = json.loads(content[snapshot.normalized.key])
    chunks = copy.deepcopy(list(snapshot.chunks))
    identity = {
        "tenant_id": str(TENANT),
        "workspace_id": str(WORKSPACE),
        "base_id": str(BASE),
        "document_id": str(DOCUMENT),
        "document_version_id": str(VERSION),
    }
    if fault == "scope":
        manifest["workspace_id"] = str(UUID(int=999))
    elif fault == "coverage":
        manifest["coverage"]["complete"] = False
    elif fault == "profile":
        normalized["processing_profile_sha256"] = "f" * 64
    elif fault == "text":
        normalized["text"] += "Invented content"
    elif fault == "ordinal":
        chunks[0]["ordinal"] = 1
    elif fault == "span":
        locator = manifest["chunks"][0]["locators"][0]
        locator["end"] = len(normalized["text"]) + 1
        chunks[0]["metadata"]["locators"] = copy.deepcopy(manifest["chunks"][0]["locators"])
        manifest["chunk_membership_sha256"] = digest(canonical_intake(manifest["chunks"]))
    with pytest.raises(ValueError):
        validate_parse_manifest(manifest, identity)
        validate_normalized_source(manifest, normalized)
        validate_source_chunks(manifest, normalized, chunks)


@pytest.mark.parametrize("failure", [False, True])
def test_repeated_publish_cancellation_drains_verifier_before_client_close(failure):
    from control_api.modules.knowledge.repositories.index_verifier import PublicationIndexVerifier

    async def scenario():
        service, snapshot, _content, _repo, _verifier = make_fixture()
        artifact = await service._artifact(snapshot)
        started, release, finished, closed = Event(), Event(), Event(), Event()

        class Index:
            def verify_points(self, chunks, vectors):
                started.set()
                try:
                    assert release.wait(3), "Unit fixture release did not arrive"
                    assert not closed.is_set(), "Client closed before its request drained"
                    if failure:
                        raise RetrievalUnavailable("synthetic network failure")
                finally:
                    finished.set()

            def verify_document_membership(self, chunks):
                raise AssertionError("Cancelled verification must stop before the next request")

        async def operation():
            try:
                await PublicationIndexVerifier(Index()).verify(artifact, snapshot.chunks)
            finally:
                closed.set()

        task = asyncio.create_task(operation())
        try:
            assert await asyncio.to_thread(started.wait, 3)
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)
            assert not task.done() and not closed.is_set() and not finished.is_set()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert finished.is_set() and closed.is_set()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
