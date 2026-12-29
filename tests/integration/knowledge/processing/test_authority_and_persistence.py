"""Actual HTTP admission + Redis + app-role PostgreSQL + MinIO.

Scope: authority and persistence. Pure text/tokenizer preparation in this fixture
is NOT evidence of a qualified parser container or production worker wiring.
The fixture profile uses an actual local image ID solely as a binding identity;
it is never represented as a qualified TXT/MD execution profile.
"""

import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
import redis
from agent_contracts.knowledge_intake import canonical_intake
from control_api.modules.identity.repositories.session_repository import RedisRevocationStore
from control_api.modules.identity.services.session_service import session_manager
from control_api.modules.knowledge.models.processing import ProcessingAdmission
from jobs_worker.knowledge.chunking import ChunkOptions, plan_chunks
from jobs_worker.knowledge.markdown_adapter import analyze_markdown
from jobs_worker.knowledge.processing_artifacts import (
    ProcessingIntegrityError,
    build_artifacts,
    digest,
)
from jobs_worker.knowledge.processing_repository import ProcessingRepository
from jobs_worker.knowledge.processing_storage import (
    ProcessingCommitUnconfirmed,
    ProcessingObjects,
    ProcessingStorage,
)
from jobs_worker.knowledge.text_adapters import TOKENIZER_ASSETS, LocalE5Tokenizer, UnicodeGraphemes
from jobs_worker.knowledge.text_core import decode_text
from jobs_worker.leases import LostJobLeaseError
from platform_common.e5_identity import EMBEDDING_MODEL, EMBEDDING_REVISION
from platform_common.ingest_authority import (
    IngestAuthorityDenied,
    IngestGrantCipher,
    SessionAuthorityUnavailable,
    SessionBinding,
)
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from sqlalchemy.exc import OperationalError
from test_postgres_fixture import docker, verify_owned

from tests.integration.knowledge.indexing.test_object_vector_durability import owned_service
from tests.integration.knowledge.intake.test_uploads import (
    app,
    connections,
    create,
    headers,
    send,
    settings,
)
from tests.integration.knowledge.intake.test_uploads import environment as intake_environment
from tests.integration.knowledge.intake.test_uploads import minio as intake_minio

# Pytest discovers fixtures using these exported names.
environment = intake_environment
minio = intake_minio

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize("pending", [False, True])
def test_retry_successor_keeps_initial_receipt_and_replays_intent(
    processing_env, real_counter, pending
):
    env = processing_env
    with connections(env) as (repo, _objects, store, engine):
        repo.track_writes = True

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, original = await admitted(env, repo, sessions)
                processing = owner(env, repo, sessions)
                storage = ProcessingStorage(
                    processing, ProcessingObjects(store), real_counter, UnicodeGraphemes()
                )
                lease = await processing.claim(job, "initial")
                assert lease
                await storage.fail(lease, "backend_unavailable")
                if pending:
                    with psycopg.connect(env["db"]["owner_url"]) as connection:
                        connection.execute(
                            """UPDATE runtime.jobs SET knowledge_write_token=%s,knowledge_write_epoch=0,
                            knowledge_write_ref='pending-fixture',knowledge_write_sha256=%s,knowledge_write_size_bytes=1 WHERE id=%s""",
                            (uuid4(), "a" * 64, job),
                        )
                prefix = f"/v1/workspaces/{env['w']}/knowledge"
                path = f"{prefix}/document-versions/{version}"
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    auth = headers(env)
                    receipt = await client.get(path + "/receipt", headers=auth)
                    before = receipt.json()
                    doc = await client.get(
                        f"{prefix}/documents/{before['document_id']}", headers=auth
                    )
                    intent = {
                        **auth,
                        "If-Match": doc.headers["etag"],
                        "Idempotency-Key": "same-retry-intent-001",
                    }
                    response = await client.post(
                        path + "/ingest", json={"reason": "retry_failed"}, headers=intent
                    )
                    if pending:
                        assert response.status_code == 409, response.text
                        assert response.json()["detail"]["code"] == "unsafe_retry"
                        assert (await client.get(path + "/receipt", headers=auth)).json() == before
                        return
                    assert response.status_code == 202, response.text
                    replay = await client.post(
                        path + "/ingest", json={"reason": "retry_failed"}, headers=intent
                    )
                    assert replay.json() == response.json()
                    conflict = await client.post(
                        path + "/ingest", json={"reason": "reauthorize_expired"}, headers=intent
                    )
                    assert conflict.status_code == 409
                    assert conflict.json()["detail"]["code"] == "idempotency_hash_conflict"
                    assert (await client.get(path + "/receipt", headers=auth)).json() == before
                    assert response.json()["ingestion_job_id"] != before["ingestion_job_id"]
                with psycopg.connect(env["db"]["owner_url"]) as connection:
                    successor = connection.execute(
                        "SELECT runtime_job_id FROM knowledge.ingestion_jobs WHERE id=%s",
                        (response.json()["ingestion_job_id"],),
                    ).fetchone()[0]
                next_lease = await processing.claim(successor, "successor")
                assert next_lease and await storage.read_original(next_lease) == original
                with pytest.raises((LostJobLeaseError, IngestAuthorityDenied)):
                    await processing.barrier(lease)
                parsed = decode_text(original)
                artifacts = build_artifacts(
                    await processing.barrier(next_lease),
                    next_lease,
                    parsed,
                    plan_chunks(parsed, real_counter, UnicodeGraphemes(), ChunkOptions(384, 48)),
                )
                await storage.activate(next_lease, artifacts.normalized, artifacts.manifest)
                index_stage = owner(env, repo, sessions, index_stage=True)
                index_lease = await index_stage.claim(successor, "index-successor")
                assert index_lease and index_lease.lease_token != next_lease.lease_token
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    document_path = f"{prefix}/documents/{before['document_id']}"
                    control = await client.get(document_path, headers=auth)
                    deleted = await client.delete(
                        document_path, headers={**auth, "If-Match": control.headers["etag"]}
                    )
                    assert deleted.status_code == 200, deleted.text
                with pytest.raises((LostJobLeaseError, IngestAuthorityDenied)):
                    await index_stage.barrier(index_lease)
                with psycopg.connect(env["db"]["owner_url"]) as connection:
                    stopped = connection.execute(
                        "SELECT status,closed_reason,lease_token FROM runtime.jobs WHERE id=%s",
                        (successor,),
                    ).fetchone()
                    assert stopped == ("dead", "outcome_unknown", None)
            finally:
                await sessions.aclose()
                await store.aclose()
                await engine.dispose()

        asyncio.run(scenario())


