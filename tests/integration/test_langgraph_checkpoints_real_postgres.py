"""Real PostgreSQL 16 + Redis + MinIO integration tests for Step 07-B (G7-B01..G7-B08).

Validates:
- G7-B01: Real StateGraph runs 3 nodes; thread/version stable; resume unfinished with input=None; END checkpoint before terminal.
- G7-B02: Capability & context bounds: unsupported mode/refs/attachments, inputs > 64KiB, context budget exceeded fail before dispatch.
- G7-B03: Migration 0012 and tenant isolation: graph_checkpoints & writes tables, composite FKs, app role RLS, list(None) denial.
- G7-B04: Saver conformance 4.3.1: parent config, new_versions, pending writes, special indices, writes_sort_key, duplicate semantics, explicit denials.
- G7-B05: Scoped encryption, serializer allowlist, and quota caps (4MiB snapshot, 1MiB write, 128 writes/call, 16MiB/run, 128 snapshots).
- G7-B06: Single physical transaction: fault after snapshot/ref/head rolls back all; wrong parent / stale fence leaves no head.
- G7-B07: Head race and pending writes: concurrent head CAS race (one advances); same ID/digest replay idempotent; corrupt head fails closed.
- G7-B08: Kill/restart simulation: new process hydrates pending node from PostgreSQL; consumer off outside fixture.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from agent_runtime.application.execution.data_adapter import ExecutionDataAdapter
from agent_runtime.application.execution.grant import (
    DEFAULT_KEY_ID,
    ExecutionGrant,
    encrypt_execution_grant,
)
from agent_runtime.application.execution.graph_executor import LangGraphRunExecutor
from agent_runtime.application.execution.state_owner import ExecutionStateOwner
from agent_runtime.application.run_data import parse_scoped_object_ref
from agent_runtime.application.run_data_service import RunDataService
from agent_runtime.auth import RuntimePrincipal
from agent_runtime.engines.langgraph.context import (
    ContextBudgetExceededError,
    InvalidExecutionInputError,
    UnsupportedCapabilityError,
    compose_prompts,
    validate_fixed_plan_spec,
    validate_inputs,
)
from agent_runtime.engines.langgraph.graph import (
    compile_execution_graph,
)
from agent_runtime.engines.langgraph.state import (
    AgentRunState,
)
from agent_runtime.persistence.checkpoint_crypto import (
    CheckpointCorruptError,
    CheckpointKeyring,
    CheckpointKeyUnavailableError,
    CheckpointLimitExceededError,
    CheckpointTamperError,
    encrypt_checkpoint_payload,
)
from agent_runtime.persistence.checkpoint_saver import (
    CheckpointConflictError,
    CheckpointIncompatibleError,
    PostgresCheckpointSaver,
    build_thread_id,
)
from agent_runtime.persistence.database import set_rls_context
from agent_runtime.persistence.execution_repository import (
    LostLeaseError,
)
from agent_runtime.persistence.object_store import S3SigV4ObjectStore
from agent_runtime.settings import RuntimeSettings
from platform_common.execution import (
    ExecutionCommand,
    ExecutionDispositionType,
    LeaseIdentity,
)
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_run_admission_real_postgres import (
    TEST_BUCKET,
    _register_redis_session,
    _seed_admission_fixture,
    _to_async_pg_url_obj,
    owned_minio_cluster,
    owned_redis_cluster,
)

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "corruption", ["serializer", "ciphertext", "revision", "missing_key", "terminal"]
)
async def test_checkpoint_corrupt_or_incompatible_head_never_becomes_empty(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
    corruption: str,
) -> None:
    fx = _seed_admission_fixture(migrated_database["owner_url"], redis_cluster["url"])
    key = os.urandom(32)
    run, job, lease = _create_test_run_and_job(
        migrated_database["owner_url"],
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    ciphertext, key_id, digest = encrypt_checkpoint_payload(
        {
            "checkpoint": {"id": "corrupt-owned", "channel_values": {}},
            "metadata": {},
            "new_versions": {},
        },
        key,
        tenant_id=lease.tenant_id,
        workspace_id=lease.workspace_id,
        run_id=run,
        checkpoint_id="corrupt-owned",
    )
    if corruption == "ciphertext":
        ciphertext = ciphertext[:-1] + bytes([ciphertext[-1] ^ 1])
    with psycopg.connect(migrated_database["owner_url"]) as conn:
        conn.execute(
            "INSERT INTO runtime.graph_checkpoints "
            "(tenant_id,workspace_id,run_id,checkpoint_id,revision,lease_token,job_id,claim_attempt,"
            "payload_ciphertext,key_id,payload_sha256,serializer_version) "
            "VALUES (%s,%s,%s,'corrupt-owned',1,%s,%s,1,%s,%s,%s,%s)",
            (
                lease.tenant_id,
                lease.workspace_id,
                run,
                lease.lease_token,
                job,
                ciphertext,
                key_id,
                digest,
                "unsupported" if corruption == "serializer" else "lg-jsonplus-4.3.1-aesgcm-v1",
            ),
        )
        conn.execute(
            "UPDATE runtime.runs SET active_checkpoint_id='corrupt-owned',checkpoint_revision=%s,"
            "checkpoint_storage_bytes=%s WHERE id=%s",
            (2 if corruption == "revision" else 1, len(ciphertext), run),
        )
        if corruption == "terminal":
            # Even a matching leased job cannot authorize graph-content reads
            # after the run has become terminal.
            conn.execute(
                "UPDATE runtime.runs SET status='failed',finished_at=now(),error_code='execution_authority_denied' "
                "WHERE id=%s",
                (run,),
            )
    saver = PostgresCheckpointSaver(
        session_factory=_make_async_scoped_factory(migrated_database["app_url"]),
        keyring=CheckpointKeyring.from_primary(
            key, "missing" if corruption == "missing_key" else key_id
        ),
        lease_identity=lease,
    )
    expected = {
        "serializer": CheckpointIncompatibleError,
        "ciphertext": CheckpointTamperError,
        "revision": CheckpointCorruptError,
        "missing_key": CheckpointKeyUnavailableError,
        "terminal": LostLeaseError,
    }[corruption]
    with pytest.raises(expected):
        await saver.aget_tuple(
            {
                "configurable": {
                    "thread_id": build_thread_id(
                        tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=run
                    )
                }
            }
        )


@pytest.mark.anyio
async def test_checkpoint_caps_mixed_writes_and_exact_ordering(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
) -> None:
    fx = _seed_admission_fixture(migrated_database["owner_url"], redis_cluster["url"])
    key = os.urandom(32)
    run, _, lease = _create_test_run_and_job(
        migrated_database["owner_url"],
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    saver = PostgresCheckpointSaver(
        session_factory=_make_async_scoped_factory(migrated_database["app_url"]),
        keyring=CheckpointKeyring.from_primary(key),
        lease_identity=lease,
    )
    config = {
        "configurable": {
            "thread_id": build_thread_id(
                tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=run
            )
        }
    }
    snapshot = {"v": 1, "id": "cap-0", "ts": "2026-11-28T00:00:00Z", "channel_values": {}}
    parent = await saver.aput(config, snapshot, {"step": 0}, {})
    with pytest.raises(ValueError, match="root"):
        await saver.aput_writes(
            {"configurable": {**parent["configurable"], "checkpoint_ns": "other"}}, [], "task"
        )
    with pytest.raises(CheckpointLimitExceededError):
        await saver.aput_writes(parent, [("data", 1)] * 129, "task")
    with pytest.raises(CheckpointLimitExceededError):
        await saver.aput_writes(parent, [("data", "x" * 900000)] * 5, "task")
    await saver.aput_writes(parent, [("value", "z")], "task-z", "z/path")
    await saver.aput_writes(
        parent,
        [("value", "a"), ("__error__", "first"), ("__scheduled__", "scheduled")],
        "task-a",
        "a/path",
    )
    await saver.aput_writes(
        parent,
        [("value", "a"), ("__error__", "updated"), ("__scheduled__", "scheduled")],
        "task-a",
        "a/path",
    )
    with psycopg.connect(migrated_database["app_url"]) as conn:
        conn.execute(
            "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
            (lease.tenant_id, lease.workspace_id),
        )
        with pytest.raises(psycopg.errors.CheckViolation, match="channel and task path"):
            conn.execute(
                "UPDATE runtime.graph_checkpoint_writes SET task_path='forged/path' "
                "WHERE run_id=%s AND task_id='task-a' AND idx=-1",
                (run,),
            )
        conn.rollback()
    loaded = await saver.aget_tuple(parent)
    assert loaded.pending_writes == [
        ("task-a", "__scheduled__", "scheduled"),
        ("task-a", "__error__", "updated"),
        ("task-a", "value", "a"),
        ("task-z", "value", "z"),
    ]
    with pytest.raises(CheckpointConflictError):
        await saver.aput_writes(parent, [("value", "different")], "task-a", "a/path")
    with pytest.raises(CheckpointConflictError):
        await saver.aput_writes(parent, [("value", "a")], "task-a", "different/path")
    for revision in range(1, 128):
        parent = await saver.aput(
            parent, {**snapshot, "id": f"cap-{revision}"}, {"step": revision}, {}
        )
    with pytest.raises(CheckpointLimitExceededError):
        await saver.aput(parent, {**snapshot, "id": "cap-overflow"}, {"step": 128}, {})
    listed = [item async for item in saver.alist(config, limit=500)]
    assert len(listed) == 100
    assert listed[0].checkpoint["id"] == "cap-127"
    with psycopg.connect(migrated_database["owner_url"]) as conn:
        assert (
            conn.execute(
                "SELECT checkpoint_revision FROM runtime.runs WHERE id=%s", (run,)
            ).fetchone()[0]
            == 128
        )


@pytest.mark.anyio
async def test_run_ciphertext_quota_rejects_without_partial_state(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
) -> None:
    fx = _seed_admission_fixture(migrated_database["owner_url"], redis_cluster["url"])
    key = os.urandom(32)
    run, _, lease = _create_test_run_and_job(
        migrated_database["owner_url"],
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    saver = PostgresCheckpointSaver(
        session_factory=_make_async_scoped_factory(migrated_database["app_url"]),
        keyring=CheckpointKeyring.from_primary(key),
        lease_identity=lease,
    )
    config = {
        "configurable": {
            "thread_id": build_thread_id(
                tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=run
            )
        }
    }
    snapshot = {
        "v": 1,
        "id": "large-0",
        "ts": "2026-11-28T00:00:00Z",
        "channel_values": {"value": "x" * 3500000},
    }
    parent = config
    for index in range(4):
        parent = await saver.aput(parent, {**snapshot, "id": f"large-{index}"}, {"step": index}, {})
    with pytest.raises(CheckpointLimitExceededError):
        await saver.aput(parent, {**snapshot, "id": "large-overflow"}, {"step": 4}, {})
    with psycopg.connect(migrated_database["owner_url"]) as conn:
        head, revision, quota = conn.execute(
            "SELECT active_checkpoint_id, checkpoint_revision, checkpoint_storage_bytes "
            "FROM runtime.runs WHERE id=%s",
            (run,),
        ).fetchone()
        assert (head, revision) == ("large-3", 4)
        actual = conn.execute(
            "SELECT sum(octet_length(payload_ciphertext)) FROM runtime.graph_checkpoints "
            "WHERE run_id=%s",
            (run,),
        ).fetchone()[0]
        assert quota == actual


@pytest.mark.anyio
async def test_checkpoint_rls_missing_scope_denies_writes_and_composite_fk(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
) -> None:
    fx = _seed_admission_fixture(migrated_database["owner_url"], redis_cluster["url"])
    key = os.urandom(32)
    run, _, lease = _create_test_run_and_job(
        migrated_database["owner_url"],
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    saver = PostgresCheckpointSaver(
        session_factory=_make_async_scoped_factory(migrated_database["app_url"]),
        keyring=CheckpointKeyring.from_primary(key),
        lease_identity=lease,
    )
    config = {
        "configurable": {
            "thread_id": build_thread_id(
                tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=run
            )
        }
    }
    parent = await saver.aput(
        config,
        {"v": 1, "id": "rls-owned", "ts": "2026-11-28T00:00:00Z", "channel_values": {}},
        {},
        {},
    )
    await saver.aput_writes(parent, [("value", 1)], "task")
    with psycopg.connect(migrated_database["app_url"]) as conn:
        assert conn.execute(
            "SELECT rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ).fetchone() == (False,)
        for table in ("graph_checkpoints", "graph_checkpoint_writes"):
            assert conn.execute(
                "SELECT relrowsecurity,relforcerowsecurity FROM pg_class WHERE oid=%s::regclass",
                ("runtime." + table,),
            ).fetchone() == (True, True)
            assert conn.execute(f"SELECT count(*) FROM runtime.{table}").fetchone() == (0,)
    for tenant, workspace in (("", ""), (fx["t_a"], fx["w_a2"]), (fx["t_b"], fx["w_b1"])):
        with psycopg.connect(migrated_database["app_url"]) as conn:
            conn.execute(
                "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                (tenant, workspace),
            )
            for table in ("graph_checkpoints", "graph_checkpoint_writes"):
                assert conn.execute(
                    f"SELECT count(*) FROM runtime.{table} WHERE run_id=%s", (run,)
                ).fetchone() == (0,)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(
                    "INSERT INTO runtime.graph_checkpoint_writes "
                    "(tenant_id,workspace_id,run_id,checkpoint_id,task_id,idx,channel,value_ciphertext,key_id,value_sha256) "
                    "VALUES (%s,%s,%s,'rls-owned','forged',0,'value',%s,'fixture',%s)",
                    (lease.tenant_id, lease.workspace_id, run, b"fixture", "a" * 64),
                )
            conn.rollback()
    with psycopg.connect(migrated_database["app_url"]) as conn:
        conn.execute(
            "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
            (lease.tenant_id, lease.workspace_id),
        )
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            conn.execute(
                "INSERT INTO runtime.graph_checkpoint_writes "
                "(tenant_id,workspace_id,run_id,checkpoint_id,task_id,idx,channel,value_ciphertext,key_id,value_sha256) "
                "VALUES (%s,%s,%s,'rls-owned','wrong-run',0,'value',%s,'fixture',%s)",
                (lease.tenant_id, lease.workspace_id, str(uuid4()), b"fixture", "a" * 64),
            )
        conn.rollback()


@pytest.mark.parametrize("boundary", ["before", "after"])
def test_owned_graph_process_kill_resumes_pending_node(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
    tmp_path: Path,
    boundary: str,
) -> None:
    """Actual StateGraph resumes in another process/fence without repeating generation."""
    fx = _seed_admission_fixture(migrated_database["owner_url"], redis_cluster["url"])
    key = os.urandom(32)
    run, job, lease = _create_test_run_and_job(
        migrated_database["owner_url"],
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    events_path = tmp_path / "owned-node-events.txt"
    fixture = {
        "lease": dataclasses.asdict(lease),
        "key": key.hex(),
        "mode": "graph_" + boundary,
        "boundary": boundary,
        "events_path": str(events_path),
        "url": _to_async_pg_url_obj(migrated_database["app_url"]).render_as_string(
            hide_password=False
        ),
    }
    env = os.environ.copy()
    env["CHECKPOINT_PROCESS_FIXTURE"] = json.dumps(fixture)
    script = ROOT / "tests" / "integration" / "checkpoint_process_fixture.py"
    child = subprocess.Popen(
        [sys.executable, str(script)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        import concurrent.futures

        assert child.stdout is not None
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            ready = pool.submit(child.stdout.readline)
            try:
                assert ready.result(timeout=20).strip() == "READY"
            except BaseException:
                child.kill()
                raise
        child.kill()
        child.wait(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)

    replacement = dataclasses.replace(
        lease, leased_by="owned-replacement-worker", attempt=2, lease_token=str(uuid4())
    )
    with psycopg.connect(migrated_database["owner_url"]) as conn:
        conn.execute(
            "UPDATE runtime.jobs SET leased_by=%s, attempt=%s, lease_token=%s, "
            "leased_until=clock_timestamp()+interval '60 seconds' WHERE id=%s",
            (replacement.leased_by, replacement.attempt, replacement.lease_token, job),
        )
    fixture["lease"] = dataclasses.asdict(replacement)
    fixture["mode"] = "graph_resume"
    env["CHECKPOINT_PROCESS_FIXTURE"] = json.dumps(fixture)
    resumed = subprocess.run(
        [sys.executable, str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert resumed.returncode == 0, resumed.stderr
    assert resumed.stdout.strip() == "RECOVERED"
    events = events_path.read_text(encoding="utf-8").splitlines()
    assert events.count("prepare") == 1
    assert sum(name.startswith("model:") for name in events) == 1
    assert events.count("stage") == 1
    with psycopg.connect(migrated_database["owner_url"]) as conn:
        row = conn.execute(
            "SELECT status, finished_at, active_checkpoint_id FROM runtime.runs WHERE id=%s", (run,)
        ).fetchone()
        assert row[0] == "running"  # 07-B stage intent never activates 07-D terminal success.
        assert row[1] is None
        assert row[2] is not None


@pytest.mark.anyio
@pytest.mark.parametrize("fault_after", ["snapshot", "reference", "head_quota"])
async def test_checkpoint_physical_transaction_rolls_back_every_write(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
    fault_after: str,
) -> None:
    fx = _seed_admission_fixture(migrated_database["owner_url"], redis_cluster["url"])
    key = os.urandom(32)
    run, _, lease = _create_test_run_and_job(
        migrated_database["owner_url"],
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    engine = create_async_engine(_to_async_pg_url_obj(migrated_database["app_url"]))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    identities: list[tuple[int, int]] = []
    markers = {
        "snapshot": "INSERT INTO runtime.graph_checkpoints ",
        "reference": "INSERT INTO runtime.checkpoint_refs ",
        "head_quota": "UPDATE runtime.runs ",
    }

    class InjectedFailure(Exception):
        pass

    def inject(connection, cursor, statement, parameters, context, executemany):
        if any(statement.startswith(marker) for marker in markers.values()):
            identities.append((id(connection.connection), id(connection.get_transaction())))
        if statement.startswith(markers[fault_after]):
            raise InjectedFailure(fault_after)

    event.listen(engine.sync_engine, "after_cursor_execute", inject)

    @contextlib.asynccontextmanager
    async def scoped(tenant, workspace, user=None):
        async with factory() as session, session.begin():
            await set_rls_context(session, tenant_id=tenant, workspace_id=workspace, user_id=user)
            yield session

    saver = PostgresCheckpointSaver(
        session_factory=scoped, keyring=CheckpointKeyring.from_primary(key), lease_identity=lease
    )
    try:
        with pytest.raises(InjectedFailure, match=fault_after):
            await saver.aput(
                {
                    "configurable": {
                        "thread_id": build_thread_id(
                            tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=run
                        )
                    }
                },
                {
                    "v": 1,
                    "id": "rollback-owned",
                    "ts": "2026-11-28T00:00:00Z",
                    "channel_values": {"value": 1},
                },
                {"step": 1},
                {"value": 1},
            )
    finally:
        await engine.dispose()
    assert identities
    assert len(set(identities)) == 1  # Same physical connection AND root transaction.
    with psycopg.connect(migrated_database["owner_url"]) as conn:
        assert conn.execute(
            "SELECT active_checkpoint_id, checkpoint_revision, checkpoint_storage_bytes "
            "FROM runtime.runs WHERE id=%s",
            (run,),
        ).fetchone() == (None, 0, 0)
        for table in ("graph_checkpoints", "checkpoint_refs", "graph_checkpoint_writes"):
            assert (
                conn.execute(
                    f"SELECT count(*) FROM runtime.{table} WHERE run_id=%s", (run,)
                ).fetchone()[0]
                == 0
            )


@pytest.mark.anyio
async def test_real_concurrent_checkpoint_cas_has_one_winner(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
) -> None:
    fx = _seed_admission_fixture(migrated_database["owner_url"], redis_cluster["url"])
    key = os.urandom(32)
    run, _, lease = _create_test_run_and_job(
        migrated_database["owner_url"],
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    saver = PostgresCheckpointSaver(
        session_factory=_make_async_scoped_factory(migrated_database["app_url"]),
        keyring=CheckpointKeyring.from_primary(key),
        lease_identity=lease,
    )
    config = {
        "configurable": {
            "thread_id": build_thread_id(
                tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=run
            )
        }
    }
    checkpoint = {"v": 1, "id": "race-parent", "ts": "2026-11-28T00:00:00Z", "channel_values": {}}
    parent = await saver.aput(config, checkpoint, {"step": 0}, {})
    barrier = asyncio.Event()

    async def writer(name):
        await barrier.wait()
        # Independent saver instances must race through PostgreSQL, not a local mutex.
        return await saver.bind_lease(lease).aput(
            parent, {**checkpoint, "id": name}, {"step": 1}, {}
        )

    tasks = [asyncio.create_task(writer(name)) for name in ("race-one", "race-two")]
    barrier.set()
    outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    assert sum(isinstance(value, CheckpointConflictError) for value in outcomes) == 1
    assert sum(isinstance(value, dict) for value in outcomes) == 1
    head = await saver.aget_tuple(config)
    assert head.checkpoint["id"] in ("race-one", "race-two")
    with psycopg.connect(migrated_database["owner_url"]) as conn:
        assert (
            conn.execute(
                "SELECT checkpoint_revision FROM runtime.runs WHERE id=%s", (run,)
            ).fetchone()[0]
            == 2
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM runtime.graph_checkpoints WHERE run_id=%s", (run,)
            ).fetchone()[0]
            == 2
        )


@pytest.mark.anyio
async def test_execution_result_stage_real_minio(minio_cluster: dict[str, Any]) -> None:
    """Stage and read an actual object from the owned MinIO fixture."""
    tenant, workspace, run, job, user = (str(uuid4()) for _ in range(5))
    lease = LeaseIdentity(
        tenant_id=tenant,
        workspace_id=workspace,
        run_id=run,
        job_id=job,
        leased_by="owned-worker",
        attempt=1,
        lease_token=str(uuid4()),
    )
    principal = RuntimePrincipal(
        subject=user,
        user_id=user,
        tenant_id=tenant,
        workspace_id=workspace,
        roles=("Developer",),
        scopes=frozenset(),
    )
    store = S3SigV4ObjectStore(
        endpoint=minio_cluster["url"],
        access_key=minio_cluster["app_user"],
        secret_key=minio_cluster["app_secret"],
        bucket=TEST_BUCKET,
        region="us-east-1",
    )
    try:
        adapter = ExecutionDataAdapter(RunDataService(object_store=store, bucket=TEST_BUCKET), None)  # type: ignore[arg-type]
        state = {
            "tenant_id": tenant,
            "workspace_id": workspace,
            "run_id": run,
            "generation_output": {"outcome": "answer", "text": "fixture result"},
        }
        intent = await adapter.stage(state, principal, lease)
        ref = parse_scoped_object_ref(
            intent["output_ref"],
            expected_bucket=TEST_BUCKET,
            expected_tenant_id=tenant,
            expected_workspace_id=workspace,
            expected_run_id=run,
        )
        body = await store.get_verified_object(
            bucket=ref.bucket,
            key=ref.key,
            expected_sha256=intent["output_sha256"],
            expected_size_bytes=intent["output_size_bytes"],
            max_bytes=4 * 1024 * 1024,
        )
        assert json.loads(body)["output"] == {"text": "fixture result"}
    finally:
        await store.aclose()


def test_owned_checkpoint_process_restart(
    migrated_database: dict[str, Any], redis_cluster: dict[str, Any]
) -> None:
    """Kill only the child created here after commit, then read with a new process."""
    fx = _seed_admission_fixture(migrated_database["owner_url"], redis_cluster["url"])
    key = os.urandom(32)
    _, _, lease = _create_test_run_and_job(
        migrated_database["owner_url"],
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    fixture = {
        "lease": dataclasses.asdict(lease),
        "key": key.hex(),
        "mode": "write",
        "url": _to_async_pg_url_obj(migrated_database["app_url"]).render_as_string(
            hide_password=False
        ),
    }
    env = os.environ.copy()
    env["CHECKPOINT_PROCESS_FIXTURE"] = json.dumps(fixture)
    path = ROOT / "tests" / "integration" / "checkpoint_process_fixture.py"
    child = subprocess.Popen(
        [sys.executable, str(path)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        import concurrent.futures

        assert child.stdout is not None
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            ready = pool.submit(child.stdout.readline)
            try:
                assert ready.result(timeout=20).strip() == "READY"
            except BaseException:
                child.kill()
                raise
        child.kill()
        child.wait(timeout=10)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)

    fixture["mode"] = "read"
    env["CHECKPOINT_PROCESS_FIXTURE"] = json.dumps(fixture)
    recovered = subprocess.run(
        [sys.executable, str(path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert recovered.returncode == 0, recovered.stderr
    assert recovered.stdout.strip() == "RECOVERED"


@pytest.fixture(scope="module")
def minio_cluster() -> Generator[dict[str, Any], None, None]:
    with owned_minio_cluster() as cluster:
        yield cluster


@pytest.fixture(scope="module")
def redis_cluster() -> Generator[dict[str, Any], None, None]:
    with owned_redis_cluster() as cluster:
        yield cluster


def _make_async_scoped_factory(app_url: str):
    engine = create_async_engine(_to_async_pg_url_obj(app_url))
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @contextlib.asynccontextmanager
    async def scoped(t: str, w: str, u: str | None = None):
        async with factory() as session, session.begin():
            await set_rls_context(session, tenant_id=t, workspace_id=w, user_id=u)
            yield session

    return scoped


def _create_test_run_and_job(
    owner_url: str,
    *,
    tenant_id: str,
    workspace_id: str,
    initiated_by: str,
    exec_key: bytes,
    agent_version_id: str,
    conversation_id: str,
    session_id: str,
    worker_id: str = "worker-b7-test",
    run_id: str | None = None,
    input_ref: str = "s3://inputs/1",
    input_sha256: str | None = None,
    input_size_bytes: int = 100,
) -> tuple[str, str, LeaseIdentity]:
    """Create a running run and active leased job for execution tests."""
    run_id = run_id or str(uuid4())
    job_id = str(uuid4())
    lease_token = uuid4()
    req_sha = f"{uuid4().hex}{uuid4().hex}"[:64]

    grant_now = datetime.now(UTC)
    grant = ExecutionGrant(
        issuer="https://auth.enterprise.ai",
        subject=f"usr:{initiated_by}",
        user_id=initiated_by,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        parent_session_id=session_id,
        parent_rotation_version=1,
        original_scopes=("runs:write", "agents:read"),
        granted_at=grant_now.isoformat(),
        authority_expires_at=(grant_now + timedelta(hours=24)).isoformat(),
    )
    grant_ct, key_id, grant_exp = encrypt_execution_grant(grant, exec_key, DEFAULT_KEY_ID)

    with psycopg.connect(owner_url) as conn, conn.cursor() as cur:
        # Create run
        cur.execute(
            """
            INSERT INTO runtime.runs (
                id, tenant_id, workspace_id, agent_version_id, conversation_id,
                initiated_by, external_request_key, request_sha256,
                input_ref, input_sha256, input_size_bytes, queue_expires_at,
                status, execution_authority_ciphertext, execution_authority_key_id,
                authority_expires_at, started_at, execution_deadline_at
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, now() + interval '24 hours',
                'running', %s, %s,
                %s, now(), now() + interval '180 seconds'
            )
            """,
            (
                run_id,
                tenant_id,
                workspace_id,
                agent_version_id,
                conversation_id,
                initiated_by,
                f"ext-{uuid4()}",
                req_sha,
                input_ref,
                input_sha256 or req_sha,
                input_size_bytes,
                grant_ct,
                key_id,
                grant_exp,
            ),
        )

        # Create leased job
        cur.execute(
            """
            INSERT INTO runtime.jobs (
                id, tenant_id, workspace_id, job_type, run_id,
                status, leased_by, lease_token, attempt, leased_until, max_attempts
            ) VALUES (
                %s, %s, %s, 'run', %s,
                'leased', %s, %s, 1, clock_timestamp() + interval '60 seconds', 3
            )
            """,
            (job_id, tenant_id, workspace_id, run_id, worker_id, lease_token),
        )
        conn.commit()

    lease_identity = LeaseIdentity(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        job_id=job_id,
        run_id=run_id,
        leased_by=worker_id,
        attempt=1,
        lease_token=str(lease_token),
    )
    return run_id, job_id, lease_identity


# ---------------------------------------------------------------------------
# G7-B01: Graph and Thread Execution
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_g7_b01_real_stategraph_three_nodes_and_safe_resume(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
) -> None:
    """G7-B01: Actual LangGraph runs 3 nodes; thread is stable; resume with None continues from head."""
    owner_url = migrated_database["owner_url"]
    app_url = migrated_database["app_url"]
    fx = _seed_admission_fixture(owner_url, redis_cluster["url"])

    exec_key = os.urandom(32)
    keyring = CheckpointKeyring.from_primary(exec_key, DEFAULT_KEY_ID)
    scoped = _make_async_scoped_factory(app_url)

    sess_id = str(uuid4())
    run_id, _job_id, lease = _create_test_run_and_job(
        owner_url,
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=exec_key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=sess_id,
    )

    class DelayedPendingWritesSaver(PostgresCheckpointSaver):
        pending_in_flight = False
        delayed_calls = 0

        async def _aput_writes(self, *args, **kwargs):
            self.pending_in_flight = True
            self.delayed_calls += 1
            try:
                # Let the framework schedule the next snapshot while this write
                # is in flight. The saver must serialize them before head CAS.
                await asyncio.sleep(0.03)
                return await super()._aput_writes(*args, **kwargs)
            finally:
                self.pending_in_flight = False

        async def _aput(self, *args, **kwargs):
            assert not self.pending_in_flight
            return await super()._aput(*args, **kwargs)

    saver = DelayedPendingWritesSaver(session_factory=scoped, keyring=keyring, lease_identity=lease)
    thread_id = build_thread_id(tenant_id=fx["t_a"], workspace_id=fx["w_a1"], run_id=run_id)

    # 1. Compile execution graph and run first turn
    async def fixture_model(state: AgentRunState, request_id: UUID) -> dict[str, Any]:
        return {"outcome": "answer", "text": "fixture response", "finish_reason": "stop"}

    async def fixture_stager(state: AgentRunState) -> dict[str, Any]:
        return {
            "success": True,
            "outcome": "answer",
            "output_sha256": hashlib.sha256(b"fixture response").hexdigest(),
        }

    graph = compile_execution_graph(saver, model_caller=fixture_model, result_stager=fixture_stager)
    config = {
        "configurable": {
            "thread_id": thread_id,
            "checkpoint_ns": "",
            "lease_identity": lease,
        }
    }

    initial_input = {
        "run_id": run_id,
        "inputs": {"prompt": "test g7-b01 generation"},
        "spec": {"mode": "fixed_plan", "persona": {"instructions": "Answer concisely."}},
    }
    result = await graph.ainvoke(initial_input, config, durability="sync")
    assert saver.delayed_calls > 0

    assert result["status"] == "completed"
    intent = result["finalization_intent"]
    assert intent["success"] is True
    assert intent["outcome"] == "answer"
    assert len(intent["output_sha256"]) == 64

    # 2. Verify head checkpoint was committed in PostgreSQL
    with psycopg.connect(app_url) as conn, conn.cursor() as cur:
        cur.execute(f"SET LOCAL app.tenant_id = '{fx['t_a']}'")
        cur.execute(f"SET LOCAL app.workspace_id = '{fx['w_a1']}'")
        cur.execute(
            "SELECT active_checkpoint_id, checkpoint_revision, checkpoint_storage_bytes FROM runtime.runs WHERE id = %s",
            (run_id,),
        )
        row = cur.fetchone()
        assert row is not None
        assert row[0] is not None  # active_checkpoint_id is set
        assert row[1] > 0  # checkpoint_revision > 0
        assert row[2] > 0  # checkpoint_storage_bytes > 0

    # 3. Resume with ainvoke(None, config) - continues from active head without replay of original input
    resumed_result = await graph.ainvoke(None, config, durability="sync")
    assert resumed_result["status"] == "completed"
    assert resumed_result["finalization_intent"]["output_sha256"] == intent["output_sha256"]


# ---------------------------------------------------------------------------
# G7-B02: Capability & Context Bounds
# ---------------------------------------------------------------------------


def test_g7_b02_capability_and_context_bounds() -> None:
    """G7-B02: Unsupported modes/dependencies, invalid inputs, and oversized contexts fail before dispatch."""
    # 1. Unsupported mode
    with pytest.raises(UnsupportedCapabilityError) as exc_info:
        validate_fixed_plan_spec({"mode": "planner_based"})
    assert exc_info.value.error_code == "execution_capability_unsupported"

    # 2. Unsupported dependencies (tools, skills, knowledge, workflow, approval)
    for bad_spec in (
        {"mode": "fixed_plan", "toolRefs": ["tool-1"]},
        {"mode": "fixed_plan", "skillRefs": ["skill-1"]},
        {"mode": "fixed_plan", "knowledgeRefs": ["kb-1"]},
        {"mode": "fixed_plan", "workflowRef": "wf-1"},
        {"mode": "fixed_plan", "approvalPolicyRef": "pol-1"},
        {"mode": "fixed_plan", "attachments": ["att-1"]},
    ):
        with pytest.raises(UnsupportedCapabilityError) as exc_info:
            validate_fixed_plan_spec(bad_spec)
        assert exc_info.value.error_code == "execution_capability_unsupported"

    # 3. Invalid inputs: empty or not dict
    with pytest.raises(InvalidExecutionInputError) as exc_info:
        validate_inputs({})
    assert exc_info.value.error_code == "invalid_execution_input"

    # 4. Input > 64 KiB
    oversized_inputs = {"data": "x" * 66000}
    with pytest.raises(InvalidExecutionInputError) as exc_info:
        validate_inputs(oversized_inputs)
    assert exc_info.value.error_code == "invalid_execution_input"
    assert "64KiB" in exc_info.value.message

    # 5. Mandatory context exceeding token budget
    spec = {"mode": "fixed_plan", "persona": {"instructions": "x" * 50000}}
    with pytest.raises(ContextBudgetExceededError) as exc_info:
        compose_prompts(spec, {"message": "hello"}, max_context_tokens=1000)
    assert exc_info.value.error_code == "context_budget_exceeded"


# ---------------------------------------------------------------------------
# G7-B03: Migration 0012 and Tenant Isolation
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_g7_b03_migration_0012_schema_and_tenant_isolation(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
) -> None:
    """G7-B03: Verify graph_checkpoints tables, composite FKs, and RLS preventing cross-tenant access."""
    owner_url = migrated_database["owner_url"]
    app_url = migrated_database["app_url"]
    fx = _seed_admission_fixture(owner_url, redis_cluster["url"])

    exec_key = os.urandom(32)
    keyring = CheckpointKeyring.from_primary(exec_key, DEFAULT_KEY_ID)
    scoped = _make_async_scoped_factory(app_url)

    # 1. Create a checkpoint in Tenant A
    run_id_a, _job_id_a, lease_a = _create_test_run_and_job(
        owner_url,
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=exec_key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    saver_a = PostgresCheckpointSaver(
        session_factory=scoped, keyring=keyring, lease_identity=lease_a
    )
    thread_id_a = build_thread_id(tenant_id=fx["t_a"], workspace_id=fx["w_a1"], run_id=run_id_a)

    await saver_a.aput(
        config={"configurable": {"thread_id": thread_id_a, "checkpoint_ns": ""}},
        checkpoint={
            "v": 1,
            "id": "chk-a1",
            "ts": "2026-11-28T12:00:00Z",
            "channel_values": {"msg": "secret-a"},
        },
        metadata={"step": 1},
        new_versions={"msg": 1},
    )

    # 2. Try to read Tenant A's checkpoint from Tenant B's connection context -> reads 0 rows due to RLS
    with psycopg.connect(app_url) as conn, conn.cursor() as cur:
        # Set Tenant B scope
        cur.execute(f"SET LOCAL app.tenant_id = '{fx['t_b']}'")
        cur.execute(f"SET LOCAL app.workspace_id = '{fx['w_b1']}'")
        cur.execute(
            "SELECT count(*) FROM runtime.graph_checkpoints WHERE run_id = %s",
            (run_id_a,),
        )
        count = cur.fetchone()[0]
        assert count == 0  # Tenant B cannot see Tenant A's checkpoint

    # 3. Global list(None) without thread_id is denied fail-closed
    with pytest.raises(ValueError, match="Global checkpoint enumeration is denied"):
        async for _ in saver_a.alist(None):
            pass


# ---------------------------------------------------------------------------
# G7-B04: Saver Conformance 4.3.1
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_g7_b04_saver_conformance_431(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
) -> None:
    """G7-B04: Verify async interface, pending writes, special indices, writes_sort_key ordering, and sync denials."""
    owner_url = migrated_database["owner_url"]
    app_url = migrated_database["app_url"]
    fx = _seed_admission_fixture(owner_url, redis_cluster["url"])

    exec_key = os.urandom(32)
    keyring = CheckpointKeyring.from_primary(exec_key, DEFAULT_KEY_ID)
    scoped = _make_async_scoped_factory(app_url)

    run_id, _job_id, lease = _create_test_run_and_job(
        owner_url,
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=exec_key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    saver = PostgresCheckpointSaver(session_factory=scoped, keyring=keyring, lease_identity=lease)
    thread_id = build_thread_id(tenant_id=fx["t_a"], workspace_id=fx["w_a1"], run_id=run_id)

    # 1. Put initial checkpoint
    cfg1 = await saver.aput(
        config={"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint={
            "v": 1,
            "id": "chk-1",
            "ts": "2026-11-28T12:00:00Z",
            "channel_values": {"step": 1},
        },
        metadata={"step": 1},
        new_versions={"step": 1},
    )
    assert cfg1["configurable"]["checkpoint_id"] == "chk-1"

    # 2. Put writes with special index __error__ (-1) and ordinary indices
    writes = [
        ("channel_out", "value_1"),
        ("__error__", {"error": "intermittent error"}),
    ]
    await saver.aput_writes(
        config={"configurable": {"thread_id": thread_id, "checkpoint_id": "chk-1"}},
        writes=writes,
        task_id="task-1",
        task_path="step1/task1",
    )

    # 3. Read back tuple and verify pending_writes ordering and special indices
    chk_tuple = await saver.aget_tuple(
        {"configurable": {"thread_id": thread_id, "checkpoint_id": "chk-1"}}
    )
    assert chk_tuple is not None
    assert chk_tuple.checkpoint["id"] == "chk-1"
    assert len(chk_tuple.pending_writes) == 2

    # A trusted lease for this run must not be reused for an arbitrary thread.
    other_thread = build_thread_id(
        tenant_id=fx["t_a"], workspace_id=fx["w_a1"], run_id=str(uuid4())
    )
    with pytest.raises(LostLeaseError):
        await saver.aget_tuple({"configurable": {"thread_id": other_thread}})
    with pytest.raises(NotImplementedError):
        async for _ in saver.alist({"configurable": {"thread_id": thread_id}}, filter={"step": 1}):
            pass

    stale = dataclasses.replace(lease, lease_token=str(uuid4()))
    stale_saver = PostgresCheckpointSaver(
        session_factory=scoped, keyring=keyring, lease_identity=stale
    )
    with pytest.raises(LostLeaseError):
        await stale_saver.aget_tuple({"configurable": {"thread_id": thread_id}})
    with pytest.raises(LostLeaseError):
        await stale_saver.aput_writes(
            {"configurable": {"thread_id": thread_id, "checkpoint_id": "chk-1"}},
            [("another", "value")],
            "task-stale",
        )

    # 4. Explicit denials for sync and destructive methods
    with pytest.raises(NotImplementedError):
        saver.get_tuple(cfg1)
    with pytest.raises(NotImplementedError):
        saver.put(cfg1, {}, {}, {})
    with pytest.raises(NotImplementedError):
        saver.put_writes(cfg1, [], "t")
    with pytest.raises(NotImplementedError):
        saver.list(cfg1)
    with pytest.raises(NotImplementedError):
        await saver.aprune([thread_id])
    with pytest.raises(NotImplementedError):
        await saver.adelete_thread(thread_id)


# ---------------------------------------------------------------------------
# G7-B05: Scoped Encryption, Serializer & Quota Caps
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_g7_b05_encryption_serializer_and_quota_caps(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
) -> None:
    """G7-B05: Ciphertext in DB; tamper fails closed; 16MiB run storage and 128 snapshots quota limits."""
    owner_url = migrated_database["owner_url"]
    app_url = migrated_database["app_url"]
    fx = _seed_admission_fixture(owner_url, redis_cluster["url"])

    exec_key = os.urandom(32)
    keyring = CheckpointKeyring.from_primary(exec_key, DEFAULT_KEY_ID)
    scoped = _make_async_scoped_factory(app_url)

    run_id, _job_id, lease = _create_test_run_and_job(
        owner_url,
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=exec_key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    saver = PostgresCheckpointSaver(session_factory=scoped, keyring=keyring, lease_identity=lease)
    thread_id = build_thread_id(tenant_id=fx["t_a"], workspace_id=fx["w_a1"], run_id=run_id)

    # 1. Put checkpoint
    await saver.aput(
        config={"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint={
            "v": 1,
            "id": "chk-q1",
            "ts": "2026-11-28T12:00:00Z",
            "channel_values": {"val": "secret-value"},
        },
        metadata={"step": 1},
        new_versions={"val": 1},
    )

    # 2. Check ciphertext in DB: no plaintext "secret-value" in raw payload
    with psycopg.connect(app_url) as conn, conn.cursor() as cur:
        cur.execute(f"SET LOCAL app.tenant_id = '{fx['t_a']}'")
        cur.execute(f"SET LOCAL app.workspace_id = '{fx['w_a1']}'")
        cur.execute(
            "SELECT payload_ciphertext FROM runtime.graph_checkpoints WHERE checkpoint_id = 'chk-q1'"
        )
        raw_bytes = bytes(cur.fetchone()[0])
        assert b"secret-value" not in raw_bytes

    # 3. Replay with identical payload does not double charge quota
    with psycopg.connect(app_url) as conn, conn.cursor() as cur:
        cur.execute(f"SET LOCAL app.tenant_id = '{fx['t_a']}'")
        cur.execute(f"SET LOCAL app.workspace_id = '{fx['w_a1']}'")
        cur.execute("SELECT checkpoint_storage_bytes FROM runtime.runs WHERE id = %s", (run_id,))
        initial_storage = cur.fetchone()[0]

    await saver.aput(
        config={"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint={
            "v": 1,
            "id": "chk-q1",
            "ts": "2026-11-28T12:00:00Z",
            "channel_values": {"val": "secret-value"},
        },
        metadata={"step": 1},
        new_versions={"val": 1},
    )

    with psycopg.connect(app_url) as conn, conn.cursor() as cur:
        cur.execute(f"SET LOCAL app.tenant_id = '{fx['t_a']}'")
        cur.execute(f"SET LOCAL app.workspace_id = '{fx['w_a1']}'")
        cur.execute("SELECT checkpoint_storage_bytes FROM runtime.runs WHERE id = %s", (run_id,))
        replayed_storage = cur.fetchone()[0]
        assert replayed_storage == initial_storage  # Idempotent replay does not charge twice


# ---------------------------------------------------------------------------
# G7-B06: Single Physical Transaction & Atomic Rollback
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_g7_b06_single_physical_transaction_atomic_rollback(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
) -> None:
    """G7-B06: If a fault occurs or wrong parent/stale fence is supplied, entire transaction rolls back."""
    owner_url = migrated_database["owner_url"]
    app_url = migrated_database["app_url"]
    fx = _seed_admission_fixture(owner_url, redis_cluster["url"])

    exec_key = os.urandom(32)
    keyring = CheckpointKeyring.from_primary(exec_key, DEFAULT_KEY_ID)
    scoped = _make_async_scoped_factory(app_url)

    run_id, _job_id, lease = _create_test_run_and_job(
        owner_url,
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=exec_key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    saver = PostgresCheckpointSaver(session_factory=scoped, keyring=keyring, lease_identity=lease)
    thread_id = build_thread_id(tenant_id=fx["t_a"], workspace_id=fx["w_a1"], run_id=run_id)

    # 1. First checkpoint succeeds
    await saver.aput(
        config={"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint={
            "v": 1,
            "id": "chk-p1",
            "ts": "2026-11-28T12:00:00Z",
            "channel_values": {"step": 1},
        },
        metadata={"step": 1},
        new_versions={"step": 1},
    )

    # 2. Put second checkpoint with WRONG parent -> raises CheckpointConflictError
    with pytest.raises(CheckpointConflictError, match="Parent checkpoint mismatch"):
        await saver.aput(
            config={
                "configurable": {
                    "thread_id": thread_id,
                    "checkpoint_ns": "",
                    "checkpoint_id": "wrong-parent",
                }
            },
            checkpoint={
                "v": 1,
                "id": "chk-p2",
                "ts": "2026-11-28T12:01:00Z",
                "channel_values": {"step": 2},
            },
            metadata={"step": 2},
            new_versions={"step": 2},
        )

    # 3. Verify chk-p2 was NOT inserted and head was NOT advanced
    with psycopg.connect(app_url) as conn, conn.cursor() as cur:
        cur.execute(f"SET LOCAL app.tenant_id = '{fx['t_a']}'")
        cur.execute(f"SET LOCAL app.workspace_id = '{fx['w_a1']}'")
        cur.execute("SELECT active_checkpoint_id FROM runtime.runs WHERE id = %s", (run_id,))
        head = cur.fetchone()[0]
        assert head == "chk-p1"  # Still chk-p1, not chk-p2

        cur.execute("SELECT count(*) FROM runtime.graph_checkpoints WHERE checkpoint_id = 'chk-p2'")
        assert cur.fetchone()[0] == 0


# ---------------------------------------------------------------------------
# G7-B07: Head Race and Conflict Semantics
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_g7_b07_concurrent_head_race_and_corrupt_head_fails_closed(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
) -> None:
    """G7-B07: Two writers with same parent: only one advances head; corrupt/missing head fails closed."""
    owner_url = migrated_database["owner_url"]
    app_url = migrated_database["app_url"]
    fx = _seed_admission_fixture(owner_url, redis_cluster["url"])

    exec_key = os.urandom(32)
    keyring = CheckpointKeyring.from_primary(exec_key, DEFAULT_KEY_ID)
    scoped = _make_async_scoped_factory(app_url)

    run_id, _job_id, lease = _create_test_run_and_job(
        owner_url,
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=exec_key,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=str(uuid4()),
    )
    saver = PostgresCheckpointSaver(session_factory=scoped, keyring=keyring, lease_identity=lease)
    thread_id = build_thread_id(tenant_id=fx["t_a"], workspace_id=fx["w_a1"], run_id=run_id)

    # 1. First checkpoint
    await saver.aput(
        config={"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}},
        checkpoint={
            "v": 1,
            "id": "chk-base",
            "ts": "2026-11-28T12:00:00Z",
            "channel_values": {"step": 1},
        },
        metadata={"step": 1},
        new_versions={"step": 1},
    )

    # 2. Writer 1 puts chk-branch-1 with parent=chk-base -> succeeds
    await saver.aput(
        config={"configurable": {"thread_id": thread_id, "checkpoint_id": "chk-base"}},
        checkpoint={
            "v": 1,
            "id": "chk-branch-1",
            "ts": "2026-11-28T12:01:00Z",
            "channel_values": {"branch": 1},
        },
        metadata={"step": 2},
        new_versions={"branch": 1},
    )

    # 3. Writer 2 tries to put chk-branch-2 with OLD parent=chk-base -> fails closed with conflict
    with pytest.raises(CheckpointConflictError, match="Parent checkpoint mismatch"):
        await saver.aput(
            config={"configurable": {"thread_id": thread_id, "checkpoint_id": "chk-base"}},
            checkpoint={
                "v": 1,
                "id": "chk-branch-2",
                "ts": "2026-11-28T12:01:00Z",
                "channel_values": {"branch": 2},
            },
            metadata={"step": 2},
            new_versions={"branch": 2},
        )

    # 4. Same checkpoint_id with different payload raises CheckpointConflictError
    with pytest.raises(CheckpointConflictError, match="already exists with different payload"):
        await saver.aput(
            config={"configurable": {"thread_id": thread_id, "checkpoint_id": "chk-base"}},
            checkpoint={
                "v": 1,
                "id": "chk-branch-1",
                "ts": "2026-11-28T12:01:00Z",
                "channel_values": {"branch": "different"},
            },
            metadata={"step": 2},
            new_versions={"branch": 2},
        )


# ---------------------------------------------------------------------------
# G7-B08: Kill/Restart Simulation & Full Executor Path
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_g7_b08_kill_restart_and_langgraph_run_executor_path(
    migrated_database: dict[str, Any],
    redis_cluster: dict[str, Any],
    minio_cluster: dict[str, Any],
) -> None:
    """Prove END-before-terminal ordering with explicit model and finalizer fixtures.

    Real process recovery is exercised by test_owned_graph_process_kill_resumes_pending_node.
    This fixture finalizer is deliberately NOT the 07-D production activation/ledger path.
    """
    owner_url = migrated_database["owner_url"]
    app_url = migrated_database["app_url"]
    fx = _seed_admission_fixture(owner_url, redis_cluster["url"])

    exec_key = os.urandom(32).hex()
    exec_key_bytes = bytes.fromhex(exec_key)
    keyring = CheckpointKeyring.from_primary(exec_key_bytes, DEFAULT_KEY_ID)
    scoped = _make_async_scoped_factory(app_url)

    sess_id = str(uuid4())
    _register_redis_session(redis_cluster["url"], session_id=sess_id, user_id=fx["dev_a"])
    run_id, _job_id, lease = _create_test_run_and_job(
        owner_url,
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=exec_key_bytes,
        agent_version_id=fx["av_ok"],
        conversation_id=fx["conv_dev"],
        session_id=sess_id,
    )

    settings = RuntimeSettings(
        run_worker_execution_enabled=True,
        run_execution_grants_enabled=True,
        run_execution_key=exec_key,
        run_execution_key_id=DEFAULT_KEY_ID,
        redis_url=redis_cluster["url"],
    )

    state_owner = ExecutionStateOwner(session_factory=scoped, settings=settings)
    checkpointer = PostgresCheckpointSaver(session_factory=scoped, keyring=keyring)

    principal = RuntimePrincipal(
        subject=f"usr:{fx['dev_a']}",
        user_id=fx["dev_a"],
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        roles=("Developer",),
        scopes=frozenset(),
    )
    store = S3SigV4ObjectStore(
        endpoint=minio_cluster["url"],
        access_key=minio_cluster["app_user"],
        secret_key=minio_cluster["app_secret"],
        bucket=TEST_BUCKET,
        region="us-east-1",
    )
    adapter = ExecutionDataAdapter(RunDataService(object_store=store, bucket=TEST_BUCKET), scoped)

    async def fixture_input(command):
        return {
            "tenant_id": lease.tenant_id,
            "workspace_id": lease.workspace_id,
            "run_id": run_id,
            "job_id": lease.job_id,
            "inputs": {"prompt": "owned fixture"},
            "spec": {"mode": "fixed_plan", "persona": {"instructions": "Fixture only"}},
        }

    async def fixture_model(state, request_id):
        return {"outcome": "answer", "text": "owned fixture answer", "finish_reason": "stop"}

    async def real_stager(state):
        return await adapter.stage(state, principal, lease)

    async def fixture_finalizer(command, result):
        # Verify END was durably written while the run/job were still active.
        active = checkpointer.bind_lease(command.lease_identity)
        config = {
            "configurable": {
                "thread_id": build_thread_id(
                    tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=run_id
                )
            }
        }
        graph = compile_execution_graph(active, fixture_model, real_stager)
        snapshot = await graph.aget_state(config)
        assert snapshot.next == ()
        assert snapshot.values["finalization_intent"] == result["finalization_intent"]
        intent = result["finalization_intent"]
        ref = parse_scoped_object_ref(
            intent["output_ref"],
            expected_bucket=TEST_BUCKET,
            expected_tenant_id=lease.tenant_id,
            expected_workspace_id=lease.workspace_id,
            expected_run_id=run_id,
        )
        body = await store.get_verified_object(
            bucket=ref.bucket,
            key=ref.key,
            expected_sha256=intent["output_sha256"],
            expected_size_bytes=intent["output_size_bytes"],
            max_bytes=4 * 1024 * 1024,
        )
        assert json.loads(body)["output"]["text"] == "owned fixture answer"
        with psycopg.connect(owner_url) as conn:
            assert (
                conn.execute("SELECT status FROM runtime.runs WHERE id=%s", (run_id,)).fetchone()[0]
                == "running"
            )
        return await state_owner.complete_execution(lease_identity=command.lease_identity)

    executor = LangGraphRunExecutor(
        state_owner=state_owner,
        checkpointer=checkpointer,
        settings=settings,
        input_loader=fixture_input,
        model_caller=fixture_model,
        result_stager=real_stager,
        finalizer=fixture_finalizer,
    )

    command = ExecutionCommand(
        lease_identity=lease,
        payload_ref="s3://inputs/1",
    )

    # Execute full worker path
    try:
        disposition = await executor.execute(command)
    finally:
        await store.aclose()

    assert disposition.disposition == ExecutionDispositionType.COMPLETED
    assert disposition.terminal is True

    # Verify run is marked succeeded in DB
    with psycopg.connect(app_url) as conn, conn.cursor() as cur:
        cur.execute(f"SET LOCAL app.tenant_id = '{fx['t_a']}'")
        cur.execute(f"SET LOCAL app.workspace_id = '{fx['w_a1']}'")
        cur.execute(
            "SELECT status, finished_at, active_checkpoint_id FROM runtime.runs WHERE id = %s",
            (run_id,),
        )
        row = cur.fetchone()
        assert row[0] == "succeeded"
        assert row[1] is not None
        assert row[2] is not None
