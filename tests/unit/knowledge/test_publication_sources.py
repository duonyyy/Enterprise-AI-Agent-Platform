"""Verify source artifacts before publishing and drain cancelled verification."""

import asyncio
from dataclasses import replace
from threading import Event
from uuid import UUID

import pytest
from agent_contracts.knowledge_intake import canonical_intake
from jobs_worker.knowledge.index_consumer import _index_io
from jobs_worker.knowledge.processing_artifacts import digest
from platform_common.knowledge_types import RetrievalUnavailable
from platform_common.object_contracts import RunDataStorageUnavailableError

from tests.fixtures.knowledge_publication import (
    BASE,
    DOCUMENT,
    TENANT,
    VERSION,
    WORKSPACE,
    make_publication_fixture,
)


def test_publish_checks_original_manifest_and_normalized_before_index_and_transaction():
    service, snapshot, _content, repo, verifier = make_publication_fixture()
    result = asyncio.run(service.publish(snapshot.actor, VERSION, 1))
    assert result.status == "published" and repo.published == verifier.called == 1


@pytest.mark.parametrize("pointer", ["artifact_ref", "manifest", "original", "normalized"])
@pytest.mark.parametrize("fault", ["missing", "corrupt"])
def test_missing_or_corrupt_source_prevents_publish_and_preview(pointer, fault):
    service, snapshot, content, repo, verifier = make_publication_fixture()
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
    service, snapshot, content, repo, verifier = make_publication_fixture()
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

    _service, snapshot, content, _repo, _verifier = make_publication_fixture()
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
        service, snapshot, _content, _repo, _verifier = make_publication_fixture()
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
