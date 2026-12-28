"""PDF upload → current grant → JobWorker → native sandbox → real PG/MinIO.

All services and originals are synthetic/owned. No runtime OCR/index/Publish.
"""

import asyncio
import base64
import json
import os
import shutil
import subprocess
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
from jobs_worker.knowledge.pdf_consumer import PdfProcessingConsumer
from jobs_worker.knowledge.pdf_sandbox import PdfSandbox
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
from jobs_worker.worker import JobWorker
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from sqlalchemy.exc import OperationalError

from tests.fixtures.docker_context import docker_context
from tests.fixtures.step08c4.pdf_gold import Page, pdf, png_center_rgb
from tests.integration.knowledge.intake.test_uploads import (
    app,
    connections,
    create,
    headers,
    metadata,
    send,
)
from tests.integration.knowledge.processing.test_authority_and_persistence import (
    bind,
    owner,
    rows,
)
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

environment = c2_environment
minio = c2_minio
processing_env = c2_processing_env
real_counter = c2_real_counter
redis_resource = c2_redis_resource

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[5]
EVIDENCE = Path(
    os.environ.get("C4_WORKER_EVIDENCE_DIR", str(ROOT / "artifacts/evidence/step08c4-worker-sql"))
)


@pytest.fixture
def pdf_env(processing_env):
    env = processing_env
    image = json.loads((EVIDENCE / "image.json").read_text(encoding="utf-8-sig"))["Id"]
    env["profile"].update(
        parser_id="docling-pdfium-text",
        parser_version="2.155.0",
        parser_config_sha256=digest(
            (ROOT / "infra/knowledge-pdf/qualification-profile.json").read_bytes()
        ),
        image_sha256=image.removeprefix("sha256:"),
    )
    env["pdf_image"] = image
    return env


