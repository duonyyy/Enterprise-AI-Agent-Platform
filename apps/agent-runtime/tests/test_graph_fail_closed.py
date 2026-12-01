from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from agent_runtime.application.execution import graph_executor
from agent_runtime.application.execution.graph_executor import LangGraphRunExecutor
from agent_runtime.engines.langgraph.graph import create_generate_answer_node
from agent_runtime.persistence.checkpoint_crypto import CheckpointKeyUnavailableError
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver, build_thread_id
from agent_runtime.persistence.execution_repository import BeginExecutionResult, LostLeaseError
from platform_common.execution import (
    ExecutionCommand,
    ExecutionDisposition,
    ExecutionDispositionType,
    LeaseIdentity,
)


@pytest.mark.anyio
async def test_missing_model_cannot_generate_fixture_success() -> None:
    result = await create_generate_answer_node()({"run_id": str(uuid4())})
    assert result["status"] == "failed"
    assert result["error_code"] == "execution_backend_unavailable"


@pytest.mark.anyio
async def test_executor_without_input_loader_does_not_begin_run() -> None:
    lease = LeaseIdentity(
        tenant_id=str(uuid4()),
        workspace_id=str(uuid4()),
        job_id=str(uuid4()),
        run_id=str(uuid4()),
        leased_by="worker",
        attempt=1,
        lease_token=str(uuid4()),
    )
    executor = LangGraphRunExecutor(state_owner=None, checkpointer=PostgresCheckpointSaver())  # type: ignore[arg-type]
    result = await executor.execute(ExecutionCommand(lease_identity=lease, payload_ref="fixture"))
    assert result.disposition == ExecutionDispositionType.DENIED
    assert not result.terminal


def test_checkpoint_keyring_and_scope_are_required() -> None:
    lease = LeaseIdentity(
        tenant_id=str(uuid4()),
        workspace_id=str(uuid4()),
        job_id=str(uuid4()),
        run_id=str(uuid4()),
        leased_by="worker",
        attempt=1,
        lease_token=str(uuid4()),
    )
    saver = PostgresCheckpointSaver(lease_identity=lease)
    with pytest.raises(CheckpointKeyUnavailableError):
        saver._resolve_keyring()
    other = build_thread_id(
        tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=str(uuid4())
    )
    with pytest.raises(LostLeaseError):
        saver._trusted_lease(other, {})


@pytest.mark.anyio
@pytest.mark.parametrize("boundary", ["begin", "read", "input", "graph"])
@pytest.mark.parametrize("lost_lease", [False, True])
async def test_executor_contains_boundary_failures(monkeypatch, boundary, lost_lease):
    lease = LeaseIdentity(
        tenant_id=str(uuid4()),
        workspace_id=str(uuid4()),
        job_id=str(uuid4()),
        run_id=str(uuid4()),
        leased_by="worker",
        attempt=1,
        lease_token=str(uuid4()),
    )
    owner = SimpleNamespace(
        begin_execution=AsyncMock(return_value=(SimpleNamespace(success=True), None, None)),
        fail_execution=AsyncMock(),
    )
    saver = SimpleNamespace(aget_tuple=AsyncMock(return_value=None))
    saver.bind_lease = lambda _: saver
    loader = AsyncMock(return_value={"run_id": lease.run_id})
    graph = SimpleNamespace(ainvoke=AsyncMock(return_value={}))
    operation = {
        "begin": owner.begin_execution,
        "read": saver.aget_tuple,
        "input": loader,
        "graph": graph.ainvoke,
    }[boundary]
    operation.side_effect = LostLeaseError("stale") if lost_lease else OSError("private details")
    monkeypatch.setattr(graph_executor, "compile_execution_graph", lambda *args, **kwargs: graph)
    executor = LangGraphRunExecutor(
        state_owner=owner,
        checkpointer=saver,
        model_caller=AsyncMock(),
        input_loader=loader,
        result_stager=AsyncMock(),
    )
    result = await executor.execute(ExecutionCommand(lease_identity=lease, payload_ref="fixture"))
    assert result.disposition == (
        ExecutionDispositionType.LOST_LEASE
        if lost_lease
        else ExecutionDispositionType.BLOCKED_UNKNOWN
    )
    assert result.terminal is False
    assert "private details" not in (result.message or "")
    owner.fail_execution.assert_not_awaited()
    if boundary != "graph":
        graph.ainvoke.assert_not_awaited()


