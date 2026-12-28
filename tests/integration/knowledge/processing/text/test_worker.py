"""New HTTP v2 upload -> actual worker -> sandbox -> PostgreSQL/MinIO C handoff."""

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import parse_processing
from jobs_worker.knowledge.processing_artifacts import digest
from jobs_worker.knowledge.processing_storage import ProcessingObjects, ProcessingStorage
from jobs_worker.knowledge.text_adapters import UnicodeGraphemes
from jobs_worker.knowledge.text_consumer import TextProcessingConsumer
from jobs_worker.knowledge.text_sandbox import TEXT_CONFIG_SHA256, TextSandbox
from jobs_worker.worker import JobWorker
from platform_common.ingest_sessions import RedisIngestSessionAuthority

from tests.fixtures.docker_context import docker_context
from tests.integration.knowledge.intake.test_uploads import connections
from tests.integration.knowledge.processing.pdf.test_worker import child_configuration
from tests.integration.knowledge.processing.test_authority_and_persistence import (
    admitted,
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
    os.environ.get("C2_TEXT_EVIDENCE_DIR", str(ROOT / "artifacts/evidence/step08c2-text-worker"))
)


@pytest.fixture
def text_env(processing_env):
    env = processing_env
    image = json.loads((EVIDENCE / "image.json").read_text(encoding="utf-8-sig"))["Id"]
    env["profile"].update(
        parser_id="fixed-text-markdown",
        parser_version="1.0",
        parser_config_sha256=TEXT_CONFIG_SHA256,
        image_sha256=image.removeprefix("sha256:"),
    )
    env["text_image"] = image
    return env


def composed(env, repo, store, sessions, counter, journal, *, lease_seconds=30):
    repository = owner(env, repo, sessions, lease_seconds=lease_seconds)
    sandbox = TextSandbox(
        Path(shutil.which("docker")),
        image_id=env["text_image"],
        context=docker_context(),
        journal_path=journal,
    )
    storage = ProcessingStorage(
        repository, ProcessingObjects(store), counter, UnicodeGraphemes(), text_preparation=sandbox
    )
    consumer = TextProcessingConsumer(
        repository,
        storage,
        sandbox,
        profile_bytes=canonical_intake(env["profile"]),
        heartbeat_seconds=1,
    )
    return repository, storage, consumer


def worker(env, consumer=None):
    info = psycopg.conninfo.conninfo_to_dict(env["db"]["app_url"])
    url = f"postgresql+psycopg://{info['user']}:{info['password']}@{info['host']}:{info['port']}/{info['dbname']}"
    return JobWorker(
        url, str(env["t"]), str(env["w"]), worker_id="reused-text-worker", text_processing=consumer
    )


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
        str(ROOT / "tests/fixtures/step08c2/worker_process.py"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=child_env,
    )
    config = child_configuration(env, journal)
    if pause_after_object:
        config["pause_after_object"] = str(pause_after_object)
    return child, asyncio.create_task(child.communicate(json.dumps(config).encode()))