async def admit(env, repo, sessions, data):
    repo.pdf_processing = ProcessingAdmission(
        canonical_intake(env["profile"]), "fixture-key-ref", env["cipher"], sessions, (".pdf",)
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        base = await create(client, env)
        path = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents"
        response = await send(
            client, env, path, data, meta=metadata(data, "fixture.pdf", "application/pdf")
        )
        assert response.status_code == 202, response.text
        receipt = response.json()
        assert (
            await send(
                client, env, path, data, meta=metadata(data, "fixture.pdf", "application/pdf")
            )
        ).json() == receipt
    version = UUID(receipt["document_version_id"])
    with psycopg.connect(env["db"]["owner_url"]) as c:
        job = c.execute(
            "SELECT runtime_job_id FROM knowledge.ingestion_jobs WHERE document_version_id=%s",
            (version,),
        ).fetchone()[0]
    return version, job, receipt


def composed(env, repo, store, sessions, counter, *, lease_seconds=30, heartbeat=1, sandbox=None):
    processing = owner(env, repo, sessions, lease_seconds=lease_seconds)
    sandbox = sandbox or PdfSandbox(
        Path(shutil.which("docker")),
        image_id=env["pdf_image"],
        context=docker_context(),
        journal_path=(EVIDENCE / ("journal-" + uuid4().hex + ".json")).resolve(),
    )
    storage = ProcessingStorage(
        processing, ProcessingObjects(store), counter, UnicodeGraphemes(), sandbox
    )
    consumer = PdfProcessingConsumer(
        processing,
        storage,
        sandbox,
        profile_bytes=canonical_intake(env["profile"]),
        heartbeat_seconds=heartbeat,
    )
    return processing, storage, consumer


def worker(env, consumer=None):
    info = psycopg.conninfo.conninfo_to_dict(env["db"]["app_url"])
    url = f"postgresql+psycopg://{info['user']}:{info['password']}@{info['host']}:{info['port']}/{info['dbname']}"
    return JobWorker(
        url, str(env["t"]), str(env["w"]), worker_id="pdf-reused-worker", pdf_processing=consumer
    )


async def read_ref(objects, ref):
    return await objects.get(ref["key"], ref["sha256"], ref["size_bytes"])


def test_actual_worker_pdf_artifacts_sql_handoff_and_fresh_reader(pdf_env, real_counter):
    env = pdf_env
    with connections(env) as (repo, _, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            w = None
            try:
                data = pdf((Page(), Page(content=b"q Q"), Page()))
                version, job, receipt = await admit(env, repo, sessions, data)
                initial = rows(env, version)
                processing, storage, consumer = composed(env, repo, store, sessions, real_counter)
                w = worker(env, consumer)
                assert "ingest" not in w._claimable_job_types()
                assert await w.process_ingest_once()
                assert not await w.process_ingest_once()
                state = rows(env, version)
                assert state[0:2] == ("ingesting", "accepted") and state[4:9] == (
                    "running",
                    None,
                    "queued",
                    1,
                    None,
                )
                assert state[9:11] == initial[9:11] and state[11] == 1
                snapshot = await processing.inspect(job)
                manifest = parse_processing(
                    "ParseManifest",
                    await storage.objects.get(
                        snapshot.row["parse_manifest_ref"],
                        snapshot.row["parse_manifest_sha256"],
                        snapshot.row["parse_manifest_size_bytes"],
                    ),
                    limit_bytes=33554432,
                )
                native = parse_processing(
                    "PdfNativeArtifact",
                    await read_ref(storage.objects, manifest["native"]),
                    limit_bytes=33554432,
                )
                normalized = parse_processing(
                    "NormalizedArtifact",
                    await read_ref(storage.objects, manifest["normalized"]),
                    limit_bytes=33554432,
                )
                assert normalized["text"] == "Alpha page 1Alpha page 1"
                assert manifest["coverage"] == {
                    "expected_units": ["page:1", "page:2", "page:3"],
                    "covered_units": ["page:1", "page:2", "page:3"],
                    "missing_units": [],
                    "complete": True,
                }
                assert [p["kind"] for p in native["pages"]] == ["text", "blank", "text"]
                locators = manifest["chunks"][0]["locators"]
                assert [x["page"] for x in locators if x["kind"] == "pdf_page_span"] == [1, 3]
                assert [(x["start"], x["end"]) for x in locators] == [(0, 24), (0, 12), (12, 24)]
                assert all(x["text_sha256"] == digest(b"Alpha page 1") for x in locators[1:])
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture"
                ) as client:
                    progress = await client.get(
                        f"/v1/workspaces/{env['w']}/knowledge/ingestion-jobs/{receipt['ingestion_job_id']}",
                        headers=headers(env),
                    )
                    assert progress.status_code == 200
                    assert (
                        progress.json()["status"] == "running"
                        and progress.json()["stage"] == "chunk"
                    )
                with psycopg.connect(env["db"]["app_url"]) as c:
                    c.execute(
                        "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                        (str(env["t"]), str(env["w"])),
                    )
                    assert c.execute(
                        "SELECT content,metadata FROM knowledge.chunks WHERE document_version_id=%s",
                        (version,),
                    ).fetchone() == (
                        normalized["text"],
                        {
                            "schema_version": "1.0",
                            "content_hash": manifest["chunks"][0]["content_hash"],
                            "embedding_input_hash": manifest["chunks"][0]["embedding_input_hash"],
                            "locators": locators,
                            "heading_path": [],
                            "normalized_text_sha256": normalized["text_sha256"],
                            "processing_profile_sha256": processing.profile_sha256,
                        },
                    )
                (EVIDENCE / "worker-pdf-observation.json").write_text(
                    json.dumps(
                        {
                            "receipt": receipt,
                            "manifest": manifest,
                            "native": native,
                            "normalized": normalized,
                        },
                        indent=2,
                    )
                )
                # New interpreter + app role, not an owner SELECT or cached row.
                program = "import sys,json,psycopg; p=json.load(sys.stdin); c=psycopg.connect(p['url']); c.execute(\"SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)\",(p['t'],p['w'])); r=c.execute('SELECT parse_manifest_sha256 FROM knowledge.document_versions WHERE id=%s',(p['v'],)).fetchone(); print(json.dumps(r)); c.close()"
                result = await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, "-c", program],
                    input=json.dumps(
                        {
                            "url": env["db"]["app_url"],
                            "t": str(env["t"]),
                            "w": str(env["w"]),
                            "v": str(version),
                        }
                    ),
                    text=True,
                    capture_output=True,
                    check=True,
                    timeout=20,
                )
                assert json.loads(result.stdout) == [snapshot.row["parse_manifest_sha256"]]
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.vector_refs WHERE tenant_id=%s", (env["t"],)
                    ).fetchone() == (0,)
            finally:
                if w:
                    await w.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["scan", "mixed", "blank", "unsupported"])
