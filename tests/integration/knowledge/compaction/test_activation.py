"""Run-owned encrypted compaction, with real PostgreSQL, Redis and MinIO."""

import asyncio
import json
import multiprocessing
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from string import Template
from uuid import uuid4

import httpx
import psycopg
import pytest
from agent_contracts.compaction_spec import CompactionRequest, CompactionValidationError
from agent_contracts.manifest import canonicalize_json
from agent_runtime.application.execution.context_adapter import POLICY_REVISION, SYSTEM_POLICY
from agent_runtime.application.run_admission import RunAdmissionAccessDeniedError
from agent_runtime.application.run_data import RunArtifactKind, build_scoped_object_ref
from agent_runtime.auth import RedisParentSessionVerifier
from agent_runtime.context.compactor import CompactionPlanner
from agent_runtime.engines.langgraph.context import compose_prompts, validate_inputs
from agent_runtime.llm.secrets import ScopedSecretResolver
from agent_runtime.persistence.checkpoint_crypto import CheckpointKeyring
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver
from agent_runtime.persistence.compaction_attempts import COMPACTION_CHANNEL
from agent_runtime.persistence.compaction_authority import load_grant
from agent_runtime.persistence.compaction_store import ActivationUnknownError, CompactionStore
from agent_runtime.persistence.database import set_rls_context
from agent_runtime.persistence.execution_repository import LostLeaseError
from agent_runtime.persistence.run_retention_repository import RunRetentionRepository
from agent_runtime.settings import RuntimeSettings
from platform_common.compaction_envelope import CompactionEnvelope, CompactionScope
from platform_common.object_contracts import (
    RunDataAccessDeniedError,
    RunDataConflictError,
    RunDataIntegrityError,
    RunDataRetentionError,
    RunDataStorageUnavailableError,
)
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from tests.integration.conftest import database_url, run_migrations, temporary_database
from tests.integration.knowledge.compaction.test_fenced_store import case as case  # noqa: PLC0414
from tests.integration.runtime.checkpoints.test_langgraph_persistence import (
    _create_test_run_and_job,
    _make_async_scoped_factory,
)
from tests.integration.runtime.checkpoints.test_langgraph_persistence import (
    redis_cluster as redis_cluster,  # noqa: PLC0414
)
from tests.integration.runtime.execution.test_admission import (
    TEST_BUCKET,
    _register_redis_session,
    _revoke_redis_session,
    _seed_admission_fixture,
    _to_async_pg_url_obj,
    docker,
    owned_minio_cluster,
)
from tests.unit.context.test_extractive_compactor import fixture_counter

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


