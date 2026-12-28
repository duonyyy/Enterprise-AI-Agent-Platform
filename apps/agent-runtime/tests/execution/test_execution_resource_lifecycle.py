"""RF10: per-execution resources close on success, failure and cancellation.

External resources/executor are instrumented seams. No provider/model benchmark.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from agent_runtime import execution_api
from agent_runtime.llm import composition
from agent_runtime.settings import RuntimeSettings
from platform_common.execution import (
    ExecutionCommand,
    ExecutionDisposition,
    ExecutionDispositionType,
    LeaseIdentity,
)


@pytest.mark.parametrize(
    "outcome", ["success", "failure", "cancel", "object_init", "object_close", "gateway_init"]
)
def test_each_execution_releases_owned_resources(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    tenant, workspace = str(uuid4()), str(uuid4())
    command = ExecutionCommand(
        LeaseIdentity(tenant, workspace, str(uuid4()), str(uuid4()), "worker", 1, str(uuid4())),
        "input",
    )
    settings = RuntimeSettings(_env_file=None, environment="test", run_execution_key="00" * 32)
    counts = {
        "keys": 0,
        "keys_closed": 0,
        "objects": 0,
        "objects_closed": 0,
        "gateways": 0,
        "gateways_closed": 0,
    }

    class Keys:
        def __init__(self, scope: object) -> None:
            counts["keys"] += 1

        def close(self) -> None:
            counts["keys_closed"] += 1

    class Objects:
        async def aclose(self) -> None:
            counts["objects_closed"] += 1
            if outcome == "object_close":
                raise OSError("object close failed")

    def objects_factory(config: RuntimeSettings) -> Objects:
        if outcome == "object_init":
            raise OSError("object init failed")
        counts["objects"] += 1
        return Objects()

    @asynccontextmanager
    async def gateway_resources(*args: object, **kwargs: object):
        if outcome == "gateway_init":
            raise OSError("gateway init failed")
        counts["gateways"] += 1
        try:
            yield SimpleNamespace(r1c_profiles={})
        finally:
            counts["gateways_closed"] += 1

    expected = ExecutionDisposition(ExecutionDispositionType.COMPLETED, command.lease_identity)
    execute = AsyncMock(return_value=expected)
    if outcome == "failure":
        execute.side_effect = OSError("execution failed")
    elif outcome == "cancel":
        execute.side_effect = asyncio.CancelledError()

    monkeypatch.setattr(execution_api, "ScopedRuntimeKeyResolver", Keys)
    monkeypatch.setattr(execution_api, "create_object_store", objects_factory)
    monkeypatch.setattr(execution_api, "model_gateway_resources", gateway_resources)
    monkeypatch.setattr(execution_api, "get_session_factory", lambda: object())
    monkeypatch.setattr(
        execution_api,
        "create_langgraph_executor",
        lambda **kwargs: SimpleNamespace(execute=execute),
    )
    monkeypatch.setattr(execution_api, "create_execution_state_owner", lambda config: object())
    for name in (
        "EncryptedResponseStore",
        "PostgresCheckpointSaver",
        "ExecutionDataAdapter",
        "RunDataService",
        "ResultFinalizer",
        "RunResultService",
    ):
        monkeypatch.setattr(execution_api, name, lambda *args, **kwargs: object())
    worker = execution_api.create_receipt_worker_executor(tenant, workspace, settings)

    async def run_twice() -> None:
        for _ in range(2):
            if outcome == "success":
                assert await worker.execute(command) is expected
            else:
                error = asyncio.CancelledError if outcome == "cancel" else OSError
                with pytest.raises(error):
                    await worker.execute(command)

    asyncio.run(run_twice())
    assert counts["keys"] == counts["keys_closed"] == 2
    assert counts["objects"] == counts["objects_closed"] == (0 if outcome == "object_init" else 2)
    assert (
        counts["gateways"]
        == counts["gateways_closed"]
        == (0 if outcome in {"object_init", "gateway_init"} else 2)
    )
    assert execute.await_count == (0 if outcome in {"object_init", "gateway_init"} else 2)


def test_gateway_closes_secret_resolver_when_http_close_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[str] = []

    class Client:
        async def aclose(self) -> None:
            closed.append("http")
            raise OSError("HTTP close failed")

    class Secrets:
        def close(self) -> None:
            closed.append("secrets")

    monkeypatch.setattr(composition.httpx, "AsyncClient", lambda **kwargs: Client())
    monkeypatch.setattr(composition, "ScopedSecretResolver", Secrets)
    settings = RuntimeSettings(_env_file=None, environment="test", model_gateway_config_path="")

    async def run() -> None:
        with pytest.raises(OSError, match="HTTP close failed"):
            async with composition.model_gateway_resources(settings):
                pass

    asyncio.run(run())
    assert closed == ["http", "secrets"]
