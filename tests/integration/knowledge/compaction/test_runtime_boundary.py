"""Check how the existing executor handles an active CP-03 checkpoint."""

from urllib.parse import urlencode
from uuid import UUID

import psycopg
import pytest
from agent_contracts.compaction_spec import CompactionValidationError
from agent_runtime.application.execution.graph_executor import LangGraphRunExecutor
from agent_runtime.application.execution.state_owner import ExecutionStateOwner
from agent_runtime.auth import RedisParentSessionVerifier
from agent_runtime.context.compactor import CompactionPlanner
from agent_runtime.persistence.checkpoint_saver import CheckpointConflictError
from agent_runtime.settings import RuntimeSettings
from langgraph.checkpoint.base import create_checkpoint
from platform_common.execution import ExecutionCommand, ExecutionDispositionType
from platform_common.object_contracts import RunDataNotFoundError
from platform_common.object_store import S3SigV4ObjectStore

from tests.integration.knowledge.compaction.test_activation import (
    case as case,  # noqa: PLC0414
)
from tests.integration.knowledge.compaction.test_activation import (
    prepared_run as prepared_run,  # noqa: PLC0414
)
from tests.integration.knowledge.compaction.test_activation import (
    redis_cluster as redis_cluster,  # noqa: PLC0414
)
from tests.integration.knowledge.compaction.test_activation import (
    versioned as versioned,  # noqa: PLC0414
)
from tests.integration.runtime.execution.test_admission import TEST_BUCKET
from tests.unit.context.test_extractive_compactor import fixture_counter

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.mark.parametrize("active", [False, True])
async def test_runtime_checkpoint_boundary(case, prepared_run, redis_cluster, active):
    make_store, original, _, _ = prepared_run
    store = make_store()
    if active:
        pinned = await store.reserve_attempt(original)
        candidate = CompactionPlanner().plan(pinned, fixture_counter()).candidate
        assert candidate is not None
        artifact = await store.materialize(pinned, candidate)
        await store.activate(pinned, artifact)
        assert await make_store().recover_active() == (pinned, candidate)
    else:
        assert await store.recover_active() is None
        with pytest.raises(CheckpointConflictError, match="lacks a recoverable reservation"):
            await store.recover_reservation()

    before = case.counts()
    calls = []
    settings = RuntimeSettings(
        redis_url=redis_cluster["url"],
        run_execution_key=case.key.hex(),
        run_execution_grants_enabled=True,
    )
    verifier = RedisParentSessionVerifier(settings)
    owner = ExecutionStateOwner(
        session_factory=case.scoped, parent_session_verifier=verifier, settings=settings
    )

    async def load(command):
        pytest.fail("A canonical checkpoint must resume without replaying the execution input")

    async def generate(state, request_id: UUID):
        calls.append("model")
        return {"outcome": "answer", "text": "controlled response", "finish_reason": "stop"}

    async def stage(state):
        calls.append("stage")
        return {"success": True, "outcome": "answer"}

    async def finalize(command, state):
        return await owner.complete_execution(lease_identity=command.lease_identity)

    executor = LangGraphRunExecutor(
        state_owner=owner,
        checkpointer=case.saver(),
        model_caller=generate,
        input_loader=load,
        result_stager=stage,
        finalizer=finalize,
        settings=settings,
    )
    try:
        result = await executor.execute(
            ExecutionCommand(lease_identity=case.lease, payload_ref=None)
        )
    finally:
        verifier.close()
    if active:
        assert result.disposition == ExecutionDispositionType.BLOCKED_UNKNOWN
        assert result.message == "Active compaction requires a compatible graph reader"
        assert not result.terminal
        assert calls == []
        assert case.counts() == before
    else:
        assert result.disposition == ExecutionDispositionType.COMPLETED
        assert calls == ["model", "stage"]


@pytest.mark.parametrize("lost", ["source", "version"])
async def test_active_recovery_checks_current_sources_and_exact_version(
    case, prepared_run, versioned, lost
):
    make_store, original, objects, client = prepared_run
    store = make_store()
    pinned = await store.reserve_attempt(original)
    candidate = CompactionPlanner().plan(pinned, fixture_counter()).candidate
    assert candidate is not None
    handle = await store.materialize(pinned, candidate)
    await store.activate(pinned, handle)
    saver = case.saver()
    head = await saver.aget_tuple(case.config)
    assert head is not None
    step = head.metadata["step"] + 1
    await saver.aput(
        head.config, create_checkpoint(head.checkpoint, None, step), {"step": step}, {}
    )
    assert await make_store().recover_active() == (pinned, candidate)

    if lost == "source":
        with psycopg.connect(case.owner) as conn:
            conn.execute("DELETE FROM runtime.messages WHERE run_id=%s", (case.lease.run_id,))
        with pytest.raises(CompactionValidationError, match="source_invalid"):
            await make_store().recover_active()
        return

    root = S3SigV4ObjectStore(
        endpoint=versioned["url"],
        access_key=versioned["root_user"],
        secret_key=versioned["root_secret"],
        bucket=TEST_BUCKET,
        client=client,
    )
    lease = case.lease
    key = (
        f"tenant/{lease.tenant_id}/workspace/{lease.workspace_id}/"
        f"run/{lease.run_id}/compaction/{pinned.request_id}"
    )
    # A later version exists and contains identical bytes. Only the active version is usable.
    raw = await objects.get_verified_object(
        bucket=TEST_BUCKET, key=key, version_id=handle.object_version
    )
    assert (await root._request("PUT", TEST_BUCKET, key, payload=raw)).status_code == 200
    assert await make_store().recover_active() == (pinned, candidate)
    query = urlencode({"versionId": handle.object_version})
    assert (await root._request("DELETE", TEST_BUCKET, key, query=query)).status_code == 204
    with pytest.raises(RunDataNotFoundError):
        await make_store().recover_active()