def test_incomplete_pdf_durable_error_native_regions_no_activation(pdf_env, real_counter, kind):
    env = pdf_env
    page = (
        Page(content=b"", image=True)
        if kind == "scan"
        else Page(image=True)
        if kind == "mixed"
        else Page(content=b"q Q")
        if kind == "blank"
        else Page(content=b"0 0 m 10 10 l S")
    )
    with connections(env) as (repo, _, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, _ = await admit(env, repo, sessions, pdf((page,)))
                _processing, storage, consumer = composed(env, repo, store, sessions, real_counter)
                assert await consumer.run_once("pdf-worker")
                state = rows(env, version)
                assert (
                    state[0:2] == ("failed", "accepted")
                    and state[2:4] == (None, None)
                    and state[4] == "failed"
                    and state[6] == "dead"
                    and state[11] == 0
                )
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    r = c.execute(
                        "SELECT processing_error_ref,processing_error_sha256,processing_error_size_bytes FROM knowledge.ingestion_jobs WHERE runtime_job_id=%s",
                        (job,),
                    ).fetchone()
                error = parse_processing(
                    "ProcessingError", await storage.objects.get(*r), limit_bytes=33554432
                )
                assert error["error_code"] == (
                    "empty_document" if kind == "blank" else "unsupported_content"
                )
                native = parse_processing(
                    "PdfNativeArtifact",
                    await read_ref(storage.objects, error["pdf_native"]),
                    limit_bytes=33554432,
                )
                assert native["original_sha256"] == digest(pdf((page,)))
                assert native["pages"][0]["kind"] == kind
                if kind in ("scan", "mixed"):
                    assert (
                        native["route"] == "needs_ocr"
                        and error["unit_ids"] == ["page:1"]
                        and error["missing_unit_count"] == 1
                    )
                    region = native["required_regions"][0]
                    image = base64.b64decode(region["png_base64"])
                    assert digest(image) == region["png_sha256"] and png_center_rgb(image) == (
                        255,
                        0,
                        0,
                    )
                assert not await consumer.run_once("pdf-worker")
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_missing_handler_and_feature_off_do_not_claim_pdf(pdf_env, real_counter):
    env = pdf_env
    with connections(env) as (repo, _, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            w = worker(env)
            try:
                version, _job, _ = await admit(env, repo, sessions, pdf((Page(),)))
                assert not await w.process_ingest_once()
                processing, _, consumer = composed(env, repo, store, sessions, real_counter)
                processing.enabled = False
                assert not await consumer.run_once("worker")
                processing.enabled = True
                # Actual OS boundary: an execution-host CLI path disappeared.
                # Readiness must fail before any attempt/content read/create.
                consumer.sandbox._docker = str(EVIDENCE / "missing-docker-cli.exe")
                assert not await consumer.run_once("worker")
                assert rows(env, version)[6:9] == ("queued", 0, None)
            finally:
                await w.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


@pytest.mark.parametrize(
    "code,public_code",
    [("integrity_mismatch", "corrupt_document"), ("outcome_unknown", "unsafe_retry")],
)
def test_processing_failure_and_running_stage_use_existing_http_contract(
    pdf_env, real_counter, code, public_code
):
    env = pdf_env
    with connections(env) as (repo, _, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = None
            try:
                version, job, receipt = await admit(env, repo, sessions, pdf((Page(),)))
                processing, storage, consumer = composed(env, repo, store, sessions, real_counter)
                lease = await processing.claim(job, "worker")
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture"
                ) as client:
                    path = f"/v1/workspaces/{env['w']}/knowledge/ingestion-jobs/{receipt['ingestion_job_id']}"
                    running = await client.get(path, headers=headers(env))
                    assert running.status_code == 200 and running.json()["stage"] == "parse"
                    await storage.fail(lease, code)
                    response = await client.get(path, headers=headers(env))
                    assert response.status_code == 200, response.text
                    assert (
                        response.json()["status"] == "failed"
                        and response.json()["stage"] == "terminal"
                    )
                    assert (
                        response.json()["error_code"] == public_code and rows(env, version)[11] == 0
                    )
            finally:
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_pdf_competing_claim_expiry_reused_worker_and_all_stale_mutations(pdf_env, real_counter):
    env = pdf_env
    with connections(env) as (repo, _, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                data = pdf((Page(),))
                version, job, _ = await admit(env, repo, sessions, data)
                processing, storage, consumer = composed(
                    env, repo, store, sessions, real_counter, lease_seconds=1, heartbeat=0.1
                )
                claims = await asyncio.gather(
                    processing.claim(job, "same-worker"), processing.claim(job, "same-worker")
                )
                assert sum(x is not None for x in claims) == 1
                old = next(x for x in claims if x is not None)
                observed = await consumer.sandbox.extract(data)
                await asyncio.sleep(1.1)
                assert await processing.reclaim(job)
                lease = await processing.claim(job, "same-worker")
                assert lease and lease.lease_token != old.lease_token and lease.attempt == 2
                snapshot = await processing.barrier(lease)
                artifacts = build_artifacts(
                    snapshot,
                    old,
                    observed.text,
                    plan_chunks(
                        observed.text, real_counter, UnicodeGraphemes(), ChunkOptions(384, 48)
                    ),
                    observed,
                )
                for mutation in [
                    lambda: processing.heartbeat(old),
                    lambda: processing.retry(old),
                    lambda: storage.fail(old, "unsupported_content"),
                    lambda: storage.activate(
                        old, artifacts.normalized, artifacts.manifest, artifacts.native
                    ),
                ]:
                    with pytest.raises(LostJobLeaseError):
                        await mutation()
                assert rows(env, version)[11] == 0
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


@pytest.mark.parametrize(
    "fault", ["native_page", "native_box", "chunk_locator", "sql_rollback", "lost_ack"]
)
def test_pdf_independent_replay_atomic_rollback_and_exact_commit_ack(
    pdf_env, real_counter, monkeypatch, fault
):
    env = pdf_env
    with connections(env) as (repo, _, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = None
            try:
                data = pdf((Page(), Page(content=b"q Q"), Page()))
                version, job, _ = await admit(env, repo, sessions, data)
                processing, storage, consumer = composed(env, repo, store, sessions, real_counter)
                lease = await processing.claim(job, "worker")
                observed = await consumer.sandbox.extract(data)
                artifact = build_artifacts(
                    await processing.barrier(lease),
                    lease,
                    observed.text,
                    plan_chunks(
                        observed.text, real_counter, UnicodeGraphemes(), ChunkOptions(384, 48)
                    ),
                    observed,
                )
                normal, manifest, native = artifact.normalized, artifact.manifest, artifact.native
                if fault.startswith("native_"):
                    value = json.loads(native)
                    if fault == "native_page":
                        value["pages"].pop(1)
                    else:
                        value["pages"][0]["blocks"][0]["box"]["x0"] += 0.01
                    native = canonical_intake(value)
                if fault == "chunk_locator":
                    value = json.loads(manifest)
                    value["chunks"][0]["locators"][1]["page"] = 2
                    value["chunk_membership_sha256"] = digest(canonical_intake(value["chunks"]))
                    manifest = canonical_intake(value)
                if fault == "sql_rollback":
                    with psycopg.connect(env["db"]["owner_url"]) as c:
                        c.execute(
                            "ALTER TABLE knowledge.document_versions ADD CONSTRAINT fixture_pdf_rollback CHECK(parse_manifest_ref IS NULL)"
                        )
                if fault == "lost_ack":
                    activate = storage._activate_sql

                    async def lost_ack(*args):
                        await activate(*args)
                        raise OperationalError("fixture ACK loss after real commit", None, None)

                    monkeypatch.setattr(storage, "_activate_sql", lost_ack)
                    await storage.activate(lease, normal, manifest, native)
                    assert await storage.confirm_activation(lease, artifact)
                    assert rows(env, version)[11] == 1
                else:
                    with pytest.raises(
                        ProcessingCommitUnconfirmed
                        if fault == "sql_rollback"
                        else ProcessingIntegrityError
                    ):
                        await storage.activate(lease, normal, manifest, native)
                    assert rows(env, version)[2:4] == (None, None) and rows(env, version)[11] == 0
            finally:
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_actual_pdf_admission_dependency_flag_rollback_and_null_backlog(pdf_env, monkeypatch):
    from control_api.core.settings import settings
    from control_api.modules.knowledge.api import dependencies

    env = pdf_env
    with connections(env) as (repo, _, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            previous = app.dependency_overrides.pop(dependencies.get_repository)
            monkeypatch.setattr(dependencies, "AsyncSessionLocal", repo.factory)
            monkeypatch.setattr(settings, "knowledge_text_processing_enabled", False)
            monkeypatch.setattr(settings, "knowledge_pdf_text_processing_enabled", True)
            app.state.knowledge_pdf_processing_admission = ProcessingAdmission(
                canonical_intake(env["profile"]),
                "fixture-key-ref",
                env["cipher"],
                sessions,
                (".pdf",),
            )
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture"
                ) as client:
                    base = await create(client, env)
                    path = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents"
                    data = pdf((Page(),))
                    meta = metadata(data, "fixture.pdf", "application/pdf")
                    response = await send(client, env, path, data, meta=meta)
                    assert response.status_code == 202, response.text
                    version = UUID(response.json()["document_version_id"])
                    grant = rows(env, version)[9:11]
                    assert grant[0] is not None
                    monkeypatch.setattr(settings, "knowledge_pdf_text_processing_enabled", False)
                    replay = await send(client, env, path, data, meta=meta)
                    assert replay.json() == response.json() and rows(env, version)[9:11] == grant
                    legacy = await send(
                        client, env, path, data, meta=meta, key="pdf-flag-off-00001"
                    )
                    assert legacy.status_code == 202
                    legacy_version = UUID(legacy.json()["document_version_id"])
                    assert rows(env, legacy_version)[9] is None
                    monkeypatch.setattr(settings, "knowledge_pdf_text_processing_enabled", True)
                    assert (
                        await send(client, env, path, data, meta=meta, key="pdf-flag-off-00001")
                    ).json() == legacy.json()
                    assert (
                        rows(env, legacy_version)[9] is None and rows(env, legacy_version)[7] == 0
                    )
                    del app.state.knowledge_pdf_processing_admission
                    assert (
                        await send(client, env, path, data, meta=meta, key="missing-pdf-config-01")
                    ).status_code == 503
            finally:
                if hasattr(app.state, "knowledge_pdf_processing_admission"):
                    del app.state.knowledge_pdf_processing_admission
                app.dependency_overrides[dependencies.get_repository] = previous
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def child_configuration(env, journal):
    info = psycopg.conninfo.conninfo_to_dict(env["db"]["app_url"])
    common = f"{info['user']}:{info['password']}@{info['host']}:{info['port']}/{info['dbname']}"
    key = env["cipher"]._keys.resolve(
        service="knowledge-processing",
        tenant_id=env["t"],
        workspace_id=env["w"],
        purpose="knowledge_parse_chunk",
        key_id="fixture-key-ref",
    )
    return {
        "tenant": str(env["t"]),
        "workspace": str(env["w"]),
        "sync_url": "postgresql+psycopg://" + common,
        "async_url": "postgresql+asyncpg://" + common,
        "redis_url": env["redis_url"],
        "object_url": env["minio"][1],
        "object_secret": env["minio"][2],
        "key": base64.b64encode(key).decode(),
        "profile": env["profile"],
        "journal": str(journal),
    }


async def launch_worker(env, journal):
    child_env = dict(os.environ)
    child_env["PYTHONPATH"] = os.pathsep.join(
        str(ROOT / p)
        for p in [
            ".",
            "apps/jobs-worker/src",
            "libs/python/agent-contracts/src",
            "libs/python/platform-common/src",
            "apps/agent-runtime/src",
        ]
    )
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        str(ROOT / "tests/fixtures/step08c4/worker_process.py"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env,
    )
    return child, asyncio.create_task(
        child.communicate(json.dumps(child_configuration(env, journal)).encode())
    )


def test_real_child_main_once_and_restart_no_duplicate_pdf(pdf_env):
    env = pdf_env
    with connections(env) as (repo, _, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, _job, _ = await admit(
                    env, repo, sessions, pdf((Page(), Page(content=b"q Q"), Page()))
                )
                journal = (EVIDENCE / ("child-" + uuid4().hex + ".json")).resolve()
                child, finished = await launch_worker(env, journal)
                async with asyncio.timeout(120):
                    stdout, stderr = await finished
                assert child.returncode == 0, (stdout, stderr)
                before = rows(env, version)
                assert (
                    before[0:2] == ("ingesting", "accepted")
                    and before[6:9] == ("queued", 1, None)
                    and before[11] == 1
                )
                assert not journal.exists()
                child, finished = await launch_worker(env, journal)
                async with asyncio.timeout(60):
                    stdout, stderr = await finished
                assert child.returncode == 0, (stdout, stderr)
                assert rows(env, version) == before
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


@pytest.mark.parametrize("action", ["revoke", "cancel", "kill"])
def test_live_parser_heartbeat_revocation_cancellation_and_physical_crash(
    pdf_env, real_counter, action
):
    env = pdf_env
    # Native blank inspection renders 200 large pages. No artificial sleep or
    # replacement parser: the actual fixed image remains CPU-busy at the barrier.
    data = pdf(
        tuple(Page(content=b"q Q", crop=(0, 0, 900, 900), media=(900, 900)) for _ in range(69))
        + (Page(),)
    )
    with connections(env) as (repo, _, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            task = None
            child = None
            finished = None
            consumer = None
            journal = (EVIDENCE / ("live-" + uuid4().hex + ".json")).resolve()
            try:
                version, job, _ = await admit(env, repo, sessions, data)
                if action == "kill":
                    child, finished = await launch_worker(env, journal)
                else:
                    sandbox = PdfSandbox(
                        Path(shutil.which("docker")),
                        image_id=env["pdf_image"],
                        context=docker_context(),
                        journal_path=journal,
                    )
                    _processing, _storage, consumer = composed(
                        env,
                        repo,
                        store,
                        sessions,
                        real_counter,
                        lease_seconds=6,
                        heartbeat=1,
                        sandbox=sandbox,
                    )
                    task = asyncio.create_task(consumer.run_once("live-worker"))
                start = time.monotonic()
                first_deadline = None
                record = None
                while True:
                    if journal.exists():
                        record = json.loads(journal.read_bytes())
                        if record["created"]:
                            with psycopg.connect(env["db"]["owner_url"]) as c:
                                deadline = c.execute(
                                    "SELECT leased_until FROM runtime.jobs WHERE id=%s", (job,)
                                ).fetchone()[0]
                            if first_deadline is None:
                                first_deadline = deadline
                            if time.monotonic() - start >= 8 and deadline > first_deadline:
                                command = [
                                    shutil.which("docker"),
                                    "--context",
                                    docker_context(),
                                    "inspect",
                                    record["name"],
                                ]
                                result = await asyncio.to_thread(
                                    subprocess.check_output, command, timeout=10
                                )
                                actual = json.loads(result)[0]
                                assert (
                                    actual["State"]["Running"]
                                    and actual["Image"] == env["pdf_image"]
                                )
                                assert actual["Config"]["Labels"]["eap.c4.owner"] == record["owner"]
                                break
                    if task is not None:
                        assert not task.done(), (
                            "Actual parser finished before slow-parser heartbeat oracle"
                        )
                    if child is not None:
                        assert child.returncode is None
                    assert time.monotonic() - start < 45
                    await asyncio.sleep(0.1)
                if action == "revoke":
                    env["redis_client"].set(
                        "revocation:session:" + bind(env).session_id, int(time.time()) + 900
                    )
                    async with asyncio.timeout(30):
                        assert await task
                    assert rows(env, version)[0] == "failed"
                elif action == "cancel":
                    consumer.stop()
                    with pytest.raises(asyncio.CancelledError):
                        async with asyncio.timeout(30):
                            await task
                else:
                    child.kill()  # Actual interpreter termination; no finally runs.
                    async with asyncio.timeout(20):
                        await finished
                    assert child.returncode != 0 and journal.exists()
                    # A fresh adapter acquires the released OS lock and removes
                    # only persisted name+owner+image before any next claim.
                    recovery = PdfSandbox(
                        Path(shutil.which("docker")),
                        image_id=env["pdf_image"],
                        context=docker_context(),
                        journal_path=journal,
                    )
                    await recovery.reconcile()
                    await recovery.aclose()
                    assert not journal.exists()
                assert rows(env, version)[2:4] == (None, None) and rows(env, version)[11] == 0
                remaining = await asyncio.to_thread(
                    subprocess.check_output,
                    [
                        shutil.which("docker"),
                        "--context",
                        docker_context(),
                        "ps",
                        "-aq",
                        "--filter",
                        "name=^/" + record["name"] + "$",
                        "--filter",
                        "label=eap.c4.owner=" + record["owner"],
                    ],
                    timeout=10,
                )
                assert not remaining.strip()
                if action == "kill":
                    await asyncio.sleep(6.1)
                    child, finished = await launch_worker(env, journal)
                    async with asyncio.timeout(240):
                        stdout, stderr = await finished
                    assert child.returncode == 0, (stdout, stderr)
                    state = rows(env, version)
                    assert state[0:2] == ("ingesting", "accepted")
                    assert state[6:9] == ("queued", 2, None) and state[11] == 1
                    assert not journal.exists()
                    with psycopg.connect(env["db"]["owner_url"]) as connection:
                        locators = connection.execute(
                            "SELECT metadata->'locators' FROM knowledge.chunks WHERE document_version_id=%s",
                            (version,),
                        ).fetchone()[0]
                    assert [
                        value["page"] for value in locators if value["kind"] == "pdf_page_span"
                    ] == [70]
            finally:
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                if child is not None and child.returncode is None:
                    child.kill()
                    await child.wait()
                if consumer is not None:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())
