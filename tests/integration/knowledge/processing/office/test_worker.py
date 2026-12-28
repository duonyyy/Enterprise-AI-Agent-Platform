"""Real HTTP grant -> Office child main -> immutable MinIO -> app-role SQL."""

import asyncio
import json
import os
import shutil
import sys
import time
import zipfile
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import parse_processing
from control_api.core.settings import settings
from control_api.modules.knowledge.api import dependencies
from control_api.modules.knowledge.models.processing import ProcessingAdmission
from jobs_worker.knowledge.office_consumer import OfficeProcessingConsumer
from jobs_worker.knowledge.office_sandbox import OFFICE_CONFIG_SHA256, OfficeSandbox
from jobs_worker.knowledge.processing_artifacts import (
    ProcessingIntegrityError,
    build_artifacts,
    digest,
)
from jobs_worker.knowledge.processing_storage import ProcessingObjects, ProcessingStorage
from jobs_worker.knowledge.text_adapters import UnicodeGraphemes
from jobs_worker.leases import LostJobLeaseError
from jobs_worker.worker import JobWorker
from platform_common.ingest_sessions import RedisIngestSessionAuthority

from tests.fixtures.docker_context import docker_context
from tests.fixtures.step08c3.office_gold import (
    DOCX_TEXT,
    PPTX_TEXT,
    W,
    archive,
    docx_parts,
    gold,
    pptx_parts,
    shape,
    wp,
)
from tests.integration.knowledge.intake.test_uploads import (
    app,
    connections,
    create,
    metadata,
    send,
)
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

environment = c2_environment
minio = c2_minio
processing_env = c2_processing_env
real_counter = c2_real_counter
redis_resource = c2_redis_resource
pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[5]
EVIDENCE = Path(
    os.environ.get(
        "C3_OFFICE_EVIDENCE_DIR", str(ROOT / "artifacts/evidence/step08c3-office-worker")
    )
)


@pytest.fixture
def office_env(processing_env):
    env = processing_env
    image = json.loads((EVIDENCE / "image.json").read_bytes())["Id"]
    env["profile"].update(
        parser_id="fixed-ooxml",
        parser_version="1.0",
        parser_config_sha256=OFFICE_CONFIG_SHA256,
        image_sha256=image.removeprefix("sha256:"),
    )
    env["office_image"] = image
    return env


