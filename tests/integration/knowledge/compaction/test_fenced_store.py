"""Fenced attempt checkpoints against owned PostgreSQL with the real execution graph."""

import asyncio
import json
import multiprocessing
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import psycopg
import pytest
from agent_contracts.compaction_spec import CompactionRequest, CompactionValidationError
from agent_contracts.manifest import canonicalize_json
from agent_runtime.application.run_data import (
    RunArtifactKind,
    build_input_manifest,
    build_scoped_object_ref,
)
from agent_runtime.context.compactor import CompactionPlanner
from agent_runtime.engines.langgraph.graph import build_execution_graph
from agent_runtime.persistence.checkpoint_crypto import CheckpointKeyring
from agent_runtime.persistence.checkpoint_saver import (
    CheckpointConflictError,
    PostgresCheckpointSaver,
    SessionFactory,
    build_thread_id,
)
from agent_runtime.persistence.compaction_attempts import (
    COMPACTION_CHANNEL,
    ReservationUnknownError,
)
from agent_runtime.persistence.database import set_rls_context
from agent_runtime.persistence.execution_repository import LostLeaseError
from platform_common.execution import LeaseIdentity
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.runtime.checkpoints.test_langgraph_persistence import (
    _create_test_run_and_job,
    _make_async_scoped_factory,
)
from tests.integration.runtime.checkpoints.test_langgraph_persistence import (
    redis_cluster as redis_cluster,  # noqa: PLC0414 - expose the existing pytest fixture
)
from tests.integration.runtime.execution.test_admission import (
    TEST_BUCKET,
    _seed_admission_fixture,
    _to_async_pg_url_obj,
)
from tests.unit.context.test_extractive_compactor import fixture_counter, vector_request

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@dataclass(repr=False)
class Case:
    owner: str
    app: str
    lease: LeaseIdentity
    key: bytes
    request: CompactionRequest
    config: dict
    session_id: str
    scoped: SessionFactory
    envelope_key: bytes
    input_key: str
    input_body: bytes
    knowledge_base_id: UUID | None = None

    def saver(self, factory=None):
        return PostgresCheckpointSaver(
            session_factory=factory or self.scoped,
            lease_identity=self.lease,
            keyring=CheckpointKeyring.from_primary(self.key),
        )

    def counts(self):
        with psycopg.connect(self.owner) as connection:
            return connection.execute(
                "SELECT active_checkpoint_id, checkpoint_revision, checkpoint_storage_bytes, "
                "(SELECT count(*) FROM runtime.graph_checkpoints WHERE run_id = r.id), "
                "(SELECT count(*) FROM runtime.checkpoint_refs WHERE run_id = r.id) "
                "FROM runtime.runs r WHERE id = %s",
                (self.lease.run_id,),
            ).fetchone()


