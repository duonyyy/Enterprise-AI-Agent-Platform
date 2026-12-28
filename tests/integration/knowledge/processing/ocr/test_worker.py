"""Real OCR admission/child worker/PG/MinIO; only isolated synthetic resources."""

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import parse_processing
from control_api.modules.knowledge.models.processing import ProcessingAdmission
from jobs_worker.knowledge.chunking import ChunkOptions, plan_chunks
from jobs_worker.knowledge.ocr_best_assets import TESSDATA_BEST_PINS
from jobs_worker.knowledge.pdf_ocr_consumer import PdfOcrProcessingConsumer
from jobs_worker.knowledge.pdf_ocr_sandbox import OCR_CONFIG_SHA256
from jobs_worker.knowledge.processing_artifacts import (
    ProcessingIntegrityError,
    build_artifacts,
    digest,
)
from jobs_worker.knowledge.processing_storage import (
    ProcessingCommitUnconfirmed,
    ProcessingObjects,
    ProcessingStorage,
)
from jobs_worker.knowledge.text_adapters import UnicodeGraphemes
from jobs_worker.leases import LostJobLeaseError
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from sqlalchemy.exc import OperationalError

from tests.fixtures.step08c4.pdf_gold import Page, pdf
from tests.fixtures.step08c5.pdf_gold import scanned_pdf
from tests.fixtures.step08c6.evidence import EVIDENCE
from tests.integration.knowledge.intake.test_uploads import app, connections, create, metadata, send
from tests.integration.knowledge.processing.ocr.test_pdf_renderer import gold, sandbox
from tests.integration.knowledge.processing.pdf.test_worker import child_configuration
from tests.integration.knowledge.processing.test_authority_and_persistence import bind, owner, rows
from tests.integration.knowledge.processing.test_authority_and_persistence import (
    environment as c2_environment,
)
from tests.integration.knowledge.processing.test_authority_and_persistence import minio as c2_minio
from tests.integration.knowledge.processing.test_authority_and_persistence import (
    processing_env as c2_processing_env,
)
from tests.integration.knowledge.processing.test_authority_and_persistence import (
    real_counter as c2_real_counter,
)
from tests.integration.knowledge.processing.test_authority_and_persistence import (
    redis_resource as c2_redis_resource,
)

ROOT = Path(__file__).resolve().parents[5]
pytestmark = pytest.mark.integration
environment = c2_environment
minio = c2_minio
processing_env = c2_processing_env
real_counter = c2_real_counter
redis_resource = c2_redis_resource


