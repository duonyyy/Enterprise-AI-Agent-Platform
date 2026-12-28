"""Child process for the owned PostgreSQL checkpoint restart test."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path

from agent_runtime.engines.langgraph import graph as execution_graph
from agent_runtime.persistence.checkpoint_crypto import CheckpointKeyring
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver, build_thread_id
from agent_runtime.persistence.database import set_rls_context
from platform_common.execution import LeaseIdentity
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def main() -> None:
    fixture = json.loads(os.environ["CHECKPOINT_PROCESS_FIXTURE"])
    lease = LeaseIdentity(**fixture["lease"])
    engine = create_async_engine(fixture["url"])
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @contextlib.asynccontextmanager
    async def scoped(tenant: str, workspace: str, user: str | None = None):
        async with factory() as session, session.begin():
            await set_rls_context(session, tenant_id=tenant, workspace_id=workspace, user_id=user)
            yield session

    saver = PostgresCheckpointSaver(
        session_factory=scoped,
        keyring=CheckpointKeyring.from_primary(bytes.fromhex(fixture["key"])),
        lease_identity=lease,
    )
    assert lease.run_id is not None
    thread = build_thread_id(
        tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=lease.run_id
    )
    config = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
    if fixture["mode"].startswith("graph_"):
        # These callbacks are controlled model/staging fixtures, never provider calls.
        events = Path(fixture["events_path"])

        def record(name: str) -> None:
            with events.open("a", encoding="utf-8") as stream:
                stream.write(name + "\n")

        original_prepare = execution_graph.prepare_context_node

        async def prepare(state):
            record("prepare")
            return await original_prepare(state)

        execution_graph.prepare_context_node = prepare

        async def model(state, request_id):
            record("model:" + str(request_id))
            return {"outcome": "answer", "text": "controlled fixture", "finish_reason": "stop"}

        async def stage(state):
            record("stage")
            return {"success": True, "outcome": "answer", "fixture": True}

        generation_writes_committed = asyncio.Event()

        class PausingSaver(PostgresCheckpointSaver):
            async def aput_writes(self, config, writes, task_id, task_path=""):
                await super().aput_writes(config, writes, task_id, task_path)
                if any(channel == "generation_output" for channel, _ in writes):
                    generation_writes_committed.set()

            async def aput(self, config, checkpoint, metadata, new_versions):
                values = checkpoint.get("channel_values", {})
                pause = values.get("generation_output") and not values.get("finalization_intent")
                if pause and fixture["mode"] == "graph_before":
                    # The 07-B recovery claim starts at durable pending writes.
                    # The earlier provider-response window belongs to 07-C receipts.
                    await asyncio.wait_for(generation_writes_committed.wait(), timeout=10)
                    print("READY", flush=True)
                    await asyncio.Event().wait()
                result = await super().aput(config, checkpoint, metadata, new_versions)
                if pause and fixture["mode"] == "graph_after":
                    print("READY", flush=True)
                    await asyncio.Event().wait()
                return result

        graph_saver = PausingSaver(
            session_factory=scoped,
            keyring=CheckpointKeyring.from_primary(bytes.fromhex(fixture["key"])),
            lease_identity=lease,
        )
        graph = execution_graph.compile_execution_graph(graph_saver, model, stage)
        if fixture["mode"] == "graph_resume":
            stored = await graph_saver.aget_tuple(config)
            assert stored is not None
            if fixture["boundary"] == "before":
                assert not stored.checkpoint["channel_values"].get("generation_output")
                assert any(
                    channel == "generation_output" for _, channel, _ in stored.pending_writes
                )
            else:
                assert (
                    stored.checkpoint["channel_values"]["generation_output"]["text"]
                    == "controlled fixture"
                )
            result = await graph.ainvoke(None, config, durability="sync")
            assert result["status"] == "completed"
            assert result["finalization_intent"]["success"] is True
            assert (await graph.aget_state(config)).next == ()
            print("RECOVERED", flush=True)
        else:
            await graph.ainvoke(
                {
                    "run_id": lease.run_id,
                    "inputs": {"prompt": "controlled fixture"},
                    "spec": {
                        "mode": "fixed_plan",
                        "persona": {"instructions": "Fixture instructions"},
                    },
                },
                config,
                durability="sync",
            )
            raise AssertionError("Process must be killed at the selected checkpoint boundary")
    elif fixture["mode"] == "write":
        await saver.aput(
            config,
            {
                "v": 1,
                "id": "owned-process-checkpoint",
                "ts": "2026-11-28T00:00:00Z",
                "channel_values": {"step": 1},
            },
            {"step": 1},
            {"step": 1},
        )
        config["configurable"]["checkpoint_id"] = "owned-process-checkpoint"
        await saver.aput_writes(
            config, [("result", {"value": "fixture"})], "owned-task", "step/task"
        )
        print("READY", flush=True)
        await asyncio.Event().wait()
    else:
        checkpoint = await saver.aget_tuple(config)
        assert checkpoint is not None
        assert checkpoint.checkpoint["id"] == "owned-process-checkpoint"
        assert checkpoint.pending_writes == [("owned-task", "result", {"value": "fixture"})]
        print("RECOVERED", flush=True)
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