@pytest.mark.anyio
async def test_executor_preserves_state_owner_lost_lease(monkeypatch):
    lease = LeaseIdentity(
        tenant_id=str(uuid4()),
        workspace_id=str(uuid4()),
        job_id=str(uuid4()),
        run_id=str(uuid4()),
        leased_by="worker",
        attempt=1,
        lease_token=str(uuid4()),
    )
    lost = ExecutionDisposition(
        disposition=ExecutionDispositionType.LOST_LEASE,
        lease_identity=lease,
        terminal=False,
        error_code="lost_lease",
    )
    owner = SimpleNamespace(
        begin_execution=AsyncMock(return_value=(SimpleNamespace(success=True), None, None)),
        fail_execution=AsyncMock(return_value=lost),
    )
    saver = SimpleNamespace(aget_tuple=AsyncMock(return_value=object()))
    saver.bind_lease = lambda _: saver
    graph = SimpleNamespace(
        ainvoke=AsyncMock(
            return_value={
                "status": "failed",
                "error_code": "invalid_execution_input",
                "error_message": "Invalid input",
            }
        )
    )
    monkeypatch.setattr(graph_executor, "compile_execution_graph", lambda *args, **kwargs: graph)
    loader = AsyncMock()
    executor = LangGraphRunExecutor(
        state_owner=owner,
        checkpointer=saver,
        model_caller=AsyncMock(),
        input_loader=loader,
        result_stager=AsyncMock(),
    )
    result = await executor.execute(ExecutionCommand(lease_identity=lease, payload_ref="fixture"))
    assert result is lost
    loader.assert_not_awaited()
    assert graph.ainvoke.call_args.args[0] is None


@pytest.mark.anyio
async def test_graph_completion_requires_explicit_authoritative_finalizer(monkeypatch):
    lease = LeaseIdentity(
        tenant_id=str(uuid4()),
        workspace_id=str(uuid4()),
        job_id=str(uuid4()),
        run_id=str(uuid4()),
        leased_by="worker",
        attempt=1,
        lease_token=str(uuid4()),
    )
    owner = SimpleNamespace(
        begin_execution=AsyncMock(return_value=(SimpleNamespace(success=True), None, None)),
        complete_execution=AsyncMock(),
        fail_execution=AsyncMock(),
    )
    saver = SimpleNamespace(aget_tuple=AsyncMock(return_value=object()))
    saver.bind_lease = lambda _: saver
    graph = SimpleNamespace(
        ainvoke=AsyncMock(
            return_value={
                "status": "completed",
                "finalization_intent": {"success": True},
            }
        )
    )
    monkeypatch.setattr(graph_executor, "compile_execution_graph", lambda *args, **kwargs: graph)
    executor = LangGraphRunExecutor(
        state_owner=owner,
        checkpointer=saver,
        model_caller=AsyncMock(),
        input_loader=AsyncMock(),
        result_stager=AsyncMock(),
    )
    result = await executor.execute(ExecutionCommand(lease_identity=lease, payload_ref="fixture"))
    assert result.disposition == ExecutionDispositionType.BLOCKED_UNKNOWN
    assert result.terminal is False
    owner.complete_execution.assert_not_awaited()
    owner.fail_execution.assert_not_awaited()


@pytest.mark.anyio
async def test_begin_authority_denial_is_not_assumed_to_have_closed_run():
    lease = LeaseIdentity(
        tenant_id=str(uuid4()),
        workspace_id=str(uuid4()),
        job_id=str(uuid4()),
        run_id=str(uuid4()),
        leased_by="worker",
        attempt=1,
        lease_token=str(uuid4()),
    )
    owner = SimpleNamespace(
        begin_execution=AsyncMock(
            return_value=(
                BeginExecutionResult(
                    success=False,
                    started=False,
                    timed_out=False,
                    error_code="execution_authority_denied",
                ),
                None,
                None,
            )
        )
    )
    executor = LangGraphRunExecutor(
        state_owner=owner,
        checkpointer=PostgresCheckpointSaver(),
        model_caller=AsyncMock(),
        input_loader=AsyncMock(),
        result_stager=AsyncMock(),
    )
    result = await executor.execute(ExecutionCommand(lease_identity=lease, payload_ref="fixture"))
    assert result.disposition == ExecutionDispositionType.DENIED
    assert result.terminal is False