@pytest.mark.parametrize("markdown", [False, True])
def test_real_text_child_main_exact_artifacts_current_grant_and_restart(
    text_env, tmp_path, markdown
):
    env = text_env
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                original = (
                    '\ufeff# Tiếng Việt\r\n\r\n- one\r\n  - two\n\n| a | b |\n|---|---|\n| c | d |\n\n```python\nprint("👩‍💻")\n```\n\n<script>inert</script>\n![remote](https://example.invalid/a)\n'
                    if markdown
                    else "\ufeff  Tiếng Việt\t👩‍💻\r\nsame same\rEND\n"
                ).encode()
                version, job, _ = await admitted(env, repo, sessions, original, markdown=markdown)
                initial = rows(env, version)
                journal = (tmp_path / "worker.json").resolve()
                child, finished = await launch(env, journal)
                async with asyncio.timeout(90):
                    stdout, stderr = await finished
                assert child.returncode == 0, (stdout, stderr)
                state = rows(env, version)
                assert state[0:2] == ("ingesting", "accepted") and state[4:9] == (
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
                manifest = parse_processing(
                    "ParseManifest",
                    await objects.get(
                        snapshot.row["parse_manifest_ref"],
                        snapshot.row["parse_manifest_sha256"],
                        snapshot.row["parse_manifest_size_bytes"],
                    ),
                    limit_bytes=33554432,
                )
                ref = manifest["normalized"]
                normalized = parse_processing(
                    "NormalizedArtifact",
                    await objects.get(ref["key"], ref["sha256"], ref["size_bytes"]),
                    limit_bytes=33554432,
                )
                expected = (
                    original.decode()
                    .removeprefix("\ufeff")
                    .replace("\r\n", "\n")
                    .replace("\r", "\n")
                    if markdown
                    else "  Tiếng Việt\t👩‍💻\nsame same\nEND\n"
                )
                assert normalized["text"] == expected
                assert (
                    normalized["text_sha256"] == digest(expected.encode())
                    and manifest["native"] is None
                )
                assert (
                    normalized["format"] == ("md" if markdown else "txt")
                    and manifest["coverage"]["complete"]
                )
                assert manifest["coverage"]["missing_units"] == []
                with psycopg.connect(env["db"]["app_url"]) as c:
                    c.execute(
                        "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                        (str(env["t"]), str(env["w"])),
                    )
                    chunks = c.execute(
                        "SELECT id,ordinal,content,token_count,metadata FROM knowledge.chunks WHERE document_version_id=%s ORDER BY ordinal",
                        (version,),
                    ).fetchall()
                    assert len(chunks) == len(manifest["chunks"]) == state[11]
                    for row, member in zip(chunks, manifest["chunks"], strict=True):
                        assert (
                            str(row[0]) == member["chunk_id"]
                            and row[1] == member["ordinal"]
                            and row[3] == member["token_count"] <= 384
                        )
                        span = member["locators"][0]
                        assert (
                            row[2] == expected[span["start"] : span["end"]]
                            and row[4]["locators"] == member["locators"]
                        )
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.vector_refs WHERE tenant_id=%s", (env["t"],)
                    ).fetchone() == (0,)
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.chunks WHERE tenant_id=%s", (uuid4(),)
                    ).fetchone() == (0,)
                # Real fresh worker process checks durable pointers and does not re-claim.
                child, finished = await launch(env, journal)
                async with asyncio.timeout(60):
                    stdout, stderr = await finished
                assert child.returncode == 0, (stdout, stderr)
                assert rows(env, version) == state
                (EVIDENCE / ("worker-" + ("md" if markdown else "txt") + ".json")).write_text(
                    json.dumps(
                        {"profile": env["profile"], "manifest": manifest, "normalized": normalized},
                        indent=2,
                        ensure_ascii=False,
                    )
                )
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


def test_real_process_kill_after_immutable_object_write_before_sql_activation(text_env, tmp_path):
    env = text_env
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            journal = (tmp_path / "kill-after-object.json").resolve()
            marker = (tmp_path / "object-written.json").resolve()
            child = finished = None
            try:
                version, _job, _ = await admitted(env, repo, sessions, b"exact durable evidence\n")
                initial = rows(env, version)
                child, finished = await launch(env, journal, pause_after_object=marker)
                async with asyncio.timeout(90):
                    while not marker.exists():
                        assert child.returncode is None
                        await asyncio.sleep(0.05)
                written = json.loads(marker.read_bytes())
                # Verify actual S3 bytes through the app credential, before kill.
                await store.get_verified_object(
                    bucket=store.default_bucket,
                    key=written["key"],
                    expected_sha256=written["sha256"],
                    max_bytes=33554432,
                )
                assert rows(env, version)[2:4] == (None, None) and rows(env, version)[11] == 0
                child.kill()
                await finished
                assert child.returncode != 0
                await asyncio.sleep(6.1)
                child, finished = await launch(env, journal)
                async with asyncio.timeout(90):
                    stdout, stderr = await finished
                assert child.returncode == 0, (stdout, stderr)
                state = rows(env, version)
                assert state[0:2] == ("ingesting", "accepted") and state[6:9] == ("queued", 2, None)
                assert state[11] == 1 and state[9:11] == initial[9:11] and state[2] is not None
                assert not journal.exists()
                child, finished = await launch(env, journal)
                async with asyncio.timeout(60):
                    stdout, stderr = await finished
                assert child.returncode == 0, (stdout, stderr)
                assert rows(env, version) == state
            finally:
                if child and child.returncode is None:
                    child.kill()
                    await finished
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


@pytest.mark.parametrize("fault", ["missing", "disabled", "backend"])
def test_absent_capability_does_not_consume_attempt(text_env, real_counter, tmp_path, fault):
    env = text_env
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            w = None
            try:
                version, _, _ = await admitted(env, repo, sessions)
                repository, _, consumer = composed(
                    env, repo, store, sessions, real_counter, (tmp_path / "worker.json").resolve()
                )
                if fault == "disabled":
                    repository.enabled = False
                if fault == "backend":
                    repository.backend_available = False
                w = worker(env, None if fault == "missing" else consumer)
                assert "ingest" not in w._claimable_job_types()
                assert not await w.process_ingest_once()
                assert rows(env, version)[6:9] == ("queued", 0, None)
                if fault == "missing":
                    await consumer.aclose()
            finally:
                if w:
                    await w.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