@pytest.fixture(scope="module")
def real_counter():
    return LocalE5Tokenizer(ROOT / "artifacts/step08c2-assets" / EMBEDDING_REVISION)


@pytest.fixture(scope="module")
def redis_resource():
    # Missing Docker is a failure here, not a skipped security claim.
    docker("info")
    with owned_service(
        "redis:7.2-alpine", 6379, "/data", ("redis-server", "--save", "", "--appendonly", "no")
    ) as resource:
        ports = json.loads(
            docker(
                "inspect", "--format", "{{json .NetworkSettings.Ports}}", resource["container_id"]
            )
        )
        binding = ports["6379/tcp"][0]
        assert binding["HostIp"] == "127.0.0.1"
        url = f"redis://127.0.0.1:{binding['HostPort']}/0"
        client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=1)
        deadline = time.monotonic() + 15
        while True:
            try:
                assert client.ping()
                break
            except redis.RedisError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        yield url, client, resource
        client.close()


@pytest.fixture
def processing_env(environment, redis_resource, monkeypatch):
    env = environment
    _initial_url, _initial_client, resource = redis_resource
    # Docker may assign a new ephemeral host port after fixture restart.
    ports = json.loads(
        docker("inspect", "--format", "{{json .NetworkSettings.Ports}}", resource["container_id"])
    )
    binding = ports["6379/tcp"][0]
    assert binding["HostIp"] == "127.0.0.1"
    url = f"redis://127.0.0.1:{binding['HostPort']}/0"
    client = redis.Redis.from_url(url, decode_responses=True, socket_timeout=1)
    store = RedisRevocationStore(redis_url=url)
    monkeypatch.setattr(session_manager, "denylist", store)
    monkeypatch.setattr(settings, "knowledge_text_processing_enabled", True)
    env["sessions"] = {
        role: session_manager.create_session(str(user), settings.oidc_issuer, str(user))
        for role, user in env["users"].items()
    }
    env["tokens"] = {role: pair[1] for role, pair in env["sessions"].items()}
    # Actual observed image bytes, not a placeholder digest; never executed here.
    image = docker("image", "inspect", "--format", "{{.Id}}", "postgres:16-alpine").removeprefix(
        "sha256:"
    )
    profile = {
        "parser_id": "authority-persistence-fixture",
        "parser_version": "1.0",
        "parser_config_sha256": digest(b"fixture parsing configuration"),
        "image_sha256": image,
        "normalization_revision": "nfc-lf-v1",
        "chunker_revision": "c2-structure-grapheme-v1",
        "chunker_config_sha256": digest(canonical_intake({"target": 384, "overlap": 48})),
        "embedding_model": EMBEDDING_MODEL,
        "embedding_revision": EMBEDDING_REVISION,
        "tokenizer_sha256": TOKENIZER_ASSETS["tokenizer.json"][1],
        "ocr": None,
        "tokenizer_assets": {name: value[1] for name, value in TOKENIZER_ASSETS.items()},
        "dependencies": {
            "markdown-it-py": "4.2.0",
            "regex": "2026.9.29",
            "tokenizers": "0.23.3",
            "transformers": "5.25.0",
        },
        "unicode_data_version": unicodedata.unidata_version,
        "passage_prefix": "passage: ",
        "target_tokens": 384,
        "overlap_tokens": 48,
        "hard_cap_tokens": 512,
        "max_passage_bytes": 32768,
    }
    cipher = IngestGrantCipher(
        ScopedRuntimeKeyResolver(
            {
                (
                    "knowledge-processing",
                    env["t"],
                    env["w"],
                    "knowledge_parse_chunk",
                    "fixture-key-ref",
                ): secrets.token_bytes(32)
            }
        )
    )
    env.update(
        redis_url=url, redis_client=client, redis_resource=resource, profile=profile, cipher=cipher
    )
    yield env
    store._client.close()
    client.close()