async def admit(env, repo, sessions, data, format):
    repo.office_processing = ProcessingAdmission(
        canonical_intake(env["profile"]),
        "fixture-key-ref",
        env["cipher"],
        sessions,
        (".docx", ".pptx"),
    )
    mime = "application/vnd.openxmlformats-officedocument." + (
        "wordprocessingml.document" if format == "docx" else "presentationml.presentation"
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        base = await create(client, env, slug="office-" + uuid4().hex[:12])
        path = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents"
        meta = metadata(data, "fixture." + format, mime)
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


def composed(env, repo, store, sessions, counter, journal, *, lease_seconds=30, heartbeat=1):
    repository = owner(env, repo, sessions, lease_seconds=lease_seconds)
    sandbox = OfficeSandbox(
        Path(shutil.which("docker")),
        image_id=env["office_image"],
        context=docker_context(),
        journal_path=journal,
    )
    storage = ProcessingStorage(
        repository,
        ProcessingObjects(store),
        counter,
        UnicodeGraphemes(),
        office_preparation=sandbox,
    )
    consumer = OfficeProcessingConsumer(
        repository,
        storage,
        sandbox,
        profile_bytes=canonical_intake(env["profile"]),
        heartbeat_seconds=heartbeat,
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
        str(ROOT / "tests/fixtures/step08c3/worker_process.py"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env,
    )
    config = child_configuration(env, journal)
    if pause_after_object:
        config["pause_after_object"] = str(pause_after_object)
    return child, asyncio.create_task(child.communicate(json.dumps(config).encode()))


@pytest.mark.parametrize("format,expected", [("docx", DOCX_TEXT), ("pptx", PPTX_TEXT)])
def test_office_child_main_exact_native_artifacts_sql_and_idempotent_restart(
    office_env, tmp_path, format, expected
):
    env = office_env
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                original = gold(format)
                version, job, _receipt = await admit(env, repo, sessions, original, format)
                initial = rows(env, version)
                journal = (tmp_path / "worker.json").resolve()
                child, finished = await launch(env, journal)
                async with asyncio.timeout(120):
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
                assert state[9:11] == initial[9:11] and state[11] > 0 and not journal.exists()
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
                    "OfficeNativeArtifact", await read(manifest["native"]), limit_bytes=33554432
                )
                assert (
                    normalized["text"] == expected
                    and normalized["format"] == native["format"] == format
                )
                assert (
                    native["original_sha256"] == digest(original)
                    and native["coverage"] == manifest["coverage"]
                )
                assert manifest["coverage"] == {
                    "expected_units": [u["unit_id"] for u in native["units"]],
                    "covered_units": [u["unit_id"] for u in native["units"]],
                    "missing_units": [],
                    "complete": True,
                }
                unit_ids = {u["unit_id"] for u in native["units"]}
                assert all(
                    l["unit_id"] in unit_ids
                    for b in normalized["blocks"]
                    for l in b["native_locators"]
                )
                assert all(
                    l["unit_id"] in unit_ids
                    for c in manifest["chunks"]
                    for l in c["locators"]
                    if l["kind"] == "office_unit_span"
                )
                assert len(manifest["chunks"]) == state[11] and manifest[
                    "chunk_membership_sha256"
                ] == digest(canonical_intake(manifest["chunks"]))
                with psycopg.connect(env["db"]["owner_url"]) as connection:
                    saved = connection.execute(
                        "SELECT id,ordinal,content,token_count,metadata FROM knowledge.chunks WHERE document_version_id=%s ORDER BY ordinal",
                        (version,),
                    ).fetchall()
                    assert [str(row[0]) for row in saved] == [
                        c["chunk_id"] for c in manifest["chunks"]
                    ]
                    assert [row[3] for row in saved] == [
                        c["token_count"] for c in manifest["chunks"]
                    ]
                    assert all(
                        row[4]["locators"] == c["locators"]
                        for row, c in zip(saved, manifest["chunks"], strict=True)
                    )
                child, finished = await launch(env, journal)
                async with asyncio.timeout(120):
                    stdout, stderr = await finished
                assert child.returncode == 0, (stdout, stderr)
                assert rows(env, version) == state
                (EVIDENCE / (format + "-worker.json")).write_text(
                    json.dumps(
                        {
                            "version": str(version),
                            "job": str(job),
                            "manifest_sha256": snapshot.row["parse_manifest_sha256"],
                            "units": sorted(unit_ids),
                            "chunks": len(saved),
                            "state": [str(v) for v in state[:9]],
                        }
                    ),
                    encoding="utf-8",
                )
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


def test_real_api_office_flag_composes_new_grants_without_authorizing_legacy_backlog(
    office_env, monkeypatch
):
    env = office_env
    absent = object()
    previous_admission = app.state._state.get("knowledge_office_processing_admission", absent)
    with connections(env) as (repo, _, _store, engine):
        previous = app.dependency_overrides.pop(dependencies.get_repository)
        monkeypatch.setattr(dependencies, "AsyncSessionLocal", repo.factory)
        monkeypatch.setattr(settings, "knowledge_text_processing_enabled", False)
        monkeypatch.setattr(settings, "knowledge_pdf_text_processing_enabled", False)
        monkeypatch.setattr(settings, "knowledge_office_processing_enabled", False)

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                admission = ProcessingAdmission(
                    canonical_intake(env["profile"]),
                    "fixture-key-ref",
                    env["cipher"],
                    sessions,
                    (".docx", ".pptx"),
                )
                app.state.knowledge_office_processing_admission = admission
                data = gold("docx")
                meta = metadata(
                    data,
                    "fixture.docx",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture"
                ) as client:
                    base = await create(client, env, "office-flags")
                    path = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents"
                    legacy = await send(
                        client, env, path, data, key="office-legacy-000001", meta=meta
                    )
                    assert legacy.status_code == 202, legacy.text
                    old = UUID(legacy.json()["document_version_id"])
                    before = rows(env, old)
                    assert before[9] is None and before[7] == 0
                    monkeypatch.setattr(settings, "knowledge_office_processing_enabled", True)
                    assert (
                        await send(client, env, path, data, key="office-legacy-000001", meta=meta)
                    ).json() == legacy.json()
                    assert rows(env, old) == before
                    authorized = await send(
                        client, env, path, data, key="office-authorized-0001", meta=meta
                    )
                    assert authorized.status_code == 202, authorized.text
                    new = UUID(authorized.json()["document_version_id"])
                    assert rows(env, new)[9] is not None and rows(env, new)[7] == 0
                    with psycopg.connect(env["db"]["owner_url"]) as connection:
                        assert connection.execute(
                            "SELECT run_id FROM runtime.jobs WHERE id=(SELECT runtime_job_id FROM knowledge.ingestion_jobs WHERE document_version_id=%s)",
                            (new,),
                        ).fetchone() == (None,)
                    app.state.knowledge_office_processing_admission = None
                    assert (
                        await send(
                            client, env, path, data, key="office-missing-config-01", meta=meta
                        )
                    ).status_code == 503
            finally:
                await sessions.aclose()
                await engine.dispose()

        try:
            asyncio.run(run())
        finally:
            app.dependency_overrides[dependencies.get_repository] = previous
            if previous_admission is absent:
                app.state._state.pop("knowledge_office_processing_admission", None)
            else:
                app.state.knowledge_office_processing_admission = previous_admission


@pytest.mark.parametrize("format", ["docx", "pptx"])
def test_office_forged_native_mapping_cannot_activate_partial_sql(
    office_env, real_counter, tmp_path, format
):
    env = office_env
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = None
            try:
                version, job, _ = await admit(env, repo, sessions, gold(format), format)
                repository, storage, consumer = composed(
                    env, repo, store, sessions, real_counter, (tmp_path / "office.json").resolve()
                )
                lease = await repository.claim(job, "office-worker")
                observed = await consumer.sandbox.prepare(gold(format), format)
                artifacts = build_artifacts(
                    await repository.barrier(lease),
                    lease,
                    observed.native.document,
                    observed.chunks,
                    office=observed.native,
                )
                forged = json.loads(artifacts.native)
                forged["units"][0]["row_span"] = 2
                with pytest.raises(ProcessingIntegrityError, match="parse_artifact_semantics"):
                    await storage.activate(
                        lease, artifacts.normalized, artifacts.manifest, canonical_intake(forged)
                    )
                assert rows(env, version)[2:4] == (None, None) and rows(env, version)[11] == 0
                await storage.activate(
                    lease, artifacts.normalized, artifacts.manifest, artifacts.native
                )
                assert rows(env, version)[2] is not None and rows(env, version)[11] == len(
                    artifacts.chunks
                )
            finally:
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


@pytest.mark.parametrize("format", ["docx", "pptx"])
@pytest.mark.parametrize("action", ["cancel", "revoke"])
def test_actual_office_parser_keeps_heartbeat_and_cancels_on_current_authority(
    office_env, real_counter, tmp_path, format, action
):
    env = office_env
    slow = "a 👩‍💻 repeated source " * 3000
    parts = docx_parts() if format == "docx" else pptx_parts()
    if format == "docx":
        parts["word/document.xml"] = (
            f'<w:document xmlns:w="{W}"><w:body>{wp(slow)}<w:sectPr/></w:body></w:document>'
        )
    else:
        parts["ppt/slides/slide9.xml"] = parts["ppt/slides/slide9.xml"].replace(
            shape(2, "Tiếng Việt"), shape(2, slow)
        )
    data = archive(parts, compression=zipfile.ZIP_STORED)
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = task = None
            journal = (tmp_path / "live.json").resolve()
            try:
                version, job, _ = await admit(env, repo, sessions, data, format)
                _repository, _storage, consumer = composed(
                    env, repo, store, sessions, real_counter, journal, lease_seconds=6, heartbeat=1
                )
                task = asyncio.create_task(consumer.run_once("live-office"))
                first = None
                async with asyncio.timeout(30):
                    while True:
                        if journal.exists():
                            record = json.loads(journal.read_bytes())
                            if record["created"]:
                                with psycopg.connect(env["db"]["owner_url"]) as connection:
                                    deadline = connection.execute(
                                        "SELECT leased_until FROM runtime.jobs WHERE id=%s", (job,)
                                    ).fetchone()[0]
                                if first is None:
                                    first = deadline
                                if deadline > first:
                                    status, actual = await consumer.sandbox._command(
                                        ("inspect", "--format", "{{json .State}}", record["name"])
                                    )
                                    assert status == 0 and json.loads(actual)["Running"]
                                    break
                        assert not task.done(), (
                            "Actual Office parser completed before live heartbeat oracle"
                        )
                        await asyncio.sleep(0.05)
                if action == "cancel":
                    consumer.stop()
                    with pytest.raises(asyncio.CancelledError):
                        async with asyncio.timeout(30):
                            await task
                else:
                    env["redis_client"].set(
                        "revocation:session:" + bind(env).session_id, int(time.time()) + 900
                    )
                    async with asyncio.timeout(30):
                        assert await task
                    assert rows(env, version)[0] == "failed"
                assert (
                    rows(env, version)[2:4] == (None, None)
                    and rows(env, version)[11] == 0
                    and not journal.exists()
                )
                status, left = await consumer.sandbox._command(
                    (
                        "ps",
                        "-aq",
                        "--filter",
                        "name=^/" + record["name"] + "$",
                        "--filter",
                        "label=eap.c3.owner=" + record["owner"],
                    )
                )
                assert status == 0 and not left.strip()
            finally:
                if task:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


@pytest.mark.parametrize("format", ["docx", "pptx"])
def test_office_competing_claim_and_reused_worker_cannot_write_stale_attempt(
    office_env, real_counter, tmp_path, format
):
    env = office_env
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = None
            try:
                version, job, _ = await admit(env, repo, sessions, gold(format), format)
                repository, storage, consumer = composed(
                    env,
                    repo,
                    store,
                    sessions,
                    real_counter,
                    (tmp_path / "office.json").resolve(),
                    lease_seconds=1,
                    heartbeat=0.1,
                )
                claims = await asyncio.gather(
                    repository.claim(job, "same-worker"), repository.claim(job, "same-worker")
                )
                assert sum(c is not None for c in claims) == 1
                old = next(c for c in claims if c is not None)
                observed = await consumer.sandbox.prepare(gold(format), format)
                await asyncio.sleep(1.1)
                assert await repository.reclaim(job)
                current = await repository.claim(job, "same-worker")
                assert current and current.lease_token != old.lease_token and current.attempt == 2

                async def live_heartbeat():
                    while True:
                        await repository.heartbeat(current)
                        await asyncio.sleep(0.1)

                # This manually claimed one-second lease needs the same live
                # heartbeat a real consumer has during sequential network IO.
                # Keep the old expiry and every stale-token denial unchanged.
                beat = asyncio.create_task(live_heartbeat())
                try:
                    artifacts = build_artifacts(
                        await repository.barrier(current),
                        old,
                        observed.native.document,
                        observed.chunks,
                        office=observed.native,
                    )
                    for mutation in (
                        lambda: repository.heartbeat(old),
                        lambda: repository.retry(old),
                        lambda: storage.fail(old, "unsupported_content"),
                        lambda: storage.activate(
                            old, artifacts.normalized, artifacts.manifest, artifacts.native
                        ),
                    ):
                        with pytest.raises(LostJobLeaseError):
                            await mutation()
                    assert rows(env, version)[2:4] == (None, None) and rows(env, version)[11] == 0
                finally:
                    beat.cancel()
                    try:
                        await beat
                    except asyncio.CancelledError:
                        pass
                # Retry under the current token is the shared owner, not a new
                # Office-specific state machine.
                await repository.retry(current)
            finally:
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


@pytest.mark.parametrize("mode", ["no_handler", "flag_off", "backend_off", "revoked_write"])
def test_office_disabled_or_unauthorized_does_not_consume_job(
    office_env, real_counter, tmp_path, monkeypatch, mode
):
    env = office_env
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = worker = None
            try:
                version, _job, _ = await admit(env, repo, sessions, gold("docx"), "docx")
                repository, _storage, consumer = composed(
                    env, repo, store, sessions, real_counter, (tmp_path / "office.json").resolve()
                )
                config = child_configuration(env, tmp_path / "unused.json")
                if mode == "no_handler":
                    worker = JobWorker(config["sync_url"], str(env["t"]), str(env["w"]))
                    assert not await worker.process_ingest_once()
                elif mode == "flag_off":
                    for name, value in {
                        "DATABASE_URL": config["sync_url"],
                        "WORKER_TENANT_ID": str(env["t"]),
                        "WORKER_WORKSPACE_ID": str(env["w"]),
                        "RUN_WORKER_EXECUTION_ENABLED": "false",
                        "KNOWLEDGE_TEXT_PROCESSING_ENABLED": "false",
                        "KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED": "false",
                        "KNOWLEDGE_OFFICE_PROCESSING_ENABLED": "false",
                    }.items():
                        monkeypatch.setenv(name, value)
                    worker = JobWorker.from_environment(office_processing=consumer)
                    assert not await worker.process_ingest_once()
                elif mode == "backend_off":
                    repository.backend_available = False
                    assert not await consumer.run_once("worker")
                else:
                    with psycopg.connect(env["db"]["owner_url"]) as connection:
                        connection.execute(
                            "DELETE FROM knowledge.base_grants WHERE tenant_id=%s AND workspace_id=%s AND principal_kind='user' AND principal_key=%s AND permission='write'",
                            (env["t"], env["w"], str(env["users"]["owner"])),
                        )
                    assert not await consumer.run_once("worker")
                state = rows(env, version)
                assert (
                    state[6:9] == ("queued", 0, None)
                    and state[11] == 0
                    and state[2:4] == (None, None)
                )
            finally:
                if worker:
                    await worker.aclose()
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


@pytest.mark.parametrize("format", ["docx", "pptx"])
def test_office_physical_worker_kill_after_immutable_put_recovers_without_stale_activation(
    office_env, tmp_path, format
):
    env = office_env
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            child = finished = None
            try:
                version, job, _ = await admit(env, repo, sessions, gold(format), format)
                journal = (tmp_path / "worker.json").resolve()
                marker = (tmp_path / "staged.json").resolve()
                child, finished = await launch(env, journal, pause_after_object=marker)
                async with asyncio.timeout(120):
                    while not marker.exists():
                        if finished.done():
                            _out, _err = await finished
                            pytest.fail(f"Worker exited before PUT barrier: {child.returncode}")
                        await asyncio.sleep(0.05)
                staged = json.loads(marker.read_bytes())
                assert staged["key"].endswith(staged["sha256"] + ".json")
                assert rows(env, version)[2:4] == (None, None) and rows(env, version)[11] == 0
                child.kill()
                async with asyncio.timeout(20):
                    await finished
                assert child.returncode != 0
                async with asyncio.timeout(12):
                    while True:
                        with psycopg.connect(env["db"]["owner_url"]) as connection:
                            expired = connection.execute(
                                "SELECT leased_until<clock_timestamp() FROM runtime.jobs WHERE id=%s",
                                (job,),
                            ).fetchone()[0]
                        if expired:
                            break
                        await asyncio.sleep(0.1)
                child, finished = await launch(env, journal)
                async with asyncio.timeout(120):
                    stdout, stderr = await finished
                assert child.returncode == 0, (stdout, stderr)
                state = rows(env, version)
                assert (
                    state[0] == "ingesting"
                    and state[6:9] == ("queued", 2, None)
                    and state[11] > 0
                    and not journal.exists()
                )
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
                assert len(manifest["chunks"]) == state[11] and manifest["coverage"]["complete"]
            finally:
                if child and child.returncode is None:
                    child.kill()
                    await child.wait()
                if finished and not finished.done():
                    await finished
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


@pytest.mark.parametrize("format", ["docx", "pptx"])
def test_bad_office_durable_missing_units_does_not_block_good_file(
    office_env, real_counter, tmp_path, format
):
    env = office_env
    parts = docx_parts() if format == "docx" else pptx_parts()
    main = "word/document.xml" if format == "docx" else "ppt/slides/slide9.xml"
    end = "</w:body>" if format == "docx" else "</p:spTree>"
    addition = (
        "<w:p><w:r><w:drawing/></w:r></w:p>"
        if format == "docx"
        else '<p:pic><p:nvPicPr><p:cNvPr id="42" name="image"/></p:nvPicPr></p:pic>'
    )
    parts[main] = parts[main].replace(end, addition + end)
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = None
            try:
                bad, bad_job, _receipt = await admit(env, repo, sessions, archive(parts), format)
                good, _good_job, _ = await admit(env, repo, sessions, gold(format), format)
                _repository, storage, consumer = composed(
                    env, repo, store, sessions, real_counter, (tmp_path / "office.json").resolve()
                )
                assert await consumer.run_once("office-worker")
                assert await consumer.run_once("office-worker")
                assert rows(env, bad)[0] == "failed" and rows(env, bad)[11] == 0
                assert rows(env, good)[0] == "ingesting" and rows(env, good)[11] > 0
                with psycopg.connect(env["db"]["owner_url"]) as connection:
                    saved_error = connection.execute(
                        "SELECT processing_error_ref,processing_error_sha256,processing_error_size_bytes FROM knowledge.ingestion_jobs WHERE runtime_job_id=%s",
                        (bad_job,),
                    ).fetchone()
                # Fresh immutable object reads are independent of parser RAM.
                error = parse_processing(
                    "ProcessingError", await storage.objects.get(*saved_error), limit_bytes=33554432
                )
                ref = error["office_native"]
                native = parse_processing(
                    "OfficeNativeArtifact",
                    await storage.objects.get(ref["key"], ref["sha256"], ref["size_bytes"]),
                    limit_bytes=33554432,
                )
                assert (
                    error["error_code"] == "unsupported_content" and error["missing_unit_count"] > 0
                )
                assert (
                    error["unit_ids"] == native["coverage"]["missing_units"]
                    and not native["coverage"]["complete"]
                )
                assert set(error["unit_ids"]).isdisjoint(native["coverage"]["covered_units"])
            finally:
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


def test_empty_word_records_durable_empty_document_without_claiming_complete(
    office_env, real_counter, tmp_path
):
    env = office_env
    parts = docx_parts()
    parts["word/document.xml"] = (
        f'<w:document xmlns:w="{W}"><w:body><w:sectPr/></w:body></w:document>'
    )
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = None
            try:
                version, job, _ = await admit(env, repo, sessions, archive(parts), "docx")
                _repository, storage, consumer = composed(
                    env, repo, store, sessions, real_counter, (tmp_path / "empty.json").resolve()
                )
                assert await consumer.run_once("empty-word-worker")
                state = rows(env, version)
                assert (
                    state[0] == "failed"
                    and state[2:4] == (None, None)
                    and state[6] == "dead"
                    and state[11] == 0
                )
                with psycopg.connect(env["db"]["owner_url"]) as connection:
                    row = connection.execute(
                        "SELECT processing_error_ref,processing_error_sha256,processing_error_size_bytes FROM knowledge.ingestion_jobs WHERE runtime_job_id=%s",
                        (job,),
                    ).fetchone()
                error = parse_processing(
                    "ProcessingError", await storage.objects.get(*row), limit_bytes=33554432
                )
                assert (
                    error["error_code"] == "empty_document"
                    and error["unit_ids"] == []
                    and error["missing_unit_count"] == 0
                )
            finally:
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())