@pytest.fixture
async def case(migrated_database, redis_cluster, request) -> AsyncIterator[Case]:
    owner = migrated_database["owner_url"]
    app = migrated_database["app_url"]
    fx = _seed_admission_fixture(owner, redis_cluster["url"])
    key = os.urandom(32)
    session_id = str(uuid4())
    run_id = str(uuid4())
    version = str(uuid4())
    mode = getattr(request, "param", None)
    knowledge_base = uuid4() if mode in {"document_qa", "qwen_qa"} else None
    spec = {"mode": "fixed_plan", "persona": {"instructions": "Test."}}
    inputs = {"prompt": "synthetic test"}
    if knowledge_base is not None:
        spec["knowledgeRefs"] = [str(knowledge_base)]
        inputs = {"question": "What is supported by the source?", "environment": "development"}
    with psycopg.connect(owner) as conn:
        if mode in {"qwen_text", "qwen_qa"}:
            from tests.helpers.qwen_context import publish_local

            publish_local(conn, fx, version, spec)
            if knowledge_base:
                inputs["question"] = "List the goal, constraint, failed test and next action."
            else:
                inputs["prompt"] = "Reply with only the code RIVER42."
        else:
            conn.execute(
                """
                INSERT INTO catalog.agent_versions (tenant_id,workspace_id,id,agent_id,version,
                    schema_version,frozen_spec,bundle_sha256,bundle_manifest,model_config_id,published_by)
                SELECT tenant_id,workspace_id,%s,agent_id,100,schema_version,
                    %s::jsonb,
                    %s,bundle_manifest,model_config_id,published_by FROM catalog.agent_versions WHERE id=%s
            """,
                (version, json.dumps(spec), "e" * 64, fx["av_ok"]),
            )
        if knowledge_base is not None:
            conn.execute(
                "INSERT INTO knowledge.bases (tenant_id,workspace_id,id,slug,name,visibility) "
                "VALUES (%s,%s,%s,'cp04k','CP04K','restricted')",
                (fx["t_a"], fx["w_a1"], knowledge_base),
            )
            conn.execute(
                "INSERT INTO knowledge.base_grants "
                "(tenant_id,workspace_id,base_id,principal_kind,principal_key,permission) "
                "VALUES (%s,%s,%s,'user',%s,'read')",
                (fx["t_a"], fx["w_a1"], knowledge_base, fx["dev_a"]),
            )
            conn.execute(
                "INSERT INTO catalog.agent_knowledge_bindings "
                "(tenant_id,workspace_id,agent_version_id,base_id) VALUES (%s,%s,%s,%s)",
                (fx["t_a"], fx["w_a1"], version, knowledge_base),
            )
        conn.execute(
            "UPDATE catalog.agent_versions SET bindings_sealed_at = now() WHERE id=%s", (version,)
        )
        if knowledge_base is not None:
            conn.execute(
                "INSERT INTO catalog.agent_publications "
                "(tenant_id,workspace_id,agent_id,agent_version_id,environment) "
                "SELECT tenant_id,workspace_id,agent_id,id,'development' "
                "FROM catalog.agent_versions WHERE id=%s",
                (version,),
            )
    body = canonicalize_json(
        build_input_manifest(
            tenant_id=fx["t_a"],
            workspace_id=fx["w_a1"],
            run_id=run_id,
            initiated_by=fx["dev_a"],
            agent_version_id=version,
            conversation_id=fx["conv_dev"],
            inputs=inputs,
        )
    )
    digest = sha256(body).hexdigest()
    ref, input_key = build_scoped_object_ref(
        bucket=TEST_BUCKET,
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        run_id=run_id,
        kind=RunArtifactKind.INPUT,
        sha256=digest,
        size_bytes=len(body),
    )
    run, _, lease = _create_test_run_and_job(
        owner,
        tenant_id=fx["t_a"],
        workspace_id=fx["w_a1"],
        initiated_by=fx["dev_a"],
        exec_key=key,
        agent_version_id=version,
        conversation_id=fx["conv_dev"],
        session_id=session_id,
        run_id=run_id,
        input_ref=ref,
        input_sha256=digest,
        input_size_bytes=len(body),
    )
    with psycopg.connect(owner) as conn:
        conn.execute("UPDATE runtime.jobs SET payload_ref=%s WHERE id=%s", (ref, lease.job_id))
    thread = build_thread_id(tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=run)
    config = {"configurable": {"thread_id": thread}}
    engine = create_async_engine(_to_async_pg_url_obj(app))
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def scoped(t, w, user):
        async with factory() as session, session.begin():
            await set_rls_context(session, tenant_id=t, workspace_id=w, user_id=user)
            yield session

    case = Case(
        owner,
        app,
        lease,
        key,
        vector_request(),
        config,
        session_id,
        scoped,
        os.urandom(32),
        input_key,
        body,
        knowledge_base,
    )
    try:
        saver = case.saver()
        if mode in {"qwen_text", "qwen_qa"}:
            raw = case.request.model_dump(mode="json")
            raw["context"].update(
                scope={
                    "tenant_id": lease.tenant_id,
                    "workspace_id": lease.workspace_id,
                    "user_id": fx["dev_a"],
                },
                run_ref=run,
                agent_version_ref=version,
            )
            case.request = CompactionRequest.model_validate_json(json.dumps(raw))
            yield case
            return
        graph = build_execution_graph().compile(
            checkpointer=saver, interrupt_after=["prepare_context"]
        )
        await graph.ainvoke(
            {
                "run_id": run,
                "inputs": inputs,
                "spec": {"mode": "fixed_plan", "persona": {"instructions": "Test."}},
            },
            config,
            durability="sync",
        )
        head = await saver.aget_tuple(config)
        assert head and not head.pending_writes
        now = datetime.now(UTC)
        request = case.request.model_dump(mode="json")
        request["context"].update(
            scope={
                "tenant_id": lease.tenant_id,
                "workspace_id": lease.workspace_id,
                "user_id": fx["dev_a"],
            },
            run_ref=run,
            agent_version_ref=version,
        )
        request["expected_head"].update(checkpoint_ref=head.checkpoint["id"], context_revision=0)
        request.update(
            evaluated_at=now.isoformat(), source_valid_until=(now + timedelta(hours=1)).isoformat()
        )
        case.request = CompactionRequest.model_validate_json(json.dumps(request))
        yield case
    finally:
        await engine.dispose()


