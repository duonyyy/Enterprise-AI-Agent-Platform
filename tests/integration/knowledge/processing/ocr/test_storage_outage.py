"""Owned storage outage and durable retry exhaustion; no mock success."""

import asyncio
from uuid import UUID

import psycopg
import pytest
from agent_contracts.knowledge_processing import parse_processing
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.object_contracts import RunDataStorageUnavailableError
from test_postgres_fixture import docker, verify_owned

from tests.fixtures.step08c5.pdf_gold import scanned_pdf
from tests.integration.knowledge.intake.test_uploads import connections
from tests.integration.knowledge.processing.ocr import test_worker as support
from tests.integration.knowledge.processing.ocr.test_pdf_renderer import gold
from tests.integration.knowledge.processing.test_authority_and_persistence import rows

environment = support.environment
minio = support.minio
processing_env = support.processing_env
real_counter = support.real_counter
redis_resource = support.redis_resource
ocr_env = support.ocr_env
pytestmark = pytest.mark.integration


@pytest.mark.parametrize("fault", ["actual_minio_outage", "retry_exhaustion"])
def test_no_content_success_during_storage_outage_or_exhausted_retry(
    ocr_env, real_counter, tmp_path, monkeypatch, fault
):
    env = ocr_env
    _, png = gold("en", "clean")
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = None
            resource = env["minio"][0]
            stopped = False
            try:
                version, job, _ = await support.admit(env, repo, sessions, scanned_pdf(png))
                initial = rows(env, version)
                repository, storage, consumer = support.composed(
                    env, repo, store, sessions, real_counter, (tmp_path / "outage.json").resolve()
                )
                if fault == "actual_minio_outage":
                    verify_owned(resource)
                    await asyncio.to_thread(docker, "stop", resource["container_id"])
                    stopped = True
                else:

                    async def unavailable(*args):
                        # Explicit read-port fault injection; writes/readback of
                        # terminal diagnostics still hit the actual MinIO.
                        raise RunDataStorageUnavailableError("synthetic_read_outage")

                    getter = storage.objects.get

                    async def unavailable_original(key, checksum, size):
                        if "/original/" in key:
                            return await unavailable()
                        return await getter(key, checksum, size)

                    monkeypatch.setattr(storage.objects, "get", unavailable_original)
                for expected in range(1, 2 if fault == "actual_minio_outage" else 4):
                    assert await consumer.run_once("retry-worker")
                    state = rows(env, version)
                    assert state[7] == expected and state[2:4] == (None, None) and state[11] == 0
                    assert state[9:11] == initial[9:11]
                    if expected < 3:
                        assert state[6] == "queued" and state[0] == "ingesting"
                        if fault == "retry_exhaustion":
                            async with asyncio.timeout(15):
                                while True:
                                    snapshot = await repository.inspect(UUID(str(job)))
                                    if snapshot.row["db_now"] >= snapshot.row["available_at"]:
                                        break
                                    await asyncio.sleep(0.1)
                    else:
                        assert state[0] == "failed" and state[6] == "dead"
                        with psycopg.connect(env["db"]["owner_url"]) as c:
                            pointer = c.execute(
                                "SELECT processing_error_ref,processing_error_sha256,processing_error_size_bytes FROM knowledge.ingestion_jobs WHERE runtime_job_id=%s",
                                (job,),
                            ).fetchone()
                        error = parse_processing(
                            "ProcessingError",
                            await storage.objects.get(*pointer),
                            limit_bytes=33554432,
                        )
                        assert error["error_code"] == "attempts_exhausted" and error["attempt"] == 3
                        assert not await consumer.run_once("retry-worker")
            finally:
                if stopped:
                    verify_owned(resource)
                    await asyncio.to_thread(docker, "start", resource["container_id"])
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())
