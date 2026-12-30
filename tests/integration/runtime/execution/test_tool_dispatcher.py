"""10-C Gateway assertions with owned Docker PostgreSQL, Redis and object storage."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
import redis
from agent_contracts.tool_identity import version_identity
from agent_runtime.application.execution.grant import ExecutionGrant, encrypt_execution_grant
from agent_runtime.application.execution.result_finalizer import ResultFinalizer
from agent_runtime.application.execution.state_owner import ExecutionStateOwner
from agent_runtime.application.run_data_service import RunDataService
from agent_runtime.application.run_result_service import RunResultService
from agent_runtime.auth import RuntimePrincipal
from agent_runtime.llm.response_receipt import EncryptedResponseStore
from agent_runtime.persistence.checkpoint_crypto import CheckpointKeyring
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver, build_thread_id
from agent_runtime.settings import RuntimeSettings
from agent_runtime.tools import (
    ToolAmbiguousOutcomeError,
    ToolApprovalRequiredError,
    ToolDispatcher,
    ToolIdempotencyConflictError,
    ToolPolicyDeniedError,
    ToolSchemaValidationError,
)
from agent_runtime.tools.dispatcher import BUILTIN_TARGET
from agent_runtime.tools.receipts import RESULT_PURPOSE, ToolReceiptStore
from langgraph.checkpoint.base import empty_checkpoint
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.execution import LeaseIdentity
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.object_contracts import RunDataError
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.rls import set_rls_context
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from psycopg.types.json import Jsonb
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.runtime.execution.test_admission import (
    TEST_BUCKET,
    _seed_admission_fixture,
    _to_async_pg_url_obj,
)
from tests.integration.runtime.execution.test_tool_approval import (
    _decision_fault,
)
from tests.integration.runtime.execution.test_tool_approval import (
    approval_backends as approval_backends,  # noqa: PLC0414 - pytest fixture export
)

pytestmark = pytest.mark.integration

INTENT = {"toolKey": "lookup_test_item", "arguments": {"itemCode": "DEMO-01"}}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _seed(owner, redis_url, *, usage="allowed"):
    fx = _seed_admission_fixture(owner, redis_url)
    tenant, workspace, actor = (UUID(fx[k]) for k in ("t_a", "w_a1", "dev_a"))
    run, job, token, agent, tool, version, grant_id, parent = (uuid4() for _ in range(8))
    item = {"type": "string", "enum": ["DEMO-01"]}
    spec = {
        "schemaVersion": "2.0",
        "toolKey": INTENT["toolKey"],
        "kind": "builtin",
        "version": 1,
        "risk": "read",
        "executionConfig": {"builtinKey": INTENT["toolKey"], "timeoutMs": 100},
        "inputSchema": {
            "type": "object",
            "properties": {"itemCode": item},
            "required": ["itemCode"],
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {"itemCode": item, "available": {"type": "boolean"}},
            "required": ["itemCode", "available"],
            "additionalProperties": False,
        },
    }
    hashes = version_identity(spec, BUILTIN_TARGET)
    now = datetime.now(UTC)
    grant = ExecutionGrant(
        issuer="https://issuer.invalid",
        subject="fixture-creator",
        user_id=str(actor),
        tenant_id=str(tenant),
        workspace_id=str(workspace),
        run_id=str(run),
        parent_session_id=str(parent),
        parent_rotation_version=1,
        original_scopes=("run:start", "run:read", "tool:invoke"),
        granted_at=now.isoformat(),
        authority_expires_at=(now + timedelta(hours=2)).isoformat(),
        tool_pins=((str(version), str(grant_id), "developer", hashes["toolDigest"]),),
    )
    key = os.urandom(32)
    ciphertext, key_id, expires = encrypt_execution_grant(grant, key)
    with psycopg.connect(owner) as db:
        db.execute(
            """
            INSERT INTO catalog.tools (tenant_id,workspace_id,id,tool_key,display_name,kind)
            VALUES (%s,%s,%s,'lookup_test_item','Fixture lookup','builtin')
        """,
            (tenant, workspace, tool),
        )
        db.execute(
            """
            INSERT INTO catalog.tool_versions (tenant_id,workspace_id,id,tool_id,version,input_schema,
                output_schema,execution_config,risk,sha256)
            VALUES (%s,%s,%s,%s,1,%s,%s,%s,'read',%s)
        """,
            (
                tenant,
                workspace,
                version,
                tool,
                Jsonb(spec["inputSchema"]),
                Jsonb(spec["outputSchema"]),
                Jsonb(
                    {
                        "schemaVersion": "2.0",
                        "executionConfig": spec["executionConfig"],
                        "target": BUILTIN_TARGET,
                        "targetDigest": hashes["targetDigest"],
                    }
                ),
                hashes["toolDigest"],
            ),
        )
        db.execute(
            """
            INSERT INTO catalog.tool_grants (tenant_id,workspace_id,id,tool_id,principal_kind,
                principal_key,allowed_operation)
            VALUES (%s,%s,%s,%s,'role','developer','invoke')
        """,
            (tenant, workspace, grant_id, tool),
        )
        db.execute(
            """
            INSERT INTO catalog.agent_versions (tenant_id,workspace_id,id,agent_id,version,schema_version,
                frozen_spec,bundle_sha256,bundle_manifest,model_config_id,published_by)
            SELECT tenant_id,workspace_id,%s,agent_id,31,schema_version,frozen_spec,
                   bundle_sha256,bundle_manifest,model_config_id,published_by
            FROM catalog.agent_versions WHERE id=%s
        """,
            (agent, fx["av_ok"]),
        )
        db.execute(
            """
            INSERT INTO catalog.agent_tool_bindings (tenant_id,workspace_id,agent_version_id,
                tool_version_id,usage_mode) VALUES (%s,%s,%s,%s,%s)
        """,
            (tenant, workspace, agent, version, usage),
        )
        db.execute(
            "UPDATE catalog.agent_versions SET bindings_sealed_at=now() WHERE id=%s", (agent,)
        )
        db.execute(
            """
            INSERT INTO runtime.runs (tenant_id,workspace_id,id,agent_version_id,initiated_by,status,started_at,
                execution_deadline_at,execution_authority_ciphertext,execution_authority_key_id,
                authority_expires_at,tool_profile_revision,active_budget_seconds)
            VALUES (%s,%s,%s,%s,%s,'running',%s,%s,%s,%s,%s,'tool_action_v1',180)
        """,
            (
                tenant,
                workspace,
                run,
                agent,
                actor,
                now,
                now + timedelta(seconds=3780),
                ciphertext,
                key_id,
                expires,
            ),
        )
        db.execute(
            """
            INSERT INTO runtime.jobs (tenant_id,workspace_id,id,run_id,job_type,status,leased_until,
                leased_by,lease_token,attempt,max_attempts)
            VALUES (%s,%s,%s,%s,'run','leased',clock_timestamp()+interval '90 sec','fixture',%s,1,3)
        """,
            (tenant, workspace, job, run, token),
        )
    with redis.Redis.from_url(redis_url) as client:
        epoch = int(now.timestamp())
        client.set(
            f"auth:session:{parent}",
            json.dumps(
                {
                    "session_id": str(parent),
                    "user_id": str(actor),
                    "rotation_version": 1,
                    "issuer": grant.issuer,
                    "subject": grant.subject,
                    "created_at": epoch - 1800,
                    "idle_expires_at": epoch + 1800,
                    "absolute_expires_at": epoch + 7200,
                }
            ),
            ex=7200,
        )
    keys = ScopedRuntimeKeyResolver(
        {
            ("agent-runtime", tenant, workspace, "runtime_execution", key_id): key,
            ("agent-runtime", tenant, workspace, RESULT_PURPOSE, "tool-test"): os.urandom(32),
        }
    )
    lease = LeaseIdentity(str(tenant), str(workspace), str(job), str(run), "fixture", 1, str(token))
    return lease, grant, keys


@pytest.fixture
async def gateway(migrated_database, approval_backends, request):
    storage, redis_fixture = approval_backends
    owner, app_url = (migrated_database[name] for name in ("owner_url", "app_url"))
    redis_url = redis_fixture["url"]
    lease, grant, keys = _seed(owner, redis_url, usage=getattr(request, "param", "allowed"))
    engine = create_async_engine(_to_async_pg_url_obj(app_url))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    objects = S3SigV4ObjectStore(
        endpoint=storage["url"],
        access_key=storage["app_user"],
        secret_key=storage["app_secret"],
        bucket=TEST_BUCKET,
    )
    receipts = ToolReceiptStore(objects, keys, "tool-test")
    parents = RedisIngestSessionAuthority(redis_url)

    def make(authority=parents, receipt_store=receipts):
        return ToolDispatcher(
            sessions,
            environment="test",
            parents=authority,
            keys=keys,
            receipts=receipt_store,
            outbox=PostgresOutboxEventBus(sessions),
            builtin_stock={(UUID(lease.tenant_id), UUID(lease.workspace_id)): True},
        )

    tenant, workspace = UUID(lease.tenant_id), UUID(lease.workspace_id)
    process_config = {
        "app_url": app_url, "redis_url": redis_url,
        "object_store": {"endpoint": storage["url"], "access_key": storage["app_user"],
                         "secret_key": storage["app_secret"], "bucket": TEST_BUCKET},
        "keys": [(purpose, key_id, keys.resolve(
            service="agent-runtime", tenant_id=tenant, workspace_id=workspace,
            purpose=purpose, key_id=key_id,
        ).hex()) for purpose, key_id in (("runtime_execution", "key-exec-v1"), (RESULT_PURPOSE, "tool-test"))],
    }

    try:
        yield make, lease, grant, owner, redis_url, receipts, sessions, process_config
    finally:
        await objects.aclose()
        await engine.dispose()
        keys.close()


def _readback(owner, lease):
    with psycopg.connect(owner) as db:
        operations = db.execute(
            """
            SELECT id,status,dispatch_token,result_sha256 FROM runtime.tool_operations WHERE run_id=%s
        """,
            (lease.run_id,),
        ).fetchall()
        events = db.execute(
            """
            SELECT event_type,redacted_payload FROM runtime.run_events WHERE run_id=%s ORDER BY sequence
        """,
            (lease.run_id,),
        ).fetchall()
        outbox = db.execute(
            """
            SELECT count(*) FROM integration.outbox_events WHERE aggregate_id=%s
        """,
            (lease.run_id,),
        ).fetchone()[0]
    return operations, events, outbox


@pytest.mark.anyio
async def test_builtin_twelve_steps_and_durable_replay(gateway, caplog):
    make, lease, _, owner, _, _ = gateway[:6]
    with caplog.at_level(logging.INFO, logger="agent_runtime.tools.dispatcher"):
        first = await make().execute(lease, intent=INTENT)
    assert [
        record.gateway_step for record in caplog.records if hasattr(record, "gateway_step")
    ] == list(range(1, 13))
    assert first.to_wire() == {
        "operationId": str(first.operation_id),
        "status": "succeeded",
        "replayed": False,
        "output": {"itemCode": "DEMO-01", "available": True},
    }
    replay = await make().execute(lease, intent=INTENT)
    assert replay == replace(first, replayed=True)
    operations, events, outbox = _readback(owner, lease)
    assert len(operations) == 1 and operations[0][0:2] == (first.operation_id, "succeeded")
    assert operations[0][2] is not None and len(operations[0][3]) == 64
    assert events == [
        (
            f"run.tool_call_{state}",
            {
                "status": state,
                "toolOperationId": str(first.operation_id),
                "toolVersionId": events[0][1]["toolVersionId"],
            },
        )
        for state in ("requested", "completed")
    ]
    assert outbox == 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case", ["wrong_workspace", "wrong_token", "revoked", "unexpected_input", "invalid_type"]
)
async def test_builtin_denials_before_reservation(gateway, case):
    make, lease, grant, owner, redis_url, _ = gateway[:6]
    original = lease
    intent = INTENT
    error = ToolPolicyDeniedError
    if case == "wrong_workspace":
        lease = replace(lease, workspace_id=str(uuid4()))
    elif case == "wrong_token":
        lease = replace(lease, lease_token=str(uuid4()))
    elif case == "revoked":
        with redis.Redis.from_url(redis_url) as client:
            client.delete(f"auth:session:{grant.parent_session_id}")
    else:
        error = ToolSchemaValidationError
        args = (
            {"itemCode": True}
            if case == "invalid_type"
            else {"itemCode": "DEMO-01", "role": "admin"}
        )
        intent = {**INTENT, "arguments": args}
    with pytest.raises(error):
        await make().execute(lease, intent=intent)
    assert _readback(owner, original) == ([], [], 0)


@pytest.mark.anyio
@pytest.mark.parametrize("gateway", ["requires_approval"], indirect=True)
async def test_builtin_requires_trusted_approval(gateway):
    make, lease, _, owner, _, _ = gateway[:6]
    with pytest.raises(ToolApprovalRequiredError):
        await make().execute(lease, intent=INTENT)
    with pytest.raises(ToolApprovalRequiredError):
        await make().execute(lease, intent=INTENT, approval_id=uuid4())
    assert _readback(owner, lease) == ([], [], 0)


@pytest.mark.anyio
async def test_duplicate_builtin_claims_one_execution(gateway, monkeypatch):
    make, lease, _, owner, _, _ = gateway[:6]
    lookup = ToolDispatcher._lookup
    calls = []

    def count(config, scope):
        calls.append(scope["run"])
        return lookup(config, scope)

    monkeypatch.setattr(ToolDispatcher, "_lookup", staticmethod(count))
    start = asyncio.Event()

    async def worker():
        await start.wait()
        return await make().execute(lease, intent=INTENT)

    jobs = [asyncio.create_task(worker()) for _ in range(20)]
    start.set()
    outcomes = await asyncio.gather(*jobs, return_exceptions=True)
    assert len(calls) == 1
    assert (
        sum(not isinstance(result, BaseException) and not result.replayed for result in outcomes)
        == 1
    )
    denied = [result for result in outcomes if isinstance(result, BaseException)]
    assert all(
        isinstance(result, (ToolIdempotencyConflictError, ToolAmbiguousOutcomeError))
        for result in denied
    )
    operations, events, outbox = _readback(owner, lease)
    assert len(operations) == 1 and operations[0][1] == "succeeded"
    assert len(events) == outbox == 2


@pytest.mark.anyio
async def test_revocation_after_executing_commit_stops_lookup(gateway, monkeypatch):
    make, lease, grant, owner, redis_url, _ = gateway[:6]
    parents = RedisIngestSessionAuthority(redis_url)
    calls = 0

    class RevokeBeforeLookup:
        async def verify(self, binding):
            nonlocal calls
            calls += 1
            if calls == 3:
                assert _readback(owner, lease)[0][0][1] == "executing"
                with redis.Redis.from_url(redis_url) as client:
                    client.delete(f"auth:session:{grant.parent_session_id}")
            return await parents.verify(binding)

    def lookup(*_):
        pytest.fail("Revoked Tool authority must stop before lookup")

    monkeypatch.setattr(ToolDispatcher, "_lookup", staticmethod(lookup))
    with pytest.raises(ToolPolicyDeniedError):
        await make(RevokeBeforeLookup()).execute(lease, intent=INTENT)
    operations, events, outbox = _readback(owner, lease)
    assert calls == 3 and operations[0][1] == "executing"
    assert [item[0] for item in events] == ["run.tool_call_requested"]
    assert outbox == 1


@pytest.mark.anyio
async def test_invalid_builtin_output_never_publishes_success(gateway, monkeypatch):
    make, lease, _, owner, _, _ = gateway[:6]
    monkeypatch.setattr(
        ToolDispatcher,
        "_lookup",
        staticmethod(
            lambda *_: {"itemCode": "DEMO-01", "available": "untrusted fixture instruction"},
        ),
    )
    with pytest.raises(ToolSchemaValidationError):
        await make().execute(lease, intent=INTENT)
    operations, events, outbox = _readback(owner, lease)
    assert operations[0][1] == "failed" and operations[0][3] is None
    assert [item[0] for item in events] == ["run.tool_call_requested"]
    assert outbox == 1


@pytest.mark.anyio
@pytest.mark.parametrize("bad_end", [None, "missing", "pending", "wrong_digest"])
async def test_builtin_only_activates_result_with_verified_end(gateway, bad_end):
    make, lease, grant, owner_url, redis_url, receipts, sessions = gateway[:7]
    dispatcher = make()
    await dispatcher.execute(lease, intent=INTENT)

    @asynccontextmanager
    async def scoped(tenant, workspace, actor=None):
        async with sessions() as session, session.begin():
            await set_rls_context(session, tenant_id=tenant, workspace_id=workspace, user_id=actor)
            yield session

    settings = RuntimeSettings(environment="test", redis_url=redis_url)
    outbox = PostgresOutboxEventBus(sessions)
    state_owner = ExecutionStateOwner(session_factory=scoped, outbox_publisher=outbox, settings=settings)
    results = RunResultService(
        session_factory=scoped, object_store=receipts.objects, bucket=TEST_BUCKET, settings=settings,
    )
    data = RunDataService(object_store=receipts.objects, bucket=TEST_BUCKET)
    finalizer = ResultFinalizer(
        owner=state_owner, results=results, receipts=EncryptedResponseStore(
            store=receipts.objects, bucket=TEST_BUCKET, key_resolver=receipts.keys,
            primary_key_id="key-exec-v1",
        ),
    )
    principal = RuntimePrincipal(
        subject=grant.subject, user_id=grant.user_id, tenant_id=grant.tenant_id,
        workspace_id=grant.workspace_id, roles=("developer",), scopes=frozenset(grant.original_scopes),
        token_scopes=frozenset(grant.original_scopes), session_id=grant.parent_session_id,
        token_expires_at=datetime.fromisoformat(grant.authority_expires_at).timestamp(),
    )
    saver = PostgresCheckpointSaver(
        session_factory=scoped, keyring=CheckpointKeyring(os.urandom(32)),
    ).bind_lease(lease)
    intent = await finalizer.stage_builtin(
        gateway=dispatcher, data=data, principal=principal, lease=lease,
    )
    if bad_end == "wrong_digest":
        intent["receiptSha256"] = "0" * 64
    state = {
        "tenant_id": lease.tenant_id, "workspace_id": lease.workspace_id, "run_id": lease.run_id,
        "job_id": lease.job_id, "graph_revision": "tool_action_v1", "status": "completed",
        "finalization_intent": intent,
    }
    config = {"configurable": {"thread_id": build_thread_id(
        tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=str(lease.run_id),
    ), "checkpoint_ns": ""}}
    if bad_end != "missing":
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = state
        checkpoint["channel_versions"] = dict.fromkeys(state, 1)
        saved = await saver.aput(
            config, checkpoint, {"source": "update", "step": 0, "parents": {}},
            checkpoint["channel_versions"],
        )
        if bad_end == "pending":
            await saver.aput_writes(saved, [("resume_channel", "pending")], "fixture-task")
    if bad_end is not None:
        with pytest.raises(ValueError, match="END"):
            await finalizer.finalize_builtin(
                gateway=dispatcher, lease=lease, state=state, principal=principal, saver=saver,
            )
        with psycopg.connect(owner_url) as db:
            assert db.execute(
                "SELECT status,output_ref FROM runtime.runs WHERE id=%s", (lease.run_id,),
            ).fetchone() == ("running", None)
        return
    final = await finalizer.finalize_builtin(
        gateway=dispatcher, lease=lease, state=state, principal=principal, saver=saver,
    )
    assert final.terminal and final.disposition.value == "completed"
    public = await results.get_result(principal=principal, run_id=str(lease.run_id))
    assert public.outcome == "answer" and public.output.text == "DEMO-01 còn hàng."
    with psycopg.connect(owner_url) as db:
        assert db.execute(
            "SELECT count(*) FROM ops.model_reservations WHERE run_id=%s", (lease.run_id,),
        ).fetchone() == (0,)


def _receipt_replay_process():
    """Run the replay in a fresh interpreter with only scoped test configuration."""
    payload = json.load(sys.stdin)

    async def run():
        lease = LeaseIdentity(**payload["lease"])
        tenant, workspace = UUID(lease.tenant_id), UUID(lease.workspace_id)
        keys = ScopedRuntimeKeyResolver({
            ("agent-runtime", tenant, workspace, purpose, key_id): bytes.fromhex(key)
            for purpose, key_id, key in payload["keys"]
        })
        engine = create_async_engine(_to_async_pg_url_obj(payload["app_url"]))
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = S3SigV4ObjectStore(**payload["object_store"])
        try:
            dispatcher = ToolDispatcher(
                sessions, environment="test", parents=RedisIngestSessionAuthority(payload["redis_url"]),
                keys=keys, receipts=ToolReceiptStore(store, keys, "tool-test"),
                outbox=PostgresOutboxEventBus(sessions), builtin_stock={(tenant, workspace): False},
            )
            result = await dispatcher.execute(lease, intent=INTENT)
            print(json.dumps(result.to_wire()))
        finally:
            await engine.dispose()
            await store.aclose()
            keys.close()

    asyncio.run(run())


@pytest.mark.anyio
async def test_commit_ack_loss_replays_from_fresh_process(gateway, monkeypatch):
    make, lease, _, owner, _, _, _, process_config = gateway
    finish = ToolDispatcher._finish

    async def lose_ack(self, *args, **kwargs):
        await finish(self, *args, **kwargs)
        raise OSError("fixture lost receipt acknowledgement after commit")

    monkeypatch.setattr(ToolDispatcher, "_finish", lose_ack)
    with pytest.raises(OSError, match="after commit"):
        await make().execute(lease, intent=INTENT)
    token = uuid4()
    with psycopg.connect(owner) as db:
        db.execute("""
            UPDATE runtime.jobs SET attempt=attempt+1,leased_by='restart',lease_token=%s
            WHERE id=%s
        """, (token, lease.job_id))
    new_lease = replace(lease, leased_by="restart", attempt=lease.attempt + 1, lease_token=str(token))
    command = (
        "from tests.integration.runtime.execution.test_tool_dispatcher "
        "import _receipt_replay_process; _receipt_replay_process()"
    )
    root = Path(__file__).resolve().parents[4]
    child_env = os.environ.copy()
    child_env["PYTHONPATH"] = os.pathsep.join(
        entry for entry in (str(root / "scripts"), child_env.get("PYTHONPATH", "")) if entry
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-c", command, cwd=root, env=child_env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        output, stderr = await asyncio.wait_for(proc.communicate(json.dumps({
            **process_config, "lease": asdict(new_lease),
        }).encode()), timeout=45)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        for value in (
            _to_async_pg_url_obj(process_config["app_url"]).password,
            process_config["redis_url"],
            process_config["object_store"]["access_key"],
            process_config["object_store"]["secret_key"],
            *(key for _, _, key in process_config["keys"]),
        ):
            if value:
                detail = detail.replace(value, "[redacted]")
        pytest.fail(
            f"The isolated receipt reader process exited with code {proc.returncode}:\n"
            f"{detail or '(no stderr)'}",
            pytrace=False,
        )
    row = json.loads(output)
    assert row["replayed"] and row["output"] == {"itemCode": "DEMO-01", "available": True}
    operations, events, outbox = _readback(owner, lease)
    assert len(operations) == 1 and str(operations[0][0]) == row["operationId"]
    assert len(events) == outbox == 2


@pytest.mark.anyio
async def test_audit_failure_leaves_staged_receipt_unpublished(gateway):
    make, lease, _, owner, _, _, _, _ = gateway
    with (
        _decision_fault(owner, UUID(lease.tenant_id), "audit"),
        pytest.raises(DBAPIError, match="fixture decision write failure"),
    ):
        await make().execute(lease, intent=INTENT)
    operations, events, outbox = _readback(owner, lease)
    assert operations[0][1] == "executing" and operations[0][3] is None
    assert [item[0] for item in events] == ["run.tool_call_requested"] and outbox == 1
    with pytest.raises(ToolAmbiguousOutcomeError):
        await make().execute(lease, intent=INTENT)


@pytest.mark.anyio
async def test_receipt_denies_revocation_and_corrupt_pointer(gateway, migrated_database):
    make, lease, grant, owner, redis_url, _, _, _ = gateway
    result = await make().execute(lease, intent=INTENT)
    with psycopg.connect(migrated_database["app_url"]) as app:
        for workspace, expected in ((None, 0), (uuid4(), 0), (lease.workspace_id, 1)):
            app.execute("SELECT set_config('app.tenant_id', %s, true)", (lease.tenant_id,))
            app.execute("SELECT set_config('app.workspace_id', %s, true)", (str(workspace or ""),))
            assert app.execute(
                "SELECT count(*) FROM runtime.tool_operations WHERE id=%s", (result.operation_id,),
            ).fetchone() == (expected,)
    with psycopg.connect(owner) as db:
        db.execute(
            "UPDATE runtime.tool_operations SET result_sha256=%s WHERE id=%s",
            ("a" * 64, result.operation_id),
        )
    with pytest.raises(RunDataError):
        await make().execute(lease, intent=INTENT)
    with redis.Redis.from_url(redis_url) as client:
        client.delete(f"auth:session:{grant.parent_session_id}")
    with pytest.raises(ToolPolicyDeniedError):
        await make().execute(lease, intent=INTENT)
    assert len(_readback(owner, lease)[1]) == 2