async def test_restart_resume_and_graph_carry_forward(case):
    saver = case.saver()
    before = await saver.aget_tuple(case.config)
    pinned = await saver.reserve_attempt(case.request)
    assert pinned.boundary.attempts_for_run == 0
    assert pinned.expected_head.checkpoint_ref > before.checkpoint["id"]
    assert CompactionPlanner().plan(pinned, fixture_counter()).kind == "candidate_ready"
    restarted = case.saver()
    assert await restarted.reserve_attempt(case.request) == pinned
    assert await restarted.reserve_attempt(pinned) == pinned
    current = await restarted.aget_tuple(case.config)
    assert current.metadata == before.metadata
    for key in ("versions_seen", "updated_channels"):
        assert current.checkpoint.get(key) == before.checkpoint.get(key)
    state = current.checkpoint["channel_values"][COMPACTION_CHANNEL]
    assert state["context_revision"] == 0 and state["active_artifact"] is None
    assert len(state["attempt_receipts"]) == 1
    for key in ("channel_values", "channel_versions"):
        assert {
            k: v for k, v in current.checkpoint[key].items() if k != COMPACTION_CHANNEL
        } == before.checkpoint[key]

    calls = []

    async def model(state, request_id):
        calls.append(request_id)
        return {"outcome": "answer", "text": "ok", "finish_reason": "stop"}

    async def stage(state):
        return {"success": True, "outcome": "answer"}

    graph = build_execution_graph(model, stage).compile(checkpointer=restarted)
    assert (await graph.aget_state(case.config)).next == ("generate_answer",)
    result = await graph.ainvoke(None, case.config, durability="sync")
    assert result["status"] == "completed" and len(calls) == 1
    latest = await case.saver().aget_tuple(case.config)
    assert latest.checkpoint["channel_values"][COMPACTION_CHANNEL] == state
    with pytest.raises(CheckpointConflictError):
        await restarted.reserve_attempt(pinned)
    forged = {**latest.checkpoint, "id": str(uuid4()), "channel_values": {}}
    with pytest.raises(CheckpointConflictError):
        await restarted.aput(latest.config, forged, latest.metadata, {})
    with pytest.raises(CheckpointConflictError):
        await restarted.aput_writes(latest.config, [(COMPACTION_CHANNEL, {})], "forged")