async def test_upgrade_rejects_unresolved_legacy_refs(isolated_database, redis_cluster, tmp_path):
    from run_migrations import MigrationExecutionError

    owner = isolated_database["owner_url"]
    migrations = Path(__file__).resolve().parents[4] / "database/migrations"
    for path in migrations.glob("*.sql"):
        if path.name[:4] < "0025":
            (tmp_path / path.name).write_bytes(path.read_bytes())
    assert run_migrations(owner, tmp_path)[-1] == "0024"
    fx = _seed_admission_fixture(owner, redis_cluster["url"])
    key = os.urandom(32)
    run, _, lease = _create_test_run_and_job(
        owner,
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    engine = create_async_engine(_to_async_pg_url_obj(isolated_database["app_url"]))
    try:
        async with AsyncSession(engine) as session, session.begin():
            await set_rls_context(
                session, tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, user_id=None
            )
            with pytest.raises(RunDataAccessDeniedError):
                await load_grant(session, lease, RuntimeSettings(run_execution_key=key.hex()))
    finally:
        await engine.dispose()
    with psycopg.connect(owner) as conn:
        conn.execute(
            """INSERT INTO runtime.checkpoint_refs
            (tenant_id,workspace_id,run_id,thread_id,checkpoint_id)
            VALUES (%s,%s,%s,'legacy','unresolved')""",
            (lease.tenant_id, lease.workspace_id, run),
        )
    with pytest.raises(MigrationExecutionError, match="Unresolved legacy checkpoint"):
        run_migrations(owner, migrations)
    with psycopg.connect(owner) as conn:
        assert conn.execute("SELECT max(version) FROM public.schema_migrations").fetchone() == (
            "0024",
        )
        assert conn.execute(
            "SELECT checkpoint_id FROM runtime.checkpoint_refs WHERE run_id=%s", (run,)
        ).fetchall() == [("unresolved",)]
        assert conn.execute(
            "SELECT count(*) FROM pg_policy WHERE polname='checkpoint_run_scope'"
        ).fetchone() == (0,)


@pytest.fixture(scope="module")
def migrated_database(postgres_cluster):
    with temporary_database(postgres_cluster, "compaction") as name:
        owner = database_url(postgres_cluster, name)
        run_migrations(owner, Path(__file__).resolve().parents[4] / "database/migrations")
        yield {"owner_url": owner, "app_url": database_url(postgres_cluster, name, app=True)}


@pytest.fixture(scope="module")
def versioned():
    with owned_minio_cluster() as fixture:
        docker("exec", fixture["container_id"], "mc", "version", "enable", f"fixture/{TEST_BUCKET}")
        yield fixture


@pytest.fixture
async def prepared_run(versioned, case, redis_cluster):
    lease = case.lease
    scope = case.request.context.scope
    raw = case.request.model_dump(mode="json")
    raw["context"]["policy_revision"] = POLICY_REVISION
    raw["context"]["segments"][0].update(
        content=SYSTEM_POLICY, source_ref="runtime-policy:r1c-text", source_revision=POLICY_REVISION
    )
    _register_redis_session(
        redis_cluster["url"], session_id=case.session_id, user_id=str(scope.user_id)
    )
    settings = RuntimeSettings(
        redis_url=redis_cluster["url"], run_execution_key=case.key.hex(), s3_bucket=TEST_BUCKET
    )
    verifier = RedisParentSessionVerifier(settings)
    keys = ScopedRuntimeKeyResolver(
        {
            (
                "agent-runtime",
                scope.tenant_id,
                scope.workspace_id,
                "runtime_compaction",
                "v1",
            ): case.envelope_key
        }
    )
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        objects = S3SigV4ObjectStore(
            endpoint=versioned["url"],
            access_key=versioned["app_user"],
            secret_key=versioned["app_secret"],
            bucket=TEST_BUCKET,
            client=client,
        )
        messages = []
        await objects.create_versioned_object(
            key=case.input_key,
            data=case.input_body,
            expected_sha256=sha256(case.input_body).hexdigest(),
        )
        for segment in raw["context"]["segments"][1:]:
            role = "assistant" if segment["segment_id"] == "log" else "user"
            mid = uuid4()
            body = canonicalize_json(segment["content"])
            digest = sha256(body).hexdigest()
            ref, key = build_scoped_object_ref(
                bucket=TEST_BUCKET,
                tenant_id=lease.tenant_id,
                workspace_id=lease.workspace_id,
                run_id=lease.run_id,
                kind=RunArtifactKind.MESSAGE,
                sha256=digest,
                size_bytes=len(body),
            )
            await objects.create_versioned_object(key=key, data=body, expected_sha256=digest)
            segment.update(
                kind=role + "_message", source_ref=f"message:{mid}", source_revision=digest
            )
            messages.append((mid, role, ref, lease.run_id))
        segments = raw["context"]["segments"]
        inputs = json.loads(case.input_body)["inputs"]
        instruction, task = compose_prompts({"persona": {"instructions": "Test."}}, inputs)
        version = raw["context"]["agent_version_ref"]
        for kind, src, rev, content in [
            ("agent_instruction", version, version, instruction),
            (
                "user_message",
                f"run:{lease.run_id}:input",
                sha256(validate_inputs(inputs)).hexdigest(),
                task,
            ),
        ]:
            segments.append(
                {
                    **segments[0],
                    "segment_id": kind,
                    "group_id": kind,
                    "order": len(segments),
                    "kind": kind,
                    "source_ref": src,
                    "source_revision": rev,
                    "content": content,
                }
            )
        with psycopg.connect(case.owner) as conn:
            conn.execute(
                "INSERT INTO governance.retention_policies (tenant_id,workspace_id,data_class,retention_days) VALUES (%s,%s,'context_compaction',1)",
                (lease.tenant_id, lease.workspace_id),
            )
            with conn.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO runtime.messages (tenant_id,workspace_id,conversation_id,run_id,id,role,body_ref)
                    SELECT tenant_id,workspace_id,conversation_id,id,%s,%s,%s FROM runtime.runs WHERE id=%s
                """,
                    messages,
                )
        raw["source_digests"] = [
            {
                "segment_id": seg["segment_id"],
                "content_hash": sha256(seg["content"].encode()).hexdigest(),
            }
            for seg in raw["context"]["segments"]
        ]
        request = CompactionRequest.model_validate_json(json.dumps(raw))

        def make_store(factory=None):
            return CompactionStore(
                case.saver(factory), objects, CompactionEnvelope(keys, "v1"), settings, verifier
            )

        try:
            yield make_store, request, objects, client
        finally:
            verifier.close()
            keys.close()


@pytest.fixture
async def ready(prepared_run):
    make_store, request, objects, client = prepared_run
    pinned = await make_store().reserve_attempt(request)
    candidate = CompactionPlanner().plan(pinned, fixture_counter()).candidate
    assert candidate is not None
    return make_store, pinned, candidate, objects, client


async def test_provision_rotation_and_native_sources(case, ready, redis_cluster):
    make_store, request, candidate, objects, _ = ready
    scope = request.context.scope
    registry = {
        (
            "agent-runtime",
            scope.tenant_id,
            scope.workspace_id,
            "runtime_compaction_" + kid,
        ): key.hex()
        for kid, key in (("v1", case.envelope_key), ("v2", os.urandom(32)))
    }
    secrets = ScopedSecretResolver(static_registry=registry, env_prefix="TEST_CP03_SECRET_")
    settings = RuntimeSettings(
        redis_url=redis_cluster["url"], run_execution_key=case.key.hex(), s3_bucket=TEST_BUCKET
    )
    verifier = RedisParentSessionVerifier(settings)

    def configured(primary, previous=()):
        return CompactionStore.provision(
            case.saver(), objects, settings, verifier, secrets, primary=primary, previous=previous
        )

    try:
        async with configured("v1") as writer:
            handle = await writer.materialize(request, candidate)
        async with configured("v2", ("v1",)) as reader:
            assert await reader.read(request, handle) == candidate
            assert await reader.materialize(request, candidate) == handle
        async with configured("v2") as retired:
            with pytest.raises(RunDataStorageUnavailableError):
                await retired.read(request, handle)
        with pytest.raises(RunDataStorageUnavailableError):
            async with configured("missing"):
                pytest.fail("Missing workspace secret")
        for kind in ("agent_instruction", "user_message"):
            raw = request.model_dump(mode="json")
            next(s for s in raw["context"]["segments"] if s["segment_id"] == kind)["content"] = (
                "forged"
            )
            changed = CompactionRequest.model_validate_json(json.dumps(raw))
            with pytest.raises(CompactionValidationError, match="source_invalid"):
                await make_store().reserve_attempt(changed)
    finally:
        secrets.close()
        verifier.close()


async def test_scoped_minio_principal(case, ready, versioned, tmp_path):
    _, request, candidate, _, client = ready
    lease = case.lease
    template = (
        Path(__file__).resolve().parents[4] / "infra/minio/compaction-run-policy.json.template"
    )
    policy = Template(template.read_text()).substitute(
        BUCKET=TEST_BUCKET, TENANT=lease.tenant_id, WORKSPACE=lease.workspace_id, RUN=lease.run_id
    )
    path = tmp_path / "policy.json"
    path.write_text(policy, encoding="utf-8")
    cid = versioned["container_id"]
    name = "cp" + uuid4().hex[:15]
    password = os.urandom(24).hex()
    docker("cp", str(path), f"{cid}:/tmp/policy.json")
    docker("exec", cid, "mc", "admin", "user", "add", "fixture", name, password)
    docker("exec", cid, "mc", "admin", "policy", "create", "fixture", name, "/tmp/policy.json")
    docker("exec", cid, "mc", "admin", "policy", "attach", "fixture", name, "--user", name)
    objects = S3SigV4ObjectStore(
        endpoint=versioned["url"],
        access_key=name,
        secret_key=password,
        bucket=TEST_BUCKET,
        client=client,
    )
    store = ready[0]()
    async with CompactionStore.provision(
        case.saver(),
        objects,
        store._settings,
        store._sessions,
        ScopedSecretResolver(
            static_registry={
                (
                    "agent-runtime",
                    request.context.scope.tenant_id,
                    request.context.scope.workspace_id,
                    "runtime_compaction_v1",
                ): case.envelope_key.hex()
            }
        ),
        primary="v1",
    ) as scoped:
        handle = await scoped.materialize(request, candidate)
        assert await scoped.read(request, handle) == candidate
        assert await scoped.materialize(request, candidate) == handle
        key = (
            f"tenant/{lease.tenant_id}/workspace/{lease.workspace_id}/run/{lease.run_id}/"
            f"compaction/{request.request_id}"
        )
        other = key.replace(lease.run_id, str(uuid4()))
        for method, target in (
            ("GET", other),
            ("PUT", other),
            ("DELETE", key),
            ("PUT", case.input_key),
        ):
            response = await objects._request(method, TEST_BUCKET, target)
            assert response.status_code == 403
        assert await scoped.read(request, handle) == candidate


async def test_encrypted_version_retry_scope_and_tamper(case, ready, versioned):
    make_store, request, candidate, objects, client = ready
    store = make_store()
    puts = []

    async def lose_ack(response):
        if response.request.method == "PUT":
            puts.append(response.status_code)
            if len(puts) == 1:
                raise httpx.ReadTimeout("lost PUT ACK", request=response.request)

    client.event_hooks["response"].append(lose_ack)
    handle = await store.materialize(request, candidate)
    assert puts == [200]
    assert await make_store().materialize(request, candidate) == handle
    assert puts == [200, 412]
    assert datetime.fromisoformat(handle.expires_at) <= datetime.fromisoformat(
        request.source_valid_until
    )
    assert await store.read(request, handle) == candidate
    other = CompactionPlanner().plan(request, fixture_counter(after=4900)).candidate
    with pytest.raises(RunDataConflictError):
        await store.materialize(request, other)
    wrong = request.context.model_copy(update={"run_ref": str(uuid4())})
    with pytest.raises(RunDataAccessDeniedError):
        await store.read(request.model_copy(update={"context": wrong}), handle)
    for field in ("tenant_id", "workspace_id", "user_id"):
        scope = request.context.scope.model_copy(update={field: uuid4()})
        wrong = request.context.model_copy(update={"scope": scope})
        with pytest.raises(RunDataAccessDeniedError):
            await store.read(request.model_copy(update={"context": wrong}), handle)
    key = (
        f"tenant/{case.lease.tenant_id}/workspace/{case.lease.workspace_id}/"
        f"run/{case.lease.run_id}/compaction/{request.request_id}"
    )
    raw = await objects.get_verified_object(
        bucket=TEST_BUCKET, key=key, version_id=handle.object_version
    )
    assert SYSTEM_POLICY.encode() not in raw
    ctx = request.context.scope
    scope = CompactionScope(ctx.tenant_id, ctx.workspace_id, uuid4(), request.request_id)
    with pytest.raises(RunDataIntegrityError):
        store._envelope.open(scope, raw)
    unavailable = CompactionEnvelope(ScopedRuntimeKeyResolver({}), "v1")
    with pytest.raises(RunDataStorageUnavailableError):
        unavailable.open(store._scope(request), raw)
    root = S3SigV4ObjectStore(
        endpoint=versioned["url"],
        access_key=versioned["root_user"],
        secret_key=versioned["root_secret"],
        bucket=TEST_BUCKET,
        client=client,
    )
    await root._request("PUT", TEST_BUCKET, key, payload=raw[:-1] + bytes([raw[-1] ^ 1]))
    changed = handle.model_copy(
        update={"object_version": await objects.current_object_version(key=key)}
    )
    with pytest.raises(RunDataIntegrityError):
        await store.read(request, changed)
    assert await store.read(request, handle) == candidate
    segment = request.context.segments[1]
    body = canonicalize_json(segment.content)
    _, source_key = build_scoped_object_ref(
        bucket=TEST_BUCKET,
        tenant_id=case.lease.tenant_id,
        workspace_id=case.lease.workspace_id,
        run_id=case.lease.run_id,
        kind=RunArtifactKind.MESSAGE,
        sha256=sha256(body).hexdigest(),
        size_bytes=len(body),
    )
    await root._request("PUT", TEST_BUCKET, source_key, payload=b"x" * len(body))
    with pytest.raises(RunDataIntegrityError, match="SHA-256"):
        await store.activate(request, handle)
    assert await store.resolve(request) is None


@pytest.mark.parametrize("disconnect", [False, True])
async def test_activation_rollback_and_commit_ack(case, ready, disconnect):
    make_store, request, candidate, _, _ = ready
    handle = await make_store().materialize(request, candidate)
    baseline = case.counts()
    mode = "before"
    scoped = case.scoped
    committed_pid = None
    recovered_pid = None

    @asynccontextmanager
    async def fault(t, w, user):
        nonlocal mode, committed_pid, recovered_pid
        if mode == "unavailable":
            raise ConnectionError("unavailable")
        written = []

        def after_write(conn, cursor, statement, parameters, context, executemany):
            if statement.startswith("UPDATE runtime.runs "):
                written.append(True)
                if mode == "before":
                    raise RuntimeError("before commit")

        async with scoped(t, w, user) as session:
            conn = await session.connection()
            pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            if committed_pid is not None:
                recovered_pid = pid
            event.listen(conn.sync_connection, "after_cursor_execute", after_write)
            yield session
        if written:
            # Force recovery to use a different PostgreSQL backend after the commit.
            committed_pid = pid
            await conn.engine.dispose()
            if disconnect:
                mode = "unavailable"
            raise ConnectionError("lost ACK")

    with pytest.raises(RuntimeError, match="before commit"):
        await make_store(fault).activate(request, handle)
    assert case.counts() == baseline
    assert await make_store().resolve(request) is None
    mode = "after"
    if disconnect:
        with pytest.raises(ActivationUnknownError):
            await make_store(fault).activate(request, handle)
        receipt = await make_store().resolve(request)
    else:
        receipt = await make_store(fault).activate(request, handle)
        assert recovered_pid is not None and committed_pid != recovered_pid
    assert receipt.context_revision == 1 and receipt.artifact == handle
    assert await make_store().resolve(request) == receipt
    assert await make_store().activate(request, handle) == receipt
    current = await case.saver().aget_tuple(case.config)
    state = current.checkpoint["channel_values"][COMPACTION_CHANNEL]
    assert state["activation_receipts"] == [receipt.model_dump(mode="json")]
    assert state["active_artifact"] == handle.model_dump(mode="json")
    assert state["activation_count"] == 1
    for i in (1, 3, 4):
        assert case.counts()[i] == baseline[i] + 1


@pytest.mark.parametrize(
    "change",
    [
        "revoke",
        "source",
        "retention",
        "expired",
        "session",
        "closed",
        "owner",
        "job_input",
        "shorter_source",
    ],
)
async def test_authority_change_after_staging_blocks_release(case, ready, change, redis_cluster):
    make_store, request, candidate, _, _ = ready
    store = make_store()
    handle = await store.materialize(request, candidate)
    before = case.counts()
    with psycopg.connect(case.owner) as conn:
        if change == "revoke":
            conn.execute(
                "UPDATE iam.memberships SET status='revoked' WHERE workspace_id=%s AND user_id=%s",
                (case.lease.workspace_id, request.context.scope.user_id),
            )
            error = RunAdmissionAccessDeniedError
        elif change == "source":
            conn.execute(
                "DELETE FROM runtime.messages WHERE run_id=%s AND role='assistant'",
                (case.lease.run_id,),
            )
            error = CompactionValidationError
        elif change == "expired":
            assert (
                conn.execute(
                    "UPDATE runtime.messages SET created_at=clock_timestamp()-interval '2 days' "
                    "WHERE run_id=%s AND role='assistant'",
                    (case.lease.run_id,),
                ).rowcount
                > 0
            )
            error = RunDataRetentionError
        elif change in ("closed", "owner"):
            assert (
                conn.execute(
                    "UPDATE runtime.conversations SET status=%s,external_subject=%s "
                    "WHERE id=(SELECT conversation_id FROM runtime.runs WHERE id=%s)",
                    (
                        "closed" if change == "closed" else "active",
                        str(uuid4()) if change == "owner" else str(request.context.scope.user_id),
                        case.lease.run_id,
                    ),
                ).rowcount
                == 1
            )
            error = CompactionValidationError
        elif change == "job_input":
            conn.execute(
                "UPDATE runtime.jobs SET payload_ref=NULL WHERE id=%s", (case.lease.job_id,)
            )
            error = CompactionValidationError
        elif change == "shorter_source":
            conn.execute(
                "UPDATE governance.retention_policies SET retention_days=5 "
                "WHERE workspace_id=%s AND data_class='context_compaction'",
                (case.lease.workspace_id,),
            )
            conn.execute(
                "INSERT INTO governance.retention_policies "
                "(tenant_id,workspace_id,data_class,retention_days) VALUES (%s,%s,'run_content',1) "
                "ON CONFLICT (tenant_id,workspace_id,data_class) DO UPDATE SET retention_days=1",
                (case.lease.tenant_id, case.lease.workspace_id),
            )
            conn.execute(
                "UPDATE runtime.messages SET created_at=clock_timestamp()-interval '2 days' WHERE run_id=%s",
                (case.lease.run_id,),
            )
            error = RunDataRetentionError
        elif change == "retention":
            conn.execute(
                "DELETE FROM governance.retention_policies WHERE workspace_id=%s AND data_class='context_compaction'",
                (case.lease.workspace_id,),
            )
            error = RunDataRetentionError
        else:
            _revoke_redis_session(redis_cluster["url"], session_id=case.session_id)
            error = RunDataAccessDeniedError
    with pytest.raises(error):
        await store.activate(request, handle)
    with pytest.raises(error):
        await store.read(request, handle)
    assert case.counts() == before


async def test_revocation_during_object_read(case, ready):
    make_store, request, candidate, _, client = ready
    store = make_store()
    handle = await store.materialize(request, candidate)
    await store.activate(request, handle)
    revoked = False

    async def revoke(response):
        nonlocal revoked
        if response.request.method == "GET" and "/compaction/" in response.request.url.path:
            with psycopg.connect(case.owner) as conn:
                conn.execute("SET LOCAL lock_timeout='1s'")
                assert (
                    conn.execute(
                        "UPDATE iam.memberships SET status='revoked' WHERE workspace_id=%s AND user_id=%s",
                        (case.lease.workspace_id, request.context.scope.user_id),
                    ).rowcount
                    == 1
                )
            revoked = True

    client.event_hooks["response"].append(revoke)
    with pytest.raises(RunAdmissionAccessDeniedError):
        await store.read(request, handle)
    assert revoked


async def test_real_app_role_cannot_cross_runs(case):
    lease = case.lease
    with psycopg.connect(case.owner) as conn:
        conversation = conn.execute(
            "SELECT conversation_id FROM runtime.runs WHERE id=%s", (lease.run_id,)
        ).fetchone()[0]
    _, _, other = _create_test_run_and_job(
        case.owner,
        tenant_id=lease.tenant_id,
        workspace_id=lease.workspace_id,
        initiated_by=str(case.request.context.scope.user_id),
        exec_key=case.key,
        agent_version_id=case.request.context.agent_version_ref,
        conversation_id=str(conversation),
        session_id=str(uuid4()),
    )
    saver = case.saver()
    prior = await saver.aget_tuple(case.config)
    await saver.aput_writes(prior.config, [("value", 1)], "pending")
    for invalid in (
        other,
        replace(lease, leased_by="different-worker"),
        replace(lease, workspace_id=str(uuid4())),
        replace(lease, tenant_id=str(uuid4())),
        replace(lease, lease_token=str(uuid4())),
        replace(lease, run_id=other.run_id),
    ):
        await _assert_isolated(saver, invalid, lease, prior.checkpoint["id"])
    async with case.scoped(lease.tenant_id, lease.workspace_id, None) as session:
        assert (
            await session.execute(text("SELECT count(*) FROM runtime.checkpoint_refs"))
        ).scalar_one() == 0
        assert (
            await session.execute(
                text("SELECT nullif(current_setting('app.checkpoint_claim', true),'')")
            )
        ).scalar_one() is None
        scan = await RunRetentionRepository().evaluate(
            session, tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, limit=50
        )
        assert scan["content"]["shared"] >= 1


async def _assert_isolated(saver, invalid, lease, head):
    async with saver._checkpoint_session(invalid) as session:
        assert (
            await session.execute(
                text("SELECT rolbypassrls FROM pg_roles WHERE rolname=current_user")
            )
        ).scalar_one() is False
        for table in ("graph_checkpoints", "graph_checkpoint_writes", "checkpoint_refs"):
            assert (
                await session.execute(
                    text(f"SELECT count(*) FROM runtime.{table} WHERE run_id=:r"),
                    {"r": lease.run_id},
                )
            ).scalar_one() == 0
        result = await session.execute(
            text("UPDATE runtime.graph_checkpoint_writes SET task_path='other' WHERE run_id=:r"),
            {"r": lease.run_id},
        )
        assert result.rowcount == 0
        try:
            async with session.begin_nested():
                removed = await session.execute(
                    text("DELETE FROM runtime.checkpoint_refs WHERE run_id=:r"), {"r": lease.run_id}
                )
                assert removed.rowcount == 0
        except DBAPIError as error:
            assert error.orig.sqlstate == "42501"
        with pytest.raises(DBAPIError) as blocked:
            await session.execute(
                text("""
                INSERT INTO runtime.graph_checkpoint_writes
                (tenant_id,workspace_id,run_id,checkpoint_id,task_id,idx,channel,value_ciphertext,key_id,value_sha256)
                VALUES (:t,:w,:r,:head,'cross',0,'value',:value,'fixture',:digest)
            """),
                {
                    "t": lease.tenant_id,
                    "w": lease.workspace_id,
                    "r": lease.run_id,
                    "head": head,
                    "value": b"fixture",
                    "digest": "a" * 64,
                },
            )
        assert blocked.value.orig.sqlstate == "42501"


def _activate_worker(
    app, lease, key, envelope_key, redis_url, minio, request, handle, gate, results
):
    async def activate():
        settings = RuntimeSettings(redis_url=redis_url, run_execution_key=key.hex())
        verifier = RedisParentSessionVerifier(settings)
        scope = request.context.scope
        keys = ScopedRuntimeKeyResolver(
            {
                (
                    "agent-runtime",
                    scope.tenant_id,
                    scope.workspace_id,
                    "runtime_compaction",
                    "v1",
                ): envelope_key
            }
        )
        try:
            async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                objects = S3SigV4ObjectStore(
                    endpoint=minio[0],
                    access_key=minio[1],
                    secret_key=minio[2],
                    bucket=TEST_BUCKET,
                    client=client,
                )
                saver = PostgresCheckpointSaver(
                    session_factory=_make_async_scoped_factory(app),
                    lease_identity=lease,
                    keyring=CheckpointKeyring.from_primary(key),
                )
                store = CompactionStore(
                    saver, objects, CompactionEnvelope(keys, "v1"), settings, verifier
                )
                gate.wait(timeout=35)
                receipt = await store.activate(request, handle)
                results.put(receipt.model_dump_json())
        finally:
            verifier.close()
            keys.close()

    asyncio.run(activate())


async def test_two_process_activation_and_lease_adoption(case, ready, redis_cluster, versioned):
    make_store, request, candidate, _, _ = ready
    store = make_store()
    handle = await store.materialize(request, candidate)
    before = case.counts()
    old = case.lease
    new = replace(old, leased_by="successor", lease_token=str(uuid4()), attempt=old.attempt + 1)
    with psycopg.connect(case.owner) as conn:
        conn.execute(
            "UPDATE runtime.jobs SET leased_until=clock_timestamp()-interval '1 second' WHERE id=%s",
            (old.job_id,),
        )
        assert (
            conn.execute(
                """
            UPDATE runtime.jobs SET leased_until=clock_timestamp()+interval '90 seconds',
                leased_by=%s, lease_token=%s, attempt=%s WHERE id=%s AND leased_until <= clock_timestamp()
        """,
                (new.leased_by, new.lease_token, new.attempt, old.job_id),
            ).rowcount
            == 1
        )
    with pytest.raises(LostLeaseError):
        await store.activate(request, handle)
    ctx = multiprocessing.get_context("spawn")
    gate = ctx.Barrier(2)
    results = ctx.Queue()
    minio = (versioned["url"], versioned["app_user"], versioned["app_secret"])
    workers = [
        ctx.Process(
            target=_activate_worker,
            args=(
                case.app,
                new,
                case.key,
                case.envelope_key,
                redis_cluster["url"],
                minio,
                request,
                handle,
                gate,
                results,
            ),
        )
        for _ in range(2)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=50)
        assert worker.exitcode == 0
    assert results.get(timeout=2) == results.get(timeout=2)
    after = case.counts()
    for index in (1, 3, 4):
        assert after[index] == before[index] + 1
    head = await case.saver().bind_lease(new).aget_tuple(case.config)
    state = head.checkpoint["channel_values"][COMPACTION_CHANNEL]
    assert state["context_revision"] == 1
    assert len(state["attempt_receipts"]) == len(state["activation_receipts"]) == 1
    with pytest.raises(LostLeaseError):
        await store.resolve(request)
