"""Owned subprocess harness: actual JobWorker, Gateway, graph, saver and state owner.

Uses the production 07-D result finalizer with owned crash barriers.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

from agent_runtime.application.execution.data_adapter import ExecutionDataAdapter
from agent_runtime.application.execution.graph_executor import LangGraphRunExecutor
from agent_runtime.application.execution.result_finalizer import ResultFinalizer
from agent_runtime.application.execution.state_owner import ExecutionStateOwner
from agent_runtime.application.run_data_service import RunDataService
from agent_runtime.application.run_result_service import RunResultService
from agent_runtime.auth import (
    RedisParentSessionVerifier,
    revalidate_runtime_authorization,
    set_parent_session_verifier,
)
from agent_runtime.llm.budget_ledger import PostgresModelBudgetLedger
from agent_runtime.llm.composition import model_gateway_resources
from agent_runtime.llm.response_receipt import (
    EncryptedResponseStore,
)
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver, build_thread_id
from agent_runtime.persistence.object_store import S3SigV4ObjectStore
from agent_runtime.settings import RuntimeSettings
from jobs_worker.worker import JobWorker
from platform_common.rls import set_rls_context
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--packet", type=Path, required=True)
    parser.add_argument("--stop", default="")
    parser.add_argument("--recover", action="store_true")
    args = parser.parse_args()
    packet = json.loads(args.packet.read_text(encoding="utf-8"))
    tenant, workspace, run = packet["tenant"], packet["workspace"], packet["run"]

    if packet.get("claim_only"):

        class NeverExecute:
            async def execute(self, command):
                raise AssertionError("Claim-only proof must not fabricate execution")

        worker = JobWorker(
            database_url=os.environ["FIXTURE_SYNC_DATABASE"],
            tenant_id=tenant,
            workspace_id=workspace,
            worker_id="owned-claim-" + str(os.getpid()),
            lease_duration_seconds=120,
            async_run_executor=NeverExecute(),
            require_execution_authority=True,
        )
        try:
            print("READY:claim", flush=True)
            while not (args.packet.parent / "claim.release").exists():
                await asyncio.sleep(0.01)
            claimed = await asyncio.to_thread(worker.lease_next_job)
            print("CLAIM:" + (claimed.id if claimed else "none"), flush=True)
            if claimed:
                await asyncio.Event().wait()
        finally:
            worker._engine.dispose()
        return

    async def pause(stage):
        if args.stop == stage:
            print("BARRIER:" + stage, flush=True)
            while not (args.packet.parent / (stage + ".release")).exists():
                await asyncio.sleep(0.025)

    in_finalization = False
    heartbeat_waiting = threading.Event()
    activation_task = None
    execution_task = None
    fault_statements = {
        "message": "INSERT INTO runtime.messages",
        "step": "UPDATE runtime.run_steps",
        "run": "UPDATE runtime.runs SET status='succeeded'",
        "job": "UPDATE runtime.jobs SET status='done'",
        "event": "INSERT INTO runtime.run_events",
        "audit": "INSERT INTO governance.audit_events",
        "outbox": "INSERT INTO integration.outbox_events",
    }

    class BarrierSession(AsyncSession):
        async def execute(self, statement, *positional, **kwargs):
            sql = " ".join(str(statement).split())
            if (
                in_finalization
                and args.stop == "ledger_lock"
                and sql.startswith("SELECT a.response_ref,a.response_sha256")
            ):
                pid = (await super().execute(text("SELECT pg_backend_pid()"))).scalar_one()
                print("LEDGER_PID:" + str(pid), flush=True)
                await pause("ledger_lock")
            if (
                in_finalization
                and (
                    packet.get("interrupt_confirmation")
                    or packet.get("interrupt_outer_confirmation")
                )
                and sql.startswith("SELECT r.status,r.output_ref,r.output_sha256")
            ):
                outer = packet.get("interrupt_outer_confirmation")
                print("CONFIRMATION_CANCEL:" + ("outer" if outer else "sent"), flush=True)
                (execution_task if outer else activation_task).cancel()
            if (
                in_finalization
                and packet.get("heartbeat_after_terminal_commit")
                and "INSERT INTO integration.outbox_events" in sql
            ):
                # Force overlap with an open terminal transaction without
                # letting an unrelated renewal lock timeout cancel it first.
                assert await asyncio.to_thread(heartbeat_waiting.wait, 5), (
                    "Owned heartbeat did not reach its commit barrier"
                )
            try:
                result = await super().execute(statement, *positional, **kwargs)
            except Exception as exc:
                origin = getattr(exc, "orig", None)
                print(
                    "DB_ERROR:"
                    + type(exc).__name__
                    + ":"
                    + str(getattr(origin, "sqlstate", "unknown"))
                    + ":"
                    + " ".join(str(statement).split()[:2]),
                    flush=True,
                )
                raise
            selected = fault_statements.get(packet.get("terminal_fault"))
            if in_finalization and selected and selected in sql:
                print("FAULT:" + packet["terminal_fault"], flush=True)
                raise RuntimeError("Owned finalization rollback fault")
            if in_finalization and "INSERT INTO integration.outbox_events" in sql:
                await pause("terminal_tx")
            return result

        async def commit(self):
            await super().commit()
            stage = self.info.pop("stage", None)
            if stage:
                await pause(stage)

    class Ledger(PostgresModelBudgetLedger):
        async def reserve(self, session, request):
            await pause("before_reserve")
            result = await super().reserve(session, request)
            session.info["stage"] = "reserved"
            return result

        async def mark_dispatched(self, session, **kwargs):
            result = await super().mark_dispatched(session, **kwargs)
            session.info["stage"] = "dispatched"
            return result

        async def settle(self, session, **kwargs):
            result = await super().settle(session, **kwargs)
            session.info["stage"] = "settled"
            return result

        async def attach_response_receipt(self, session, **kwargs):
            await super().attach_response_receipt(session, **kwargs)
            await pause("pointer_tx")

    class Receipts(EncryptedResponseStore):
        async def stage(self, identity, response):
            await pause("response")
            result = await super().stage(identity, response)
            await pause("object")
            return result

    pending = asyncio.Event()

    class Saver(PostgresCheckpointSaver):
        def bind_lease(self, lease):
            self._lease_identity = lease
            return self

        async def aput_writes(self, config, writes, task_id, task_path=""):
            await super().aput_writes(config, writes, task_id, task_path)
            if any(channel == "generation_output" for channel, _ in writes):
                pending.set()

        async def aput(self, config, checkpoint, metadata, new_versions):
            values = checkpoint.get("channel_values", {})
            generation = values.get("generation_output") and not values.get("finalization_intent")
            if generation and args.stop == "pending":
                await asyncio.wait_for(pending.wait(), timeout=10)
                await pause("pending")
            result = await super().aput(config, checkpoint, metadata, new_versions)
            if generation:
                await pause("checkpoint")
            if values.get("finalization_intent"):
                await pause("end")
            return result

    engine = create_async_engine(os.environ["FIXTURE_ASYNC_DATABASE"], poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=BarrierSession, expire_on_commit=False)

    @asynccontextmanager
    async def scoped(t, w, u):
        async with factory() as session, session.begin():
            await set_rls_context(session, tenant_id=t, workspace_id=w, user_id=u)
            yield session

    settings = RuntimeSettings(
        _env_file=None,
        environment="test",
        redis_url=packet["redis"],
        run_execution_key=Path(packet["key"]).read_bytes().hex(),
        run_execution_grants_enabled=True,
        run_worker_execution_enabled=True,
        run_execution_max_wall_time_seconds=packet.get("wall_time", 180),
        model_gateway_config_path=packet["routes"],
        model_gateway_allow_local_endpoints=True,
    )
    verifier = RedisParentSessionVerifier(settings)
    set_parent_session_verifier(verifier)
    resolver = ScopedRuntimeKeyResolver(
        {
            (
                "agent-runtime",
                UUID(tenant),
                UUID(workspace),
                "runtime_execution",
                "key-exec-v1",
            ): Path(packet["key"]).read_bytes()
        }
    )
    objects = S3SigV4ObjectStore(**packet["objects"])
    worker = None
    try:

        class ObservedWorker(JobWorker):
            def extend_lease(self, job):
                if packet.get("heartbeat_after_terminal_commit"):
                    print("HEARTBEAT:waiting_for_terminal_commit", flush=True)
                    heartbeat_waiting.set()
                    deadline = time.monotonic() + 60
                    while not (args.packet.parent / "heartbeat.release").exists():
                        if time.monotonic() >= deadline:
                            raise RuntimeError("Owned heartbeat commit barrier was not released")
                        threading.Event().wait(0.01)
                active = super().extend_lease(job)
                if not active:
                    print("HEARTBEAT:stopped", flush=True)
                return active

        async def live(candidate):
            return await revalidate_runtime_authorization(
                candidate, required_scope="run:start", session_factory=scoped, settings=settings
            )

        receipts = Receipts(
            store=objects,
            bucket=packet["objects"]["bucket"],
            key_resolver=resolver,
            primary_key_id="key-exec-v1",
        )

        class ObservedOwner(ExecutionStateOwner):
            async def finalize_result(self, **kwargs):
                nonlocal activation_task
                activation_task = asyncio.current_task()
                await pause("before_activation")
                return await super().finalize_result(**kwargs)

            async def supervise_execution(self, lease, principal):
                active = await super().supervise_execution(lease, principal)
                print("SUPERVISOR:" + ("active" if active else "stopped"), flush=True)
                return active

        owner = ObservedOwner(session_factory=scoped, settings=settings)
        saver = Saver(session_factory=scoped, key_resolver=resolver, primary_key_id="key-exec-v1")

        finalizer = ResultFinalizer(
            owner=owner,
            receipts=receipts,
            results=RunResultService(
                session_factory=scoped,
                object_store=objects,
                bucket=packet["objects"]["bucket"],
                settings=settings,
            ),
        )

        class ObservedFinalizer:
            async def finalize(self, command, state, principal, active_saver):
                nonlocal in_finalization
                await pause("before_terminal")
                in_finalization = True
                try:
                    result = await finalizer.finalize(command, state, principal, active_saver)
                except asyncio.CancelledError:
                    print("FINALIZER_CANCELLED", flush=True)
                    raise
                except Exception as exc:
                    import traceback

                    print(
                        "FINALIZER_ERROR:"
                        + type(exc).__name__
                        + ":"
                        + repr(
                            [
                                (Path(f.filename).name, f.lineno)
                                for f in traceback.extract_tb(exc.__traceback__)
                            ]
                        ),
                        flush=True,
                    )
                    raise
                finally:
                    in_finalization = False
                await pause("terminal")
                return result

        async with model_gateway_resources(
            settings, principal_check=live, response_store=receipts, session_factory=factory
        ) as gateway:
            gateway._ledger = Ledger()

            class ObservedExecutor(LangGraphRunExecutor):
                async def execute(self, command):
                    nonlocal execution_task
                    execution_task = asyncio.current_task()
                    return await super().execute(command)

            executor = ObservedExecutor(
                state_owner=owner,
                checkpointer=saver,
                model_gateway=gateway,
                model_session_factory=factory,
                data_adapter=ExecutionDataAdapter(
                    RunDataService(object_store=objects, bucket=packet["objects"]["bucket"]), scoped
                ),
                result_finalizer=ObservedFinalizer(),
                settings=settings,
            )
            worker = ObservedWorker(
                database_url=os.environ["FIXTURE_SYNC_DATABASE"],
                tenant_id=tenant,
                workspace_id=workspace,
                worker_id="owned-" + str(os.getpid()),
                heartbeat_interval_seconds=packet.get("heartbeat_interval", 5.0),
                lease_duration_seconds=packet.get("lease_duration", 30),
                async_run_executor=executor,
                require_execution_authority=True,
            )
            if args.recover:
                print("PROGRESS:reclaim_start", flush=True)
                await asyncio.to_thread(worker.reclaim_expired_leases)
                print("PROGRESS:reclaim_end", flush=True)
            job = None
            for _ in range(120):
                job = await asyncio.to_thread(worker.lease_next_job)
                if job is not None:
                    break
                async with scoped(tenant, workspace, None) as session:
                    status = (
                        await session.execute(
                            text(
                                "SELECT status FROM runtime.runs WHERE tenant_id=:t AND workspace_id=:w AND id=:r"
                            ),
                            {"t": UUID(tenant), "w": UUID(workspace), "r": UUID(run)},
                        )
                    ).scalar_one()
                if status in {"failed", "succeeded", "cancelled", "timed_out"}:
                    print("RESULT:" + status, flush=True)
                    return
                await asyncio.sleep(0.05)
            assert job is not None, "Owned worker did not claim recoverable job"
            print("PROGRESS:claimed", flush=True)
            await pause("claimed")
            if "expected_checkpoint" in packet:
                stored = await saver.bind_lease(job.to_lease_identity()).aget_tuple(
                    {
                        "configurable": {
                            "thread_id": build_thread_id(
                                tenant_id=tenant, workspace_id=workspace, run_id=run
                            )
                        }
                    }
                )
                assert stored.checkpoint["id"] == packet["expected_checkpoint"]
                assert len(stored.pending_writes) == packet["expected_pending"]
            result = await worker.process_job_async(job)
            print("RESULT:" + ("completed" if result else "not_completed"), flush=True)
    finally:
        if worker is not None:
            worker._engine.dispose()
        await objects.aclose()
        resolver.close()
        verifier.close()
        set_parent_session_verifier(None)
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