async def test_attempt_limit_keeps_failures_and_ignores_aliases(case):
    pinned = await case.saver().reserve_attempt(case.request)
    assert CompactionPlanner().plan(pinned, fixture_counter(after=9000)).candidate is None
    alias = pinned.context.model_copy(update={"request_id": uuid4(), "snapshot_ref": "another"})
    duplicate = pinned.model_copy(update={"request_id": uuid4(), "context": alias})
    with pytest.raises(CompactionValidationError, match="attempt_limit"):
        await case.saver().reserve_attempt(duplicate)
    with pytest.raises(CheckpointConflictError):
        await case.saver().reserve_attempt(pinned.model_copy(update={"context": alias}))
    saver = case.saver()
    for count in range(1, 32):
        changed = pinned.model_copy(
            update={"request_id": uuid4(), "authority_revision": f"authority-{count}"}
        )
        pinned = await saver.reserve_attempt(changed)
        assert pinned.boundary.attempts_for_run == count
    with pytest.raises(CompactionValidationError, match="attempt_limit"):
        await case.saver().reserve_attempt(
            pinned.model_copy(update={"request_id": uuid4(), "authority_revision": "new-revision"})
        )
    assert await case.saver().reserve_attempt(pinned) == pinned
    head = await case.saver().aget_tuple(case.config)
    assert len(head.checkpoint["channel_values"][COMPACTION_CHANNEL]["attempt_receipts"]) == 32


async def test_rollback_then_lost_commit_ack(case):
    baseline = case.counts()
    scoped = _make_async_scoped_factory(case.app)
    transactions = set()

    def inject(conn, cursor, statement, parameters, context, executemany):
        transactions.add((id(conn.connection), id(conn.get_transaction())))
        if statement.startswith("UPDATE runtime.runs "):
            raise RuntimeError("before commit")

    @asynccontextmanager
    async def fault(t, w, user):
        async with scoped(t, w, user) as session:
            conn = await session.connection()
            event.listen(conn.sync_connection, "after_cursor_execute", inject)
            yield session

    with pytest.raises(RuntimeError, match="before commit"):
        await case.saver(fault).reserve_attempt(case.request)
    assert len(transactions) == 1
    assert case.counts() == baseline
    old = await case.saver().aget_tuple(case.config)
    assert COMPACTION_CHANNEL not in old.checkpoint["channel_values"]

    calls = []

    @asynccontextmanager
    async def lost_ack(t, w, user):
        async with _make_async_scoped_factory(case.app)(t, w, user) as session:
            calls.append(await session.connection())
            yield session
        if len(calls) == 1:
            raise ConnectionError("ACK lost")

    pinned = await case.saver(lost_ack).reserve_attempt(case.request)
    assert len(calls) == 2 and calls[0] is not calls[1]
    assert await case.saver().reserve_attempt(case.request) == pinned
    latest = case.counts()
    assert latest[0] == pinned.expected_head.checkpoint_ref
    for index in (1, 3, 4):
        assert latest[index] == baseline[index] + 1


async def test_unknown_ack_never_retries_write(case):
    calls = []

    @asynccontextmanager
    async def disconnect(t, w, user):
        calls.append(True)
        if len(calls) > 1:
            raise ConnectionError("unavailable")
        async with _make_async_scoped_factory(case.app)(t, w, user) as session:
            yield session
        raise ConnectionError("ACK lost")

    baseline = case.counts()
    with pytest.raises(ReservationUnknownError):
        await case.saver(disconnect).reserve_attempt(case.request)
    assert len(calls) == 2
    await case.saver().reserve_attempt(case.request)
    assert case.counts()[1] == baseline[1] + 1


async def test_expired_source_and_checkpoint_ordering(case, monkeypatch):
    saver = case.saver()
    baseline = case.counts()
    now = datetime.now(UTC)
    expired = case.request.model_copy(
        update={
            "evaluated_at": (now - timedelta(minutes=2)).isoformat(),
            "source_valid_until": (now - timedelta(minutes=1)).isoformat(),
        }
    )
    with pytest.raises(CompactionValidationError, match="source_invalid"):
        await saver.reserve_attempt(expired)
    monkeypatch.setattr(
        "agent_runtime.persistence.checkpoint_saver.create_checkpoint",
        lambda current, channels, step: {**current, "id": "00000000-0000-6000-8000-000000000000"},
    )
    with pytest.raises(CheckpointConflictError, match="did not advance"):
        await saver.reserve_attempt(case.request)
    assert case.counts() == baseline