async def admit(env, repo, sessions, data):
    repo.pdf_processing = ProcessingAdmission(
        canonical_intake(env["profile"]), "fixture-key-ref", env["cipher"], sessions, (".pdf",)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        base = await create(client, env, slug="ocr-" + uuid4().hex[:12])
        path = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents"
        meta = metadata(data, "fixture.pdf", "application/pdf")
        response = await send(client, env, path, data, meta=meta)
        assert response.status_code == 202, response.text
        receipt = response.json()
        assert (await send(client, env, path, data, meta=meta)).json() == receipt
    version = UUID(receipt["document_version_id"])
    with psycopg.connect(env["db"]["owner_url"]) as connection:
        job = connection.execute(
            "SELECT runtime_job_id FROM knowledge.ingestion_jobs WHERE document_version_id=%s",
            (version,),
        ).fetchone()[0]
    return version, job, receipt


@pytest.fixture
def ocr_env(processing_env):
    config = json.loads((ROOT / "infra/knowledge-ocr/qualified-resources.json").read_bytes())
    env = processing_env
    env["profile"].update(
        parser_id="docling-pdfium-ocr",
        parser_version="2.155.0",
        parser_config_sha256=OCR_CONFIG_SHA256,
        image_sha256=config["pdf_image"].removeprefix("sha256:"),
        ocr={
            "engine": "tesseract",
            "version": "5.5.5",
            "languages": ["eng", "vie"],
            "eng_sha256": TESSDATA_BEST_PINS[0].sha256,
            "vie_sha256": TESSDATA_BEST_PINS[1].sha256,
        },
    )
    return env


def composed(env, repo, store, sessions, counter, journal, *, lease_seconds=30):
    repository = owner(env, repo, sessions, lease_seconds=lease_seconds)
    backend = sandbox(journal)
    storage = ProcessingStorage(
        repository,
        ProcessingObjects(store),
        counter,
        UnicodeGraphemes(),
        pdf_ocr_preparation=backend,
    )
    consumer = PdfOcrProcessingConsumer(
        repository,
        storage,
        backend,
        profile_bytes=canonical_intake(env["profile"]),
        heartbeat_seconds=min(1, lease_seconds / 4),
    )
    return repository, storage, consumer


async def launch(env, journal, *, pause_after_object=None):
    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = os.pathsep.join(
        str(ROOT / p)
        for p in (
            ".",
            "apps/jobs-worker/src",
            "libs/python/agent-contracts/src",
            "libs/python/platform-common/src",
            "apps/agent-runtime/src",
        )
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        str(ROOT / "tests/fixtures/step08c6/worker_process.py"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env,
    )
    config = child_configuration(env, journal)
    if pause_after_object:
        config["pause_after_object"] = str(pause_after_object)
    return child, asyncio.create_task(child.communicate(json.dumps(config).encode()))


@pytest.mark.parametrize("language,mixed", [("en", False), ("vi", True)])
def test_real_ocr_child_main_exact_artifacts_sql_and_restart(ocr_env, tmp_path, language, mixed):
    env = ocr_env
    case, png = gold(language, "clean")
    original = scanned_pdf(png, mixed=mixed)
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, receipt = await admit(env, repo, sessions, original)
                initial = rows(env, version)
                journal = (tmp_path / "worker.json").resolve()
                child, finished = await launch(env, journal)
                async with asyncio.timeout(150):
                    stdout, stderr = await finished
                assert child.returncode == 0, (stdout, stderr)
                state = rows(env, version)
                assert state[:2] == ("ingesting", "accepted") and state[4:9] == (
                    "running",
                    None,
                    "queued",
                    1,
                    None,
                )
                assert state[9:11] == initial[9:11] and state[11] > 0
                repository = owner(env, repo, sessions)
                snapshot = await repository.inspect(job)
                objects = ProcessingObjects(store)

                async def read(ref):
                    return await objects.get(ref["key"], ref["sha256"], ref["size_bytes"])

                manifest = parse_processing(
                    "ParseManifest",
                    await objects.get(
                        snapshot.row["parse_manifest_ref"],
                        snapshot.row["parse_manifest_sha256"],
                        snapshot.row["parse_manifest_size_bytes"],
                    ),
                    limit_bytes=33554432,
                )
                normalized = parse_processing(
                    "NormalizedArtifact", await read(manifest["normalized"]), limit_bytes=33554432
                )
                native = parse_processing(
                    "PdfOcrNativeArtifact", await read(manifest["native"]), limit_bytes=33554432
                )
                expected = ("Native heading\n" if mixed else "") + case["text"]
                assert normalized["text"] == expected
                assert native["complete"] and native["original_sha256"] == digest(original)
                assert manifest["profile"] == env["profile"]
                assert manifest["coverage"] == {
                    "expected_units": ["page:1", "page:1:region:0"],
                    "covered_units": ["page:1", "page:1:region:0"],
                    "missing_units": [],
                    "complete": True,
                }
                assert manifest["chunk_membership_sha256"] == digest(
                    canonical_intake(manifest["chunks"])
                )
                with psycopg.connect(env["db"]["owner_url"]) as connection:
                    saved = connection.execute(
                        "SELECT id,ordinal,content,token_count,metadata FROM knowledge.chunks WHERE document_version_id=%s ORDER BY ordinal",
                        (version,),
                    ).fetchall()
                    assert [str(row[0]) for row in saved] == [
                        c["chunk_id"] for c in manifest["chunks"]
                    ]
                    assert len(saved) == state[11]
                    for row, member in zip(saved, manifest["chunks"], strict=True):
                        assert (
                            row[3] == member["token_count"]
                            and row[4]["locators"] == member["locators"]
                        )
                        span = member["locators"][0]
                        assert row[2] == expected[span["start"] : span["end"]]
                        assert member["content_hash"] == digest(row[2].encode())
                        for locator in member["locators"][1:]:
                            assert locator["text_sha256"] == digest(
                                expected[locator["start"] : locator["end"]].encode()
                            )
                    assert (
                        connection.execute(
                            "SELECT count(*) FROM knowledge.vector_refs v JOIN knowledge.chunks c ON (c.tenant_id,c.workspace_id,c.id)=(v.tenant_id,v.workspace_id,v.chunk_id) WHERE c.document_version_id=%s",
                            (version,),
                        ).fetchone()[0]
                        == 0
                    )
                child, finished = await launch(env, journal)
                async with asyncio.timeout(120):
                    stdout, stderr = await finished
                assert child.returncode == 0, (stdout, stderr)
                assert rows(env, version) == state
                (EVIDENCE / f"worker-{language}.json").write_text(
                    json.dumps(
                        {
                            "version": str(version),
                            "job": str(job),
                            "receipt": receipt,
                            "manifest_sha256": snapshot.row["parse_manifest_sha256"],
                            "original_sha256": digest(original),
                            "chunks": [str(r[0]) for r in saved],
                            "state": [str(v) for v in state[:9]],
                        },
                        indent=2,
                    )
                )
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


def test_ocr_empty_region_durable_failure_and_independent_valid_file(
    ocr_env, real_counter, tmp_path
):
    env = ocr_env
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = None
            try:
                bad, bad_job, _ = await admit(env, repo, sessions, pdf((Page(image=True),)))
                _case, png = gold("en", "clean")
                good, _good_job, _ = await admit(env, repo, sessions, scanned_pdf(png))
                _repository, storage, consumer = composed(
                    env,
                    repo,
                    store,
                    sessions,
                    real_counter,
                    (tmp_path / "independent.json").resolve(),
                )
                assert await consumer.run_once("ocr-worker")
                assert await consumer.run_once("ocr-worker")
                assert (
                    rows(env, bad)[0] == "failed"
                    and rows(env, bad)[2:4] == (None, None)
                    and rows(env, bad)[11] == 0
                )
                assert rows(env, good)[2] is not None and rows(env, good)[11] > 0
                with psycopg.connect(env["db"]["owner_url"]) as connection:
                    error = connection.execute(
                        "SELECT processing_error_ref,processing_error_sha256,processing_error_size_bytes FROM knowledge.ingestion_jobs WHERE runtime_job_id=%s",
                        (bad_job,),
                    ).fetchone()
                parsed = parse_processing(
                    "ProcessingError", await storage.objects.get(*error), limit_bytes=33554432
                )
                assert (
                    parsed["unit_ids"] == ["page:1:region:0"] and parsed["missing_unit_count"] == 1
                )
                ref = parsed["pdf_ocr_native"]
                native = parse_processing(
                    "PdfOcrNativeArtifact",
                    await storage.objects.get(ref["key"], ref["sha256"], ref["size_bytes"]),
                    limit_bytes=33554432,
                )
                assert (
                    native["complete"] is False
                    and native["text_sha256"] is None
                    and native["pieces"] == []
                )
                assert native["regions"][0]["words"] == [] and native["pdf"]["required_regions"]
            finally:
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


@pytest.mark.parametrize("fault", ["native_word", "chunk_locator", "sql_rollback", "lost_ack"])
def test_ocr_independent_replay_rollback_and_exact_lost_ack(
    ocr_env, real_counter, tmp_path, monkeypatch, fault
):
    env = ocr_env
    _, png = gold("en", "clean")
    original = scanned_pdf(png, mixed=True)
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = beat = None
            try:
                version, job, _ = await admit(env, repo, sessions, original)
                repository, storage, consumer = composed(
                    env, repo, store, sessions, real_counter, (tmp_path / "replay.json").resolve()
                )
                lease = await repository.claim(job, "same-ocr-worker")
                assert lease

                async def heartbeat():
                    while True:
                        await repository.heartbeat(lease)
                        await asyncio.sleep(0.5)

                beat = asyncio.create_task(heartbeat())
                observed = await consumer.sandbox.prepare(original)
                assert observed.document
                artifacts = build_artifacts(
                    await repository.barrier(lease),
                    lease,
                    observed.document,
                    plan_chunks(
                        observed.document, real_counter, UnicodeGraphemes(), ChunkOptions(384, 48)
                    ),
                    pdf_ocr=observed,
                )
                normalized, manifest, native = (
                    artifacts.normalized,
                    artifacts.manifest,
                    artifacts.native,
                )
                if fault == "native_word":
                    value = json.loads(native)
                    value["regions"][0]["words"][0]["text"] = "forged"
                    native = canonical_intake(value)
                elif fault == "chunk_locator":
                    value = json.loads(manifest)
                    value["chunks"][0]["locators"][-1]["text_sha256"] = "0" * 64
                    value["chunk_membership_sha256"] = digest(canonical_intake(value["chunks"]))
                    manifest = canonical_intake(value)
                elif fault == "sql_rollback":
                    with psycopg.connect(env["db"]["owner_url"]) as connection:
                        connection.execute(
                            "ALTER TABLE knowledge.document_versions ADD CONSTRAINT fixture_ocr_rollback CHECK(parse_manifest_ref IS NULL)"
                        )
                else:
                    activate = storage._activate_sql

                    async def altered(*args):
                        await activate(*args)
                        raise OperationalError(
                            "synthetic-commit-ack", {}, RuntimeError("synthetic")
                        )

                    monkeypatch.setattr(storage, "_activate_sql", altered)
                if fault in ("native_word", "chunk_locator"):
                    with pytest.raises(ProcessingIntegrityError):
                        await storage.activate(lease, normalized, manifest, native)
                elif fault == "sql_rollback":
                    with pytest.raises(ProcessingCommitUnconfirmed):
                        await storage.activate(lease, normalized, manifest, native)
                else:
                    await storage.activate(lease, normalized, manifest, native)
                state = rows(env, version)
                if fault == "lost_ack":
                    assert (
                        state[2]
                        and state[11] == len(artifacts.chunks)
                        and state[6:9] == ("queued", 1, None)
                    )
                else:
                    assert state[2:4] == (None, None) and state[11] == 0
            finally:
                if beat:
                    beat.cancel()
                    await asyncio.gather(beat, return_exceptions=True)
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


def test_two_ocr_claims_single_workspace_and_reused_worker_stale_fence(
    ocr_env, real_counter, tmp_path
):
    env = ocr_env
    _, png = gold("en", "clean")
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = beat = None
            try:
                _version, job, _ = await admit(env, repo, sessions, scanned_pdf(png))
                _, second, _ = await admit(env, repo, sessions, scanned_pdf(png, mixed=True))
                repository, storage, consumer = composed(
                    env,
                    repo,
                    store,
                    sessions,
                    real_counter,
                    (tmp_path / "fence.json").resolve(),
                    lease_seconds=2,
                )
                claims = await asyncio.gather(
                    repository.claim(job, "reused"), repository.claim(second, "reused")
                )
                assert sum(c is not None for c in claims) == 1
                old = next(c for c in claims if c)
                job = UUID(old.job_id)
                async with asyncio.timeout(8):
                    while True:
                        with psycopg.connect(env["db"]["owner_url"]) as c:
                            expired = c.execute(
                                "SELECT leased_until<clock_timestamp() FROM runtime.jobs WHERE id=%s",
                                (job,),
                            ).fetchone()[0]
                        if expired:
                            break
                        await asyncio.sleep(0.05)
                assert await repository.reclaim(job)
                current = await repository.claim(job, "reused")
                assert current and current.attempt == 2 and current.lease_token != old.lease_token

                async def heartbeat():
                    while True:
                        await repository.heartbeat(current)
                        await asyncio.sleep(0.2)

                beat = asyncio.create_task(heartbeat())
                for mutation in (
                    lambda: repository.heartbeat(old),
                    lambda: repository.retry(old),
                    lambda: storage.fail(old, "unsupported_content"),
                    lambda: storage.activate(old, b"{}", b"{}", b"{}"),
                ):
                    with pytest.raises(LostJobLeaseError):
                        await mutation()
                await repository.retry(current)
            finally:
                if beat:
                    beat.cancel()
                    await asyncio.gather(beat, return_exceptions=True)
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


@pytest.mark.parametrize("action", ["cancel", "revoke", "tombstone"])
def test_live_ocr_container_heartbeat_cancel_and_current_authority(
    ocr_env, real_counter, tmp_path, action
):
    env = ocr_env
    _, png = gold("vi", "noise")
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = task = None
            journal = (tmp_path / "live.json").resolve()
            try:
                version, job, _ = await admit(env, repo, sessions, scanned_pdf(png, mixed=True))
                _repository, _storage, consumer = composed(
                    env, repo, store, sessions, real_counter, journal, lease_seconds=6
                )
                consumer.heartbeat_seconds = 0.1
                task = asyncio.create_task(consumer.run_once("live-ocr"))
                first = None
                async with asyncio.timeout(30):
                    while True:
                        for suffix in ("-vi.json", "-en.json"):
                            path = journal.with_name(journal.stem + suffix)
                            if path.exists():
                                record = json.loads(path.read_bytes())
                                if record["created"]:
                                    with psycopg.connect(env["db"]["owner_url"]) as c:
                                        deadline = c.execute(
                                            "SELECT leased_until FROM runtime.jobs WHERE id=%s",
                                            (job,),
                                        ).fetchone()[0]
                                    if first is None:
                                        first = deadline
                                    if deadline > first:
                                        break
                        else:
                            assert not task.done()
                            await asyncio.sleep(0.02)
                            continue
                        break
                if action == "cancel":
                    consumer.stop()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                elif action == "revoke":
                    env["redis_client"].set(
                        "revocation:session:" + bind(env).session_id, int(time.time()) + 900
                    )
                    assert await asyncio.wait_for(task, 30)
                else:
                    with psycopg.connect(env["db"]["owner_url"]) as c:
                        c.execute(
                            "UPDATE knowledge.documents SET deleted_at=clock_timestamp(),deletion_epoch=deletion_epoch+1 WHERE id=(SELECT document_id FROM knowledge.document_versions WHERE id=%s)",
                            (version,),
                        )
                    assert await asyncio.wait_for(task, 30)
                state = rows(env, version)
                assert state[2:4] == (None, None) and state[11] == 0
                assert not any(
                    journal.with_name(journal.stem + s).exists()
                    for s in ("-pdf.json", "-vi.json", "-en.json")
                )
                status, left = await consumer.sandbox.ocr._vietnamese._command(
                    ("ps", "-aq", "--filter", "label=eap.c5.owner=" + record["owner"])
                )
                assert status == 0 and not left.strip()
            finally:
                if task and not task.done():
                    consumer.stop()
                    await asyncio.gather(task, return_exceptions=True)
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


def test_physical_ocr_worker_kill_after_immutable_put_restarts_exact_profile(ocr_env, tmp_path):
    env = ocr_env
    _, png = gold("en", "clean")
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            child = finished = None
            try:
                version, job, receipt = await admit(
                    env, repo, sessions, scanned_pdf(png, mixed=True)
                )
                initial = rows(env, version)
                journal = (tmp_path / "killed.json").resolve()
                marker = (tmp_path / "written.json").resolve()
                child, finished = await launch(env, journal, pause_after_object=marker)
                async with asyncio.timeout(150):
                    while not marker.exists():
                        if finished.done():
                            stdout, stderr = await finished
                            pytest.fail(
                                f"Child exited before PUT barrier: {child.returncode}; {stdout!r}; {stderr!r}"
                            )
                        await asyncio.sleep(0.05)
                staged = json.loads(marker.read_bytes())
                assert staged["key"].endswith(staged["sha256"] + ".json")
                assert rows(env, version)[2:4] == (None, None) and rows(env, version)[11] == 0
                child.kill()
                await asyncio.wait_for(finished, 20)
                assert child.returncode != 0
                async with asyncio.timeout(12):
                    while True:
                        with psycopg.connect(env["db"]["owner_url"]) as c:
                            expired = c.execute(
                                "SELECT leased_until<clock_timestamp() FROM runtime.jobs WHERE id=%s",
                                (job,),
                            ).fetchone()[0]
                        if expired:
                            break
                        await asyncio.sleep(0.1)
                child, finished = await launch(env, journal)
                stdout, stderr = await asyncio.wait_for(finished, 150)
                assert child.returncode == 0, (stdout, stderr)
                state = rows(env, version)
                assert (
                    state[6:9] == ("queued", 2, None)
                    and state[11] > 0
                    and state[9:11] == initial[9:11]
                )
                assert receipt["document_version_id"] == str(version)
                snapshot = await owner(env, repo, sessions).inspect(job)
                manifest = parse_processing(
                    "ParseManifest",
                    await ProcessingObjects(store).get(
                        snapshot.row["parse_manifest_ref"],
                        snapshot.row["parse_manifest_sha256"],
                        snapshot.row["parse_manifest_size_bytes"],
                    ),
                    limit_bytes=33554432,
                )
                assert manifest["profile"] == env["profile"] and manifest["coverage"]["complete"]
                assert len(manifest["chunks"]) == state[11]
                assert not any(
                    journal.with_name(journal.stem + s).exists()
                    for s in ("-pdf.json", "-vi.json", "-en.json")
                )
            finally:
                if child and child.returncode is None:
                    child.kill()
                    await child.wait()
                if finished and not finished.done():
                    await finished
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())