def test_invalid_file_durable_failure_and_independent_good_file(text_env, real_counter, tmp_path):
    env = text_env
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            w = None
            try:
                bad, _, _ = await admitted(
                    env, repo, sessions, b"# " + b"a " * 600 + b"\nbody\n", markdown=True
                )
                # admitted() uses a stable idempotency key, so a distinct base keeps receipt identity separate.
                good, _, _ = await admitted(
                    env, repo, sessions, b"good evidence\n", base_slug="good-base"
                )
                _, storage, consumer = composed(
                    env, repo, store, sessions, real_counter, (tmp_path / "worker.json").resolve()
                )
                w = worker(env, consumer)
                assert await w.process_ingest_once() and await w.process_ingest_once()
                assert not await w.process_ingest_once()
                assert (
                    rows(env, bad)[0] == "failed"
                    and rows(env, bad)[6] == "dead"
                    and rows(env, bad)[11] == 0
                )
                assert (
                    rows(env, good)[2] is not None
                    and rows(env, good)[6] == "queued"
                    and rows(env, good)[11] == 1
                )
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    ref = c.execute(
                        "SELECT processing_error_ref,processing_error_sha256,processing_error_size_bytes FROM knowledge.ingestion_jobs WHERE document_version_id=%s",
                        (bad,),
                    ).fetchone()
                error = parse_processing(
                    "ProcessingError", await storage.objects.get(*ref), limit_bytes=33554432
                )
                assert error["error_code"] == "embedding_limit" and "preview" not in json.dumps(
                    error
                )
            finally:
                if w:
                    await w.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


@pytest.mark.parametrize("action", ["cancel", "revoke", "kill"])
def test_actual_busy_text_parser_heartbeat_cancel_revoke_and_restart(
    text_env, real_counter, tmp_path, action
):
    env = text_env
    # Actual markdown/tokenizer work, no slow-parser replacement or sleep inside handler.
    original = ("# Header\n\n" + ("a 👩‍💻 repeated source " * 3000) + "\nEND").encode()
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            journal = (tmp_path / "live.json").resolve()
            child = finished = task = consumer = None
            try:
                version, job, _ = await admitted(env, repo, sessions, original, markdown=True)
                if action == "kill":
                    child, finished = await launch(env, journal)
                    # Host Python/Transformers bootstrap precedes claim and
                    # its parser budget. Use the same startup bound as other
                    # child-main tests; retain the30s live-heartbeat oracle below.
                    async with asyncio.timeout(90):
                        while rows(env, version)[7] == 0:
                            assert child.returncode is None
                            await asyncio.sleep(0.05)
                else:
                    _, _, consumer = composed(
                        env, repo, store, sessions, real_counter, journal, lease_seconds=6
                    )
                    task = asyncio.create_task(consumer.run_once("live-text-worker"))
                first = None
                async with asyncio.timeout(30):
                    while True:
                        if journal.exists():
                            record = json.loads(journal.read_bytes())
                            if record["created"]:
                                with psycopg.connect(env["db"]["owner_url"]) as c:
                                    deadline = c.execute(
                                        "SELECT leased_until FROM runtime.jobs WHERE id=%s", (job,)
                                    ).fetchone()[0]
                                if first is None:
                                    first = deadline
                                if deadline > first:
                                    break
                        assert task is None or not task.done()
                        assert child is None or child.returncode is None
                        await asyncio.sleep(0.05)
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
                    child.kill()
                    await finished
                    assert child.returncode != 0 and journal.exists()
                    recovery = TextSandbox(
                        Path(shutil.which("docker")),
                        image_id=env["text_image"],
                        context=docker_context(),
                        journal_path=journal,
                    )
                    await recovery.reconcile()
                    await recovery.aclose()
                assert rows(env, version)[2:4] == (None, None) and rows(env, version)[11] == 0
                if action == "kill":
                    await asyncio.sleep(6.1)
                    child, finished = await launch(env, journal)
                    async with asyncio.timeout(90):
                        stdout, stderr = await finished
                    assert child.returncode == 0, (stdout, stderr)
                    state = rows(env, version)
                    assert state[7] == 2 and state[6] == "queued"
                    assert state[2] is not None and state[11] > 0 and state[0] == "ingesting"
                assert not journal.exists()
            finally:
                if task:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                if child and child.returncode is None:
                    child.kill()
                    await finished
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())