async def test_scope_pending_writes_and_revision(case):
    saver = case.saver()
    request = case.request
    before = case.counts()
    for field in ("tenant_id", "workspace_id", "user_id"):
        scope = request.context.scope.model_copy(update={field: uuid4()})
        context = request.context.model_copy(update={"scope": scope})
        with pytest.raises(LostLeaseError):
            await saver.reserve_attempt(request.model_copy(update={"context": context}))
    for field in ("run_ref", "agent_version_ref"):
        context = request.context.model_copy(update={field: str(uuid4())})
        with pytest.raises(LostLeaseError):
            await saver.reserve_attempt(request.model_copy(update={"context": context}))
    stale = request.expected_head.model_copy(update={"context_revision": 1})
    with pytest.raises(CheckpointConflictError):
        await saver.reserve_attempt(request.model_copy(update={"expected_head": stale}))
    assert case.counts() == before
    current = await saver.aget_tuple(case.config)
    await saver.aput_writes(current.config, [("result", "pending")], "task")
    with pytest.raises(CompactionValidationError, match="unsafe_boundary"):
        await saver.reserve_attempt(request)
    assert case.counts()[0] == before[0]


def _race(app, key, lease, data, gate, results):
    saver = PostgresCheckpointSaver(
        session_factory=_make_async_scoped_factory(app),
        keyring=CheckpointKeyring.from_primary(key),
        lease_identity=lease,
    )
    request = CompactionRequest.model_validate_json(data)
    gate.wait(timeout=40)
    try:
        result = asyncio.run(saver.reserve_attempt(request))
    except CheckpointConflictError:
        results.put("stale")
    else:
        # Exit this process after a failed plan, before any artifact exists.
        assert CompactionPlanner().plan(result, fixture_counter(after=9000)).candidate is None
        results.put(result.expected_head.checkpoint_ref)


async def test_two_processes_same_head_and_new_lease(case):
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    results = ctx.Queue()
    baseline = case.counts()
    workers = []
    for i in range(2):
        request = case.request.model_copy(
            update={"request_id": uuid4(), "authority_revision": f"race-{i}"}
        )
        worker = ctx.Process(
            target=_race,
            args=(case.app, case.key, case.lease, request.model_dump_json(), barrier, results),
        )
        worker.start()
        workers.append((worker, request))
    for worker, _ in workers:
        worker.join(timeout=50)
        assert worker.exitcode == 0
    latest = case.counts()
    assert latest[1] == baseline[1] + 1
    assert {results.get(timeout=2), results.get(timeout=2)} == {"stale", latest[0]}
    state = (await case.saver().aget_tuple(case.config)).checkpoint["channel_values"][
        COMPACTION_CHANNEL
    ]
    winner = next(
        r for _, r in workers if str(r.request_id) == state["attempt_receipts"][0]["request_id"]
    )
    new_lease = replace(case.lease, attempt=2, leased_by="replacement", lease_token=str(uuid4()))
    replacement = replace(case, lease=new_lease).saver()
    with pytest.raises(LostLeaseError):
        await replacement.reserve_attempt(winner)
    with psycopg.connect(case.owner) as conn:
        conn.execute(
            "UPDATE runtime.jobs SET leased_until = clock_timestamp() - interval '1 second' WHERE id=%s",
            (case.lease.job_id,),
        )
    with pytest.raises(LostLeaseError):
        await case.saver().reserve_attempt(winner)
    with psycopg.connect(case.owner) as conn:
        conn.execute(
            "UPDATE runtime.jobs SET attempt=2, leased_by=%s, lease_token=%s, "
            "leased_until=clock_timestamp() + interval '60 seconds' WHERE id=%s AND leased_until <= clock_timestamp()",
            (new_lease.leased_by, new_lease.lease_token, case.lease.job_id),
        )
    with pytest.raises(LostLeaseError):
        await case.saver().reserve_attempt(winner)
    resumed = await replacement.reserve_attempt(winner)
    assert resumed.expected_head.checkpoint_ref == latest[0]
    with pytest.raises(CompactionValidationError, match="attempt_limit"):
        await replacement.reserve_attempt(resumed.model_copy(update={"request_id": uuid4()}))
    assert len(state["attempt_receipts"]) == 1
    assert case.counts() == latest
