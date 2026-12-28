"""Additional current-fence, NULL-backlog and pooled-RLS negative checks."""

import asyncio
import threading
import time
from dataclasses import replace
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from agent_contracts.knowledge_intake import canonical_intake
from control_api.modules.knowledge.models.contracts import Actor
from control_api.modules.knowledge.models.processing import ProcessingAdmission
from jobs_worker.worker import JobExecutionError, JobWorker
from platform_common.ingest_authority import IngestAuthorityDenied
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from sqlalchemy import URL, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.knowledge.processing import test_authority_and_persistence as support

environment = support.environment
minio = support.minio
redis_resource = support.redis_resource
processing_env = support.processing_env
real_counter = support.real_counter
pytestmark = pytest.mark.integration


def test_generic_worker_cannot_mutate_an_ingest_claim_even_with_current_token(processing_env):
    env = processing_env
    with support.connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            info = psycopg.conninfo.conninfo_to_dict(env["db"]["app_url"])
            url = URL.create(
                "postgresql+psycopg",
                username=info["user"],
                password=info["password"],
                host=info["host"],
                port=int(info["port"]),
                database=info["dbname"],
            )
            generic = JobWorker(
                url.render_as_string(hide_password=False),
                str(env["t"]),
                str(env["w"]),
                worker_id="same-worker",
            )
            try:
                version, job, _ = await support.admitted(env, repo, sessions)
                assert generic.lease_next_job() is None
                processing = support.owner(env, repo, sessions)
                lease = await processing.claim(job, "same-worker")
                with generic._engine.begin() as connection:
                    generic._set_scope(connection)
                    record = generic._record(
                        connection.execute(
                            text("SELECT * FROM runtime.jobs WHERE id=:id"), {"id": job}
                        ).one()
                    )
                assert record.lease_token == lease.lease_token
                assert generic.extend_lease(record) is False
                with pytest.raises(JobExecutionError, match="Knowledge processing owner required"):
                    generic._complete(record)
                with pytest.raises(JobExecutionError, match="Knowledge processing owner required"):
                    generic._fail(record, RuntimeError("fixture"))
                assert support.rows(env, version)[6:9] == ("leased", 1, UUID(lease.lease_token))
                await processing.heartbeat(lease)
            finally:
                await generic.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_existing_null_job_cannot_receive_copied_grant(processing_env):
    env = processing_env
    with support.connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                _version, authorized, _ = await support.admitted(env, repo, sessions)
                repo.processing = None
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=support.app), base_url="http://test"
                ) as client:
                    base = await support.create(client, env, slug="old-null-base")
                    response = await support.send(
                        client,
                        env,
                        f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents",
                        key="old-null-backlog-key-001",
                    )
                    assert response.status_code == 202
                    version = UUID(response.json()["document_version_id"])
                with psycopg.connect(env["db"]["app_url"]) as c:
                    c.execute(
                        "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                        (str(env["t"]), str(env["w"])),
                    )
                    with (
                        pytest.raises(
                            psycopg.errors.CheckViolation, match="Ingest authority insert only"
                        ),
                        c.transaction(),
                    ):
                        c.execute(
                            """UPDATE runtime.jobs j SET ingest_authority_ciphertext=g.ingest_authority_ciphertext,
                          ingest_authority_key_id=g.ingest_authority_key_id,ingest_authority_issued_at=g.ingest_authority_issued_at,
                          ingest_authority_expires_at=g.ingest_authority_expires_at,ingest_payload_sha256=g.ingest_payload_sha256,
                          ingest_payload_size_bytes=g.ingest_payload_size_bytes FROM runtime.jobs g
                          WHERE g.id=%s AND j.id=(SELECT runtime_job_id FROM knowledge.ingestion_jobs WHERE document_version_id=%s)""",
                            (authorized, version),
                        )
                assert support.rows(env, version)[9] is None
                assert support.rows(env, version)[6:9] == ("queued", 0, None)
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_grant_expiry_in_queue_is_terminal_denial_without_claim_or_receipt_rewrite(processing_env):
    env = processing_env
    with support.connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                # A genuinely issued parent with four seconds idle lifetime,
                # not an edited SQL envelope or a mocked clock/verifier.
                user = str(env["users"]["owner"])
                pair = support.session_manager.create_session(
                    user,
                    support.settings.oidc_issuer,
                    user,
                    now=int(time.time()) - support.settings.session_idle_timeout_seconds + 4,
                )
                env["sessions"]["owner"] = pair
                env["tokens"]["owner"] = pair[1]
                version, job, _ = await support.admitted(env, repo, sessions)
                before = support.rows(env, version)
                assert before[10].timestamp() <= pair[0].idle_expires_at
                await asyncio.sleep(max(0, before[10].timestamp() - time.time()) + 0.05)
                processing = support.owner(env, repo, sessions)
                with pytest.raises(IngestAuthorityDenied):
                    await processing.claim(job, "worker")
                state = support.rows(env, version)
                assert (state[1], state[4], state[6], state[7], state[8], state[11]) == (
                    "accepted",
                    "failed",
                    "dead",
                    0,
                    None,
                    0,
                )
                assert state[9:11] == before[9:11]
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_pool_reuse_does_not_leak_processing_rows_into_other_workspace(processing_env):
    env = processing_env
    with support.connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            pooled = create_async_engine(engine.url, pool_size=1, max_overflow=0)
            factory = async_sessionmaker(pooled)
            try:
                version, job, _ = await support.admitted(env, repo, sessions)
                async with factory() as s, s.begin():
                    await s.execute(
                        text(
                            "SELECT set_config('app.tenant_id',:t,true),set_config('app.workspace_id',:w,true)"
                        ),
                        {"t": str(env["t"]), "w": str(env["w"])},
                    )
                    pid = (await s.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                    assert (
                        await s.execute(
                            text("SELECT count(*) FROM runtime.jobs WHERE id=:id"), {"id": job}
                        )
                    ).scalar_one() == 1
                async with factory() as s, s.begin():
                    assert (await s.execute(text("SELECT pg_backend_pid()"))).scalar_one() == pid
                    # Transaction-local settings from the first checkout are gone.
                    assert (
                        await s.execute(
                            text("SELECT nullif(current_setting('app.tenant_id',true),'')")
                        )
                    ).scalar_one() is None
                    await s.execute(
                        text(
                            "SELECT set_config('app.tenant_id',:t,true),set_config('app.workspace_id',:w,true)"
                        ),
                        {"t": str(env["t"]), "w": str(env["other_w"])},
                    )
                    assert (
                        await s.execute(
                            text("SELECT count(*) FROM runtime.jobs WHERE id=:id"), {"id": job}
                        )
                    ).scalar_one() == 0
                    assert (
                        await s.execute(
                            text("SELECT count(*) FROM knowledge.document_versions WHERE id=:id"),
                            {"id": version},
                        )
                    ).scalar_one() == 0
                    assert (
                        await s.execute(
                            text(
                                "SELECT count(*) FROM knowledge.ingestion_jobs WHERE runtime_job_id=:id"
                            ),
                            {"id": job},
                        )
                    ).scalar_one() == 0
                    result = await s.execute(
                        text("UPDATE knowledge.document_versions SET status='failed' WHERE id=:id"),
                        {"id": version},
                    )
                    assert result.rowcount == 0
                assert support.rows(env, version)[0] == "draft"
            finally:
                await pooled.dispose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_bounded_retry_keeps_grant_and_profile_and_rejects_old_fence(processing_env):
    env = processing_env
    with support.connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, _ = await support.admitted(env, repo, sessions)
                processing = support.owner(env, repo, sessions)
                first = await processing.claim(job, "reused-worker")
                original = support.rows(env, version)
                await processing.retry(first)
                after_retry = await processing.inspect(job)
                delay = (
                    after_retry.row["available_at"] - after_retry.row["db_now"]
                ).total_seconds()
                assert 4 < delay <= 5
                assert support.rows(env, version)[6:9] == ("queued", 1, None)
                assert await processing.claim(job, "reused-worker") is None
                await asyncio.sleep(delay + 0.1)
                second = await processing.claim(job, "reused-worker")
                assert second.attempt == 2 and second.lease_token != first.lease_token
                with pytest.raises(support.LostJobLeaseError):
                    await processing.retry(first)
                await processing.heartbeat(second)
                assert support.rows(env, version)[9:11] == original[9:11]
                assert (await processing.inspect(job)).row[
                    "processing_profile_sha256"
                ] == after_retry.row["processing_profile_sha256"]
                await processing.retry(second)
                final = await processing.inspect(job)
                assert 9 < (final.row["available_at"] - final.row["db_now"]).total_seconds() <= 10
                assert support.rows(env, version)[4:9] == ("running", None, "queued", 2, None)
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_slow_real_validation_keeps_heartbeat_and_drains_repeated_cancellation(
    processing_env, real_counter, monkeypatch
):
    from jobs_worker.knowledge import processing_storage

    env = processing_env
    with support.connections(env) as (repo, _objects, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            release = threading.Event()
            entered = threading.Event()
            task = None
            try:
                version, job, data = await support.admitted(env, repo, sessions)
                processing = support.owner(env, repo, sessions)
                lease = await processing.claim(job, "worker")
                document = support.decode_text(data)
                artifacts = support.build_artifacts(
                    await processing.barrier(lease),
                    lease,
                    document,
                    support.plan_chunks(
                        document,
                        real_counter,
                        support.UnicodeGraphemes(),
                        support.ChunkOptions(384, 48),
                    ),
                )
                storage = support.ProcessingStorage(
                    processing,
                    support.ProcessingObjects(store),
                    real_counter,
                    support.UnicodeGraphemes(),
                )
                original = processing_storage.validate_artifacts

                def slow(*args, **kwargs):
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("fixture validation wait expired")
                    return original(*args, **kwargs)

                # Delay only; actual validator/tokenizer/storage are retained.
                monkeypatch.setattr(processing_storage, "validate_artifacts", slow)
                task = asyncio.create_task(
                    storage.activate(lease, artifacts.normalized, artifacts.manifest)
                )
                assert await asyncio.to_thread(entered.wait, 3)
                for _ in range(3):
                    await processing.heartbeat(lease)
                    await asyncio.sleep(0.01)
                task.cancel()
                await asyncio.sleep(0.01)
                task.cancel()
                await asyncio.sleep(0.01)
                assert not task.done() and storage._validation_slot.locked()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert not storage._validation_slot.locked()
                assert support.rows(env, version)[2:4] == (None, None)
                assert support.rows(env, version)[11] == 0
            finally:
                release.set()
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_ingest_claim_uses_existing_worker_capacity_coordinator(processing_env):
    env = processing_env
    with support.connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            held = psycopg.connect(env["db"]["app_url"])
            task = None
            try:
                version, job, _ = await support.admitted(env, repo, sessions)
                held.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    (f"run_claim_ws:{env['t']}:{env['w']}",),
                )
                processing = support.owner(env, repo, sessions)
                task = asyncio.create_task(processing.claim(job, "worker"))
                await asyncio.sleep(0.15)
                assert not task.done()
                assert support.rows(env, version)[6:9] == ("queued", 0, None)
                held.commit()
                lease = await task
                assert lease is not None and lease.attempt == 1
            finally:
                held.close()
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_activated_members_and_pointers_cannot_be_changed_by_app_role(processing_env, real_counter):
    env = processing_env
    with support.connections(env) as (repo, _objects, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, data = await support.admitted(env, repo, sessions)
                processing = support.owner(env, repo, sessions)
                lease = await processing.claim(job, "worker")
                document = support.decode_text(data)
                artifacts = support.build_artifacts(
                    await processing.barrier(lease),
                    lease,
                    document,
                    support.plan_chunks(
                        document,
                        real_counter,
                        support.UnicodeGraphemes(),
                        support.ChunkOptions(384, 48),
                    ),
                )
                storage = support.ProcessingStorage(
                    processing,
                    support.ProcessingObjects(store),
                    real_counter,
                    support.UnicodeGraphemes(),
                )
                await storage.activate(lease, artifacts.normalized, artifacts.manifest)
                initial = support.rows(env, version)
                with psycopg.connect(env["db"]["app_url"]) as c:
                    c.execute(
                        "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                        (str(env["t"]), str(env["w"])),
                    )
                    statements = [
                        (
                            "UPDATE knowledge.chunks SET content='changed' WHERE document_version_id=%s",
                            (version,),
                        ),
                        ("DELETE FROM knowledge.chunks WHERE document_version_id=%s", (version,)),
                        (
                            "UPDATE knowledge.chunks SET metadata='{}'::jsonb WHERE document_version_id=%s",
                            (version,),
                        ),
                        (
                            "UPDATE knowledge.chunks SET token_count=1 WHERE document_version_id=%s",
                            (version,),
                        ),
                        (
                            "INSERT INTO knowledge.chunks(tenant_id,workspace_id,id,document_version_id,ordinal,content,token_count) VALUES(%s,%s,%s,%s,19999,'new',1)",
                            (env["t"], env["w"], uuid4(), version),
                        ),
                        (
                            "UPDATE knowledge.document_versions SET parse_manifest_sha256=%s WHERE id=%s",
                            ("a" * 64, version),
                        ),
                        (
                            "UPDATE knowledge.document_versions SET normalized_text_sha256=%s WHERE id=%s",
                            ("b" * 64, version),
                        ),
                        (
                            "UPDATE knowledge.document_versions SET parse_activated_at=clock_timestamp() WHERE id=%s",
                            (version,),
                        ),
                        (
                            "UPDATE knowledge.document_versions SET parse_manifest_ref=NULL,parse_manifest_sha256=NULL,parse_manifest_size_bytes=NULL,normalized_ref=NULL,normalized_artifact_sha256=NULL,normalized_size_bytes=NULL,normalized_text_sha256=NULL,parse_activated_at=NULL WHERE id=%s",
                            (version,),
                        ),
                    ]
                    for sql, params in statements:
                        with pytest.raises(psycopg.errors.CheckViolation), c.transaction():
                            c.execute(sql, params)
                assert support.rows(env, version) == initial
                assert await storage.confirm_activation(lease, artifacts)
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_full_lease_identity_is_required_at_processing_boundary(processing_env, real_counter):
    env = processing_env
    with support.connections(env) as (repo, _objects, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, _ = await support.admitted(env, repo, sessions)
                processing = support.owner(env, repo, sessions)
                lease = await processing.claim(job, "worker")
                storage = support.ProcessingStorage(
                    processing,
                    support.ProcessingObjects(store),
                    real_counter,
                    support.UnicodeGraphemes(),
                )
                for field, value in [
                    ("tenant_id", str(uuid4())),
                    ("workspace_id", str(uuid4())),
                    ("job_id", str(uuid4())),
                    ("run_id", str(uuid4())),
                    ("leased_by", "another-worker"),
                    ("attempt", lease.attempt + 1),
                    ("lease_token", str(uuid4())),
                ]:
                    altered = replace(lease, **{field: value})
                    with pytest.raises((support.LostJobLeaseError, IngestAuthorityDenied)):
                        await processing.heartbeat(altered)
                    with pytest.raises(
                        (
                            support.LostJobLeaseError,
                            IngestAuthorityDenied,
                            support.ProcessingIntegrityError,
                        )
                    ):
                        await storage.fail(altered, "parser_limit")
                assert support.rows(env, version)[6:9] == ("leased", 1, UUID(lease.lease_token))
                assert support.rows(env, version)[11] == 0
                await processing.heartbeat(lease)
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_error_pointer_must_belong_to_exact_attempt_before_terminal_write(
    processing_env, real_counter
):
    env = processing_env
    with support.connections(env) as (repo, _objects, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, _ = await support.admitted(env, repo, sessions)
                processing = support.owner(env, repo, sessions)
                lease = await processing.claim(job, "worker")
                snapshot = await processing.inspect(job)
                digest = "a" * 64
                exact = f"{snapshot.prefix}/processing/{snapshot.row['processing_profile_sha256']}/jobs/{job}/attempts/{lease.lease_token}/{digest}.json"
                for ref, checksum, size in [
                    ("../other.json", digest, 1),
                    (exact.replace(lease.lease_token, str(uuid4())), digest, 1),
                    (exact, digest[:-1], 1),
                    (exact, digest, 0),
                    (exact, digest, 33554433),
                ]:
                    with pytest.raises(ValueError, match="processing_error_reference_invalid"):
                        await processing.fail(
                            lease,
                            code="parser_limit",
                            error_ref=ref,
                            error_hash=checksum,
                            error_size=size,
                        )
                assert support.rows(env, version)[6] == "leased"
                storage = support.ProcessingStorage(
                    processing,
                    support.ProcessingObjects(store),
                    real_counter,
                    support.UnicodeGraphemes(),
                )
                await storage.fail(lease, "parser_limit")
                assert support.rows(env, version)[6] == "dead"
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_fenced_chunk_insert_cannot_commit_without_manifest_in_same_transaction(
    processing_env, real_counter
):
    env = processing_env
    with support.connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                version, job, _ = await support.admitted(env, repo, sessions)
                processing = support.owner(env, repo, sessions)
                lease = await processing.claim(job, "worker")
                with pytest.raises(IntegrityError, match="Chunks require atomic parse activation"):
                    async with processing.transaction() as s:
                        await processing._fence(s, lease)
                        await s.execute(
                            text("""INSERT INTO knowledge.chunks(tenant_id,workspace_id,id,document_version_id,ordinal,content,token_count)
                            VALUES(:tenant,:workspace,:id,:version,0,'fixture unactivated',1)"""),
                            {
                                "tenant": env["t"],
                                "workspace": env["w"],
                                "id": uuid4(),
                                "version": version,
                            },
                        )
                assert support.rows(env, version)[11] == 0
                assert support.rows(env, version)[2:4] == (None, None)
                await processing.heartbeat(lease)
            finally:
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_processing_acceptance_uses_short_sql_timeouts_without_changing_v1(processing_env):
    env = processing_env
    with support.connections(env) as (repo, _objects, _store, engine):

        async def scenario():
            try:
                actor = Actor(env["t"], env["w"], env["users"]["owner"])
                for processing, expected in [(True, ("1s", "2s")), (False, ("5s", "10s"))]:
                    async with repo.transaction(actor, processing=processing) as (s, _role):
                        limits = (
                            await s.execute(
                                text(
                                    "SELECT current_setting('lock_timeout'),current_setting('statement_timeout')"
                                )
                            )
                        ).one()
                        assert tuple(limits) == expected
            finally:
                await engine.dispose()

        asyncio.run(scenario())


def test_acceptance_rechecks_current_iam_identity_after_verified_objects(
    processing_env, monkeypatch
):
    env = processing_env
    with support.connections(env) as (repo, objects, _store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                repo.processing = ProcessingAdmission(
                    canonical_intake(env["profile"]), "fixture-key-ref", env["cipher"], sessions
                )
                original = objects.get
                changed = False

                async def change_identity_after_readback(key, checksum, size):
                    nonlocal changed
                    result = await original(key, checksum, size)
                    if "/job/" in key and not changed:
                        changed = True
                        with psycopg.connect(env["db"]["owner_url"]) as c:
                            c.execute(
                                "UPDATE iam.users SET subject='changed-subject' WHERE id=%s",
                                (env["users"]["owner"],),
                            )
                    return result

                monkeypatch.setattr(objects, "get", change_identity_after_readback)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=support.app), base_url="http://test"
                ) as client:
                    base = await support.create(client, env)
                    response = await support.send(
                        client,
                        env,
                        f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents",
                    )
                    assert changed
                    assert response.status_code == 403, response.text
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


def test_invalid_utf8_in_authoritative_redis_is_safe_denial(redis_resource):
    url, client, _resource = redis_resource
    from platform_common.ingest_authority import SessionBinding

    user = uuid4()
    session = uuid4().hex
    # Actual corrupt bytes, not a JSON parser mock.
    client.set(f"auth:session:{session}", b"\xffPRIVATE-session-canary")

    async def scenario():
        authority = RedisIngestSessionAuthority(url)
        try:
            with pytest.raises(IngestAuthorityDenied, match="parent_session_denied") as caught:
                await authority.verify(SessionBinding(session, user, "issuer", "subject", 1))
            assert caught.value.__cause__ is None
            assert "PRIVATE" not in str(caught.value)
        finally:
            await authority.aclose()

    asyncio.run(scenario())