def bind(env):
    data = env["sessions"]["owner"][0]
    return SessionBinding(
        data.session_id, UUID(data.user_id), data.issuer, data.subject, data.rotation_version
    )


def rows(env, version):
    with psycopg.connect(env["db"]["owner_url"]) as c:
        return c.execute(
            """SELECT v.status,v.receipt_phase,v.parse_manifest_ref,v.normalized_ref,
          i.status,i.finished_at,j.status,j.attempt,j.lease_token,j.ingest_authority_ciphertext,j.ingest_authority_expires_at,
          (SELECT count(*) FROM knowledge.chunks WHERE document_version_id=v.id)
          FROM knowledge.document_versions v JOIN knowledge.ingestion_jobs i ON i.id=v.initial_ingestion_job_id
          JOIN runtime.jobs j ON j.id=i.runtime_job_id WHERE v.id=%s""",
            (version,),
        ).fetchone()


async def admitted(
    env,
    repo,
    sessions,
    data=b"Chinh sach nghi phep\r\n\tGi\xe1\xbb\xaf nguy\xc3\xaan kho\xe1\xba\xa3ng tr\xe1\xba\xafng.\n",
    markdown=False,
    base_slug="fixture-base",
):
    repo.processing = ProcessingAdmission(
        canonical_intake(env["profile"]), "fixture-key-ref", env["cipher"], sessions
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        base = await create(client, env, slug=base_slug)
        path = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents"
        meta = None
        if markdown:
            meta = {
                "title": "Synthetic",
                "filename": "fixture.md",
                "declared_mime": "text/markdown",
                "size_bytes": len(data),
                "checksum_sha256": digest(data),
            }
        response = await send(client, env, path, data, meta=meta)
        assert response.status_code == 202, response.text
        receipt = response.json()
        version = UUID(receipt["document_version_id"])
        with psycopg.connect(env["db"]["owner_url"]) as c:
            job = c.execute(
                "SELECT runtime_job_id FROM knowledge.ingestion_jobs WHERE document_version_id=%s",
                (version,),
            ).fetchone()[0]
        replay = await send(client, env, path, data, meta=meta)
        assert replay.status_code == 202 and replay.json() == receipt
        return version, job, data


def owner(env, repo, sessions, **kwargs):
    return ProcessingRepository(
        repo.factory,
        tenant_id=env["t"],
        workspace_id=env["w"],
        cipher=env["cipher"],
        sessions=sessions,
        profile_sha256=digest(canonical_intake(env["profile"])),
        enabled=True,
        backend_available=True,
        **kwargs,
    )


def test_new_v2_http_grant_replay_and_real_storage_stage_handoff(processing_env, real_counter):
    env = processing_env
    with connections(env) as (repo, _objects, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, data = await admitted(env, repo, sessions)
                original_receipt_state = rows(env, version)
                assert original_receipt_state[2:4] == (None, None)
                processing = owner(env, repo, sessions)
                storage = ProcessingStorage(
                    processing, ProcessingObjects(store), real_counter, UnicodeGraphemes()
                )
                lease = await processing.claim(job, "worker-one")
                assert lease is not None and lease.run_id is None and lease.attempt == 1
                assert await storage.read_original(lease) == data
                document = decode_text(data)
                planned = plan_chunks(
                    document, real_counter, UnicodeGraphemes(), ChunkOptions(384, 48)
                )
                artifacts = build_artifacts(
                    await processing.barrier(lease), lease, document, planned
                )
                await storage.activate(lease, artifacts.normalized, artifacts.manifest)
                state = rows(env, version)
                assert (state[0], state[1], state[4], state[5], state[6], state[7], state[8]) == (
                    "ingesting",
                    "accepted",
                    "running",
                    None,
                    "queued",
                    1,
                    None,
                )
                assert state[9:11] == original_receipt_state[9:11]  # no new grant/expiry
                assert state[11] == len(artifacts.chunks)
                assert await processing.claim(job, "worker-two") is None  # C stage cannot loop
                assert await processing.reclaim(job) is False  # C cannot recover a D-stage job
                with pytest.raises(LostJobLeaseError):
                    await processing.heartbeat(lease)
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    saved = c.execute(
                        "SELECT id,ordinal,content,token_count,metadata FROM knowledge.chunks WHERE document_version_id=%s ORDER BY ordinal",
                        (version,),
                    ).fetchall()
                    assert [(str(r[0]), r[1], r[2], r[3], r[4]) for r in saved] == [
                        (str(x.id), x.ordinal, x.content, x.token_count, x.metadata)
                        for x in artifacts.chunks
                    ]
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.vector_refs WHERE chunk_id=ANY(%s)",
                        ([x.id for x in artifacts.chunks],),
                    ).fetchone() == (0,)
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


@pytest.mark.parametrize(
    "fault",
    [
        "session",
        "rotation",
        "idle",
        "user_revoked",
        "corrupt",
        "membership",
        "write",
        "tombstone",
        "epoch",
        "workspace",
        "tenant",
    ],
)
def test_current_authority_denial_at_barrier_preserves_receipt_and_no_chunks(
    processing_env, real_counter, fault
):
    env = processing_env
    with connections(env) as (repo, _objects, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, _data = await admitted(env, repo, sessions)
                processing = owner(env, repo, sessions)
                lease = await processing.claim(job, "worker")
                assert lease is not None
                parent = bind(env)
                client = env["redis_client"]
                raw = json.loads(client.get(f"auth:session:{parent.session_id}"))
                if fault == "session":
                    client.set(f"revocation:session:{parent.session_id}", int(time.time()) + 900)
                elif fault == "user_revoked":
                    client.set(f"revocation:user:{parent.user_id}", int(time.time()) + 1)
                elif fault in ("rotation", "idle", "corrupt"):
                    if fault == "rotation":
                        raw["rotation_version"] += 1
                    if fault == "idle":
                        raw["idle_expires_at"] = int(time.time())
                    client.set(
                        f"auth:session:{parent.session_id}",
                        "broken" if fault == "corrupt" else json.dumps(raw),
                    )
                else:
                    with psycopg.connect(env["db"]["owner_url"]) as c:
                        if fault == "membership":
                            c.execute(
                                "UPDATE iam.memberships SET status='revoked' WHERE tenant_id=%s AND workspace_id=%s AND user_id=%s",
                                (env["t"], env["w"], parent.user_id),
                            )
                        elif fault == "write":
                            c.execute(
                                "DELETE FROM knowledge.base_grants WHERE tenant_id=%s AND workspace_id=%s AND permission='write'",
                                (env["t"], env["w"]),
                            )
                        elif fault == "tombstone":
                            c.execute(
                                "UPDATE knowledge.documents SET deleted_at=clock_timestamp(),deletion_epoch=deletion_epoch+1 WHERE id=(SELECT document_id FROM knowledge.document_versions WHERE id=%s)",
                                (version,),
                            )
                        elif fault == "epoch":
                            c.execute(
                                "UPDATE knowledge.documents SET deletion_epoch=deletion_epoch+1 WHERE id=(SELECT document_id FROM knowledge.document_versions WHERE id=%s)",
                                (version,),
                            )
                        elif fault == "workspace":
                            c.execute(
                                "UPDATE iam.workspaces SET status='archived' WHERE id=%s",
                                (env["w"],),
                            )
                        elif fault == "tenant":
                            c.execute(
                                "UPDATE iam.tenants SET status='suspended' WHERE id=%s", (env["t"],)
                            )
                storage = ProcessingStorage(
                    processing, ProcessingObjects(store), real_counter, UnicodeGraphemes()
                )
                with pytest.raises(IngestAuthorityDenied):
                    await storage.read_original(lease)
                with pytest.raises(IngestAuthorityDenied):
                    await processing.heartbeat(lease)
                assert rows(env, version)[1] == "accepted" and rows(env, version)[11] == 0
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_competing_workers_reclaim_reused_id_all_old_mutations_denied(processing_env, real_counter):
    env = processing_env
    with connections(env) as (repo, _objects, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, data = await admitted(env, repo, sessions)
                processing = owner(env, repo, sessions, lease_seconds=0.4)
                claims = await asyncio.gather(
                    processing.claim(job, "same-worker"), processing.claim(job, "same-worker")
                )
                assert sum(c is not None for c in claims) == 1
                stale = next(c for c in claims if c is not None)
                document = decode_text(data)
                artifacts = build_artifacts(
                    await processing.inspect(job),
                    stale,
                    document,
                    plan_chunks(document, real_counter, UnicodeGraphemes(), ChunkOptions(384, 48)),
                )
                await asyncio.sleep(0.5)
                assert await processing.reclaim(job)
                current = await processing.claim(job, "same-worker")
                assert (
                    current is not None
                    and current.attempt == 2
                    and current.lease_token != stale.lease_token
                )
                storage = ProcessingStorage(
                    processing, ProcessingObjects(store), real_counter, UnicodeGraphemes()
                )
                for action in (
                    lambda: processing.heartbeat(stale),
                    lambda: processing.retry(stale),
                    lambda: storage.fail(stale, "parser_limit"),
                    lambda: storage.activate(stale, artifacts.normalized, artifacts.manifest),
                ):
                    with pytest.raises(LostJobLeaseError):
                        await action()
                assert rows(env, version)[11] == 0
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["flag_off", "no_backend", "wrong_profile", "legacy"])
def test_ineligible_jobs_do_not_consume_attempts(processing_env, mode):
    env = processing_env
    with connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, _ = await admitted(env, repo, sessions)
                processing = owner(env, repo, sessions)
                if mode == "flag_off":
                    processing.enabled = False
                elif mode == "no_backend":
                    processing.backend_available = False
                elif mode == "wrong_profile":
                    processing.profile_sha256 = digest(b"another reviewed profile")
                else:
                    repo.processing = None
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        base = await create(client, env, slug="legacy-base")
                        response = await send(
                            client,
                            env,
                            f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents",
                            key="legacy-key-00000001",
                        )
                        assert response.status_code == 202, response.text
                        version = UUID(response.json()["document_version_id"])
                        with psycopg.connect(env["db"]["owner_url"]) as c:
                            job = c.execute(
                                "SELECT runtime_job_id FROM knowledge.ingestion_jobs WHERE document_version_id=%s",
                                (version,),
                            ).fetchone()[0]
                    with pytest.raises(IngestAuthorityDenied):
                        await processing.claim(job, "worker")
                    assert rows(env, version)[9] is None
                    return
                assert await processing.claim(job, "worker") is None
                assert rows(env, version)[6:9] == ("queued", 0, None)
            finally:
                assert rows(env, version)[7] == 0
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


@pytest.mark.parametrize(
    "fault",
    [
        "same_count_wrong_member",
        "normalized_text",
        "revoked_before_activation",
        "sql_rollback",
        "lost_ack",
        "markdown",
    ],
)
def test_artifact_validation_rollback_and_exact_commit_recovery(
    processing_env, real_counter, monkeypatch, fault
):
    env = processing_env
    with connections(env) as (repo, _objects, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                markdown = fault == "markdown"
                text_data = (
                    "# Ch\u00ednh s\u00e1ch\n\n| Lo\u1ea1i | Ng\u00e0y |\n| --- | --- |\n| Ph\u00e9p | 12 |\n\n```txt\n[link](https://invalid.example)\n```\n".encode()
                    if markdown
                    else b"  Keep spaces\tand source.\r\nSecond line.\n"
                )
                version, job, data = await admitted(env, repo, sessions, text_data, markdown)
                processing = owner(env, repo, sessions)
                storage = ProcessingStorage(
                    processing, ProcessingObjects(store), real_counter, UnicodeGraphemes()
                )
                lease = await processing.claim(job, "worker")
                document = decode_text(data)
                if markdown:
                    document = analyze_markdown(document)
                artifacts = build_artifacts(
                    await processing.barrier(lease),
                    lease,
                    document,
                    plan_chunks(document, real_counter, UnicodeGraphemes(), ChunkOptions(384, 48)),
                )
                normal, manifest = artifacts.normalized, artifacts.manifest
                if fault == "same_count_wrong_member":
                    wrong = json.loads(manifest)
                    wrong["chunks"][0]["content_hash"] = digest(b"different content")
                    wrong["chunk_membership_sha256"] = digest(canonical_intake(wrong["chunks"]))
                    with pytest.raises(ProcessingIntegrityError):
                        await storage.activate(lease, normal, canonical_intake(wrong))
                elif fault == "normalized_text":
                    wrong = json.loads(normal)
                    wrong["text"] = wrong["text"].replace("Keep", "Fake")
                    wrong["text_sha256"] = digest(wrong["text"].encode())
                    with pytest.raises(ProcessingIntegrityError):
                        await storage.activate(lease, canonical_intake(wrong), manifest)
                elif fault == "revoked_before_activation":
                    original = storage.objects.put

                    async def revoke_after_staging(key, data):
                        await original(key, data)
                        parent = bind(env)
                        env["redis_client"].set(
                            f"revocation:session:{parent.session_id}", int(time.time()) + 900
                        )

                    monkeypatch.setattr(storage.objects, "put", revoke_after_staging)
                    with pytest.raises(IngestAuthorityDenied):
                        await storage.activate(lease, normal, manifest)
                elif fault == "sql_rollback":
                    with psycopg.connect(env["db"]["owner_url"]) as c:
                        c.execute(
                            "ALTER TABLE knowledge.document_versions ADD CONSTRAINT fixture_activation_fault CHECK(parse_manifest_ref IS NULL)"
                        )
                    with pytest.raises(ProcessingCommitUnconfirmed):
                        await storage.activate(lease, normal, manifest)
                else:
                    if fault == "lost_ack":
                        original = storage._activate_sql

                        async def lose_ack(*args):
                            await original(*args)
                            raise OperationalError("fixture lost commit ACK", None, None)

                        monkeypatch.setattr(storage, "_activate_sql", lose_ack)
                    await storage.activate(lease, normal, manifest)
                    assert await storage.confirm_activation(lease, artifacts)
                    assert rows(env, version)[11] == len(artifacts.chunks)
                    # A fresh OS process reads canonical SQL, not the Python objects.
                    child_env = {
                        **os.environ,
                        "C2_FIXTURE_DSN": env["db"]["app_url"],
                        "C2_FIXTURE_T": str(env["t"]),
                        "C2_FIXTURE_W": str(env["w"]),
                        "C2_FIXTURE_V": str(version),
                    }
                    script = """import os,json,psycopg
with psycopg.connect(os.environ['C2_FIXTURE_DSN']) as c:
 c.execute(\"SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)\",(os.environ['C2_FIXTURE_T'],os.environ['C2_FIXTURE_W']))
 r=c.execute('SELECT parse_manifest_sha256,normalized_artifact_sha256,(SELECT count(*) FROM knowledge.chunks WHERE document_version_id=v.id) FROM knowledge.document_versions v WHERE id=%s',(os.environ['C2_FIXTURE_V'],)).fetchone()
 print(json.dumps(r))
"""
                    result = await asyncio.to_thread(
                        subprocess.run,
                        [sys.executable, "-c", script],
                        env=child_env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    assert result.returncode == 0, "fresh fixture reader failed"
                    assert json.loads(result.stdout) == [
                        digest(manifest),
                        digest(normal),
                        len(artifacts.chunks),
                    ]
                    return
                state = rows(env, version)
                assert state[2:4] == (None, None) and state[11] == 0
                assert state[1] == "accepted" and state[6] == "leased"
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_safe_failure_is_durable_after_revocation_without_receipt_changes(
    processing_env, real_counter
):
    env = processing_env
    with connections(env) as (repo, _objects, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, _ = await admitted(env, repo, sessions)
                processing = owner(env, repo, sessions)
                lease = await processing.claim(job, "worker")
                original = rows(env, version)
                parent = bind(env)
                env["redis_client"].set(
                    f"revocation:session:{parent.session_id}", int(time.time()) + 900
                )
                storage = ProcessingStorage(
                    processing, ProcessingObjects(store), real_counter, UnicodeGraphemes()
                )
                await storage.fail(lease, "authority_denied")
                state = rows(env, version)
                assert (state[0], state[1], state[4], state[6], state[11]) == (
                    "failed",
                    "accepted",
                    "failed",
                    "dead",
                    0,
                )
                assert state[9:11] == original[9:11]
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    ref = c.execute(
                        "SELECT processing_error_ref,processing_error_sha256,processing_error_size_bytes,error_code FROM knowledge.ingestion_jobs WHERE runtime_job_id=%s",
                        (job,),
                    ).fetchone()
                raw = await storage.objects.get(ref[0], ref[1], ref[2])
                assert ref[3] == "authority_denied"
                assert parent.session_id.encode() not in raw and b"Keep spaces" not in raw
                assert json.loads(raw)["attempt"] == 1
                with pytest.raises(LostJobLeaseError):
                    await storage.fail(lease, "authority_denied")
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_atomic_admission_rollback_has_no_executable_job(processing_env):
    env = processing_env
    with connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                repo.processing = ProcessingAdmission(
                    canonical_intake(env["profile"]), "fixture-key-ref", env["cipher"], sessions
                )
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    c.execute(
                        "ALTER TABLE knowledge.document_versions ADD CONSTRAINT fixture_admission_fault CHECK(receipt_phase<>'accepted')"
                    )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    base = await create(client, env)
                    result = await send(
                        client,
                        env,
                        f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents",
                    )
                    assert result.status_code == 503, result.text
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    assert c.execute(
                        "SELECT count(*) FROM runtime.jobs WHERE tenant_id=%s", (env["t"],)
                    ).fetchone() == (0,)
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.ingestion_jobs WHERE tenant_id=%s",
                        (env["t"],),
                    ).fetchone() == (0,)
                    assert c.execute(
                        "SELECT receipt_phase FROM knowledge.document_versions WHERE tenant_id=%s",
                        (env["t"],),
                    ).fetchone() == ("reserved",)
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


@pytest.mark.parametrize(
    "mutation", ["profile", "grant", "unset_grant", "partial_pointer", "source"]
)
def test_app_role_cannot_rewrite_profile_grant_or_unfenced_pointer(processing_env, mutation):
    env = processing_env
    with connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, _ = await admitted(env, repo, sessions)
                with psycopg.connect(env["db"]["app_url"]) as c:
                    c.execute(
                        "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                        (str(env["t"]), str(env["w"])),
                    )
                    sql, params = {
                        "profile": (
                            "UPDATE knowledge.document_versions SET processing_profile_sha256=%s WHERE id=%s",
                            ("a" * 64, version),
                        ),
                        "grant": (
                            "UPDATE runtime.jobs SET ingest_authority_ciphertext=%s WHERE id=%s",
                            (b"z" * 40, job),
                        ),
                        "unset_grant": (
                            "UPDATE runtime.jobs SET ingest_authority_ciphertext=NULL,ingest_authority_key_id=NULL,ingest_authority_issued_at=NULL,ingest_authority_expires_at=NULL,ingest_payload_sha256=NULL,ingest_payload_size_bytes=NULL WHERE id=%s",
                            (job,),
                        ),
                        "partial_pointer": (
                            "UPDATE knowledge.document_versions SET parse_manifest_ref='unfenced' WHERE id=%s",
                            (version,),
                        ),
                        "source": (
                            "UPDATE knowledge.document_versions SET checksum_sha256=%s WHERE id=%s",
                            ("a" * 64, version),
                        ),
                    }[mutation]
                    expected_error = (
                        psycopg.errors.RaiseException
                        if mutation == "source"
                        else psycopg.errors.CheckViolation
                    )
                    with pytest.raises(expected_error), c.transaction():
                        c.execute(sql, params)
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.document_versions WHERE tenant_id=%s",
                        (env["foreign_t"],),
                    ).fetchone() == (0,)
                    assert c.execute(
                        "SELECT rolbypassrls,rolsuper FROM pg_roles WHERE rolname=current_user"
                    ).fetchone() == (False, False)
                    assert c.execute(
                        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='knowledge' AND c.relname IN ('document_versions','chunks','ingestion_jobs') AND c.relrowsecurity AND c.relforcerowsecurity"
                    ).fetchone() == (3,)
                assert rows(env, version)[6:9] == ("queued", 0, None)
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_expired_lease_and_observed_revocation_recovery_closes_without_success(processing_env):
    env = processing_env
    with connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, _ = await admitted(env, repo, sessions)
                processing = owner(env, repo, sessions, lease_seconds=0.2)
                assert await processing.claim(job, "worker") is not None
                parent = bind(env)
                env["redis_client"].set(
                    f"revocation:session:{parent.session_id}", int(time.time()) + 900
                )
                await asyncio.sleep(0.3)
                assert await processing.reclaim(job)
                assert (rows(env, version)[4], rows(env, version)[6], rows(env, version)[11]) == (
                    "failed",
                    "dead",
                    0,
                )
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "bad_json",
        "duplicate",
        "absolute",
        "idle",
        "rotation",
        "issuer",
        "subject",
        "user",
        "session",
        "created_future",
        "created_bool",
        "rotation_bool",
        "revoked_corrupt",
        "cutoff_corrupt",
    ],
)
def test_read_only_redis_parent_verifier_rejects_invalid_authoritative_state(redis_resource, fault):
    url, client, _resource = redis_resource
    user = uuid4()
    session_id = uuid4().hex
    now = int(time.time())
    binding = SessionBinding(session_id, user, "issuer", "subject", 1)
    raw = {
        "session_id": session_id,
        "user_id": str(user),
        "issuer": "issuer",
        "subject": "subject",
        "rotation_version": 1,
        "created_at": now - 1,
        "idle_expires_at": now + 300,
        "absolute_expires_at": now + 600,
    }
    if fault in ("absolute", "idle"):
        raw[fault + "_expires_at"] = now
    elif fault == "rotation":
        raw["rotation_version"] = 2
    elif fault in ("issuer", "subject", "user", "session"):
        raw[{"user": "user_id", "session": "session_id"}.get(fault, fault)] = "wrong"
    elif fault == "created_future":
        raw["created_at"] = now + 30
    elif fault == "created_bool":
        raw["created_at"] = True
    elif fault == "rotation_bool":
        raw["rotation_version"] = True
    elif fault == "revoked_corrupt":
        client.set(f"revocation:session:{session_id}", "corrupt")
    elif fault == "cutoff_corrupt":
        client.set(f"revocation:user:{user}", "corrupt")
    if fault != "missing":
        client.set(
            f"auth:session:{session_id}",
            "invalid"
            if fault == "bad_json"
            else json.dumps(raw)[:-1] + ',"rotation_version":1}'
            if fault == "duplicate"
            else json.dumps(raw),
        )

    async def scenario():
        verifier = RedisIngestSessionAuthority(url)
        try:
            with pytest.raises(IngestAuthorityDenied):
                await verifier.verify(binding)
        finally:
            await verifier.aclose()

    asyncio.run(scenario())


def test_real_redis_outage_fails_closed_and_no_job_is_consumed(processing_env):
    env = processing_env
    resource = env["redis_resource"]
    with connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, _ = await admitted(env, repo, sessions)
                processing = owner(env, repo, sessions)
                verify_owned(resource)
                docker("stop", resource["container_id"])
                try:
                    with pytest.raises(SessionAuthorityUnavailable):
                        await processing.claim(job, "worker")
                    assert rows(env, version)[6:9] == ("queued", 0, None)
                finally:
                    verify_owned(resource)
                    docker("start", resource["container_id"])
                    ports = json.loads(
                        docker(
                            "inspect",
                            "--format",
                            "{{json .NetworkSettings.Ports}}",
                            resource["container_id"],
                        )
                    )
                    binding = ports["6379/tcp"][0]
                    assert binding["HostIp"] == "127.0.0.1"
                    recovered = redis.Redis(
                        host="127.0.0.1", port=int(binding["HostPort"]), socket_timeout=1
                    )
                    try:
                        for _ in range(50):
                            try:
                                if recovered.ping():
                                    break
                            except redis.RedisError:
                                await asyncio.sleep(0.1)
                        else:
                            pytest.fail("owned Redis fixture did not restart")
                    finally:
                        recovered.close()
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_production_dependency_composition_and_flag_rollback_preserve_v2_receipt(
    processing_env, monkeypatch
):
    from control_api.modules.knowledge.api import dependencies

    env = processing_env
    with connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            admission = ProcessingAdmission(
                canonical_intake(env["profile"]), "fixture-key-ref", env["cipher"], sessions
            )
            previous = app.dependency_overrides.pop(dependencies.get_repository)
            monkeypatch.setattr(dependencies, "AsyncSessionLocal", repo.factory)
            app.state.knowledge_processing_admission = admission
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    base = await create(client, env)
                    path = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents"
                    result = await send(client, env, path)
                    assert result.status_code == 202, result.text
                    version = UUID(result.json()["document_version_id"])
                    grant = rows(env, version)[9:11]
                    assert grant[0] is not None
                    monkeypatch.setattr(settings, "knowledge_text_processing_enabled", False)
                    replay = await send(client, env, path)
                    assert replay.status_code == 202 and replay.json() == result.json()
                    assert rows(env, version)[9:11] == grant
                    legacy = await send(client, env, path, key="flag-rollback-key-0001")
                    assert legacy.status_code == 202
                    assert rows(env, UUID(legacy.json()["document_version_id"]))[9] is None
                    monkeypatch.setattr(settings, "knowledge_text_processing_enabled", True)
                    del app.state.knowledge_processing_admission
                    denied = await send(client, env, path, key="missing-config-key-0001")
                    assert denied.status_code == 503
            finally:
                if hasattr(app.state, "knowledge_processing_admission"):
                    del app.state.knowledge_processing_admission
                app.dependency_overrides[dependencies.get_repository] = previous
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())
