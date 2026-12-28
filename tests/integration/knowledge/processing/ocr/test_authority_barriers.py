"""Deterministic current-authority barriers around actual reads and object puts."""

import asyncio
import time
from uuid import UUID

import pytest
from jobs_worker.knowledge.chunking import ChunkOptions, plan_chunks
from jobs_worker.knowledge.processing_artifacts import build_artifacts
from jobs_worker.knowledge.text_adapters import UnicodeGraphemes
from platform_common.ingest_authority import IngestAuthorityDenied
from platform_common.ingest_sessions import RedisIngestSessionAuthority

from tests.fixtures.step08c5.pdf_gold import scanned_pdf
from tests.integration.knowledge.intake.test_uploads import connections
from tests.integration.knowledge.processing.ocr import test_worker as support
from tests.integration.knowledge.processing.ocr.test_pdf_renderer import gold
from tests.integration.knowledge.processing.test_authority_and_persistence import bind, rows

environment = support.environment
minio = support.minio
processing_env = support.processing_env
real_counter = support.real_counter
redis_resource = support.redis_resource
ocr_env = support.ocr_env
pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "boundary",
    ["before_original", "after_original", "native_put", "normalized_put", "manifest_put"],
)
def test_actual_read_and_staged_object_barriers_deny_revoked_authority(
    ocr_env, real_counter, tmp_path, monkeypatch, boundary
):
    env = ocr_env
    _, png = gold("en", "clean")
    original = scanned_pdf(png, mixed=True)
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = beat = None
            try:
                version, job, _ = await support.admit(env, repo, sessions, original)
                before = rows(env, version)
                repository, storage, consumer = support.composed(
                    env, repo, store, sessions, real_counter, (tmp_path / "barrier.json").resolve()
                )
                lease = await repository.claim(job, "barrier-worker")
                assert lease
                snapshot = await repository.barrier(lease)
                calls = {"original": 0, "puts": 0}

                def revoke():
                    env["redis_client"].set(
                        "revocation:session:" + bind(env).session_id, int(time.time()) + 900
                    )

                if boundary.endswith("original"):
                    getter = storage.objects.get

                    async def observed_get(key, checksum, size):
                        value = await getter(key, checksum, size)
                        if key == snapshot.row["payload_ref"] and boundary == "before_original":
                            revoke()
                        if key == snapshot.row["object_key"]:
                            calls["original"] += 1
                            if boundary == "after_original":
                                revoke()
                        return value

                    monkeypatch.setattr(storage.objects, "get", observed_get)
                    with pytest.raises(IngestAuthorityDenied):
                        await storage.read_original(lease)
                    assert calls["original"] == (1 if boundary == "after_original" else 0)
                else:

                    async def heartbeat():
                        while True:
                            await repository.heartbeat(lease)
                            await asyncio.sleep(0.5)

                    beat = asyncio.create_task(heartbeat())
                    observed = await consumer.sandbox.prepare(original)
                    assert observed.document
                    artifact = build_artifacts(
                        snapshot,
                        lease,
                        observed.document,
                        plan_chunks(
                            observed.document,
                            real_counter,
                            UnicodeGraphemes(),
                            ChunkOptions(384, 48),
                        ),
                        pdf_ocr=observed,
                    )
                    wanted = {
                        "native_put": artifact.native,
                        "normalized_put": artifact.normalized,
                        "manifest_put": artifact.manifest,
                    }[boundary]
                    put = storage.objects.put

                    async def staged_put(key, value):
                        await put(key, value)
                        calls["puts"] += 1
                        if value == wanted:
                            revoke()

                    monkeypatch.setattr(storage.objects, "put", staged_put)
                    with pytest.raises(IngestAuthorityDenied):
                        await storage.activate(
                            lease, artifact.normalized, artifact.manifest, artifact.native
                        )
                    assert (
                        calls["puts"]
                        == {"native_put": 1, "normalized_put": 2, "manifest_put": 3}[boundary]
                    )
                after = rows(env, version)
                assert after[2:4] == (None, None) and after[11] == 0
                assert after[9:11] == before[9:11] and after[1] == "accepted"
                assert (await repository.inspect(UUID(str(job)))).row["parse_manifest_ref"] is None
            finally:
                if beat:
                    beat.cancel()
                    await asyncio.gather(beat, return_exceptions=True)
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())
