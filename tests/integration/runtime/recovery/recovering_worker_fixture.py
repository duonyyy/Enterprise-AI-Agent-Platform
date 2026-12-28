"""Owned subprocess harness: actual JobWorker, Gateway, graph, saver and state owner.

The explicit finalizer is a TEST fixture. Production output activation is 07-D.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

from agent_runtime.application.execution.data_adapter import ExecutionDataAdapter
from agent_runtime.application.execution.graph_executor import LangGraphRunExecutor
from agent_runtime.application.execution.state_owner import ExecutionStateOwner
from agent_runtime.application.run_data_service import RunDataService
from agent_runtime.auth import (
    RedisParentSessionVerifier,
    revalidate_runtime_authorization,
    set_parent_session_verifier,
)
from agent_runtime.llm.budget_ledger import PostgresModelBudgetLedger
from agent_runtime.llm.composition import model_gateway_resources
from agent_runtime.llm.response_receipt import (
    EncryptedResponseStore,
    ReceiptIdentity,
    StagedReceipt,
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

    async def pause(stage):
        if args.stop == stage:
            print("BARRIER:" + stage, flush=True)
            await asyncio.Event().wait()

    class BarrierSession(AsyncSession):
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
        owner = ExecutionStateOwner(session_factory=scoped, settings=settings)
        saver = Saver(session_factory=scoped, key_resolver=resolver, primary_key_id="key-exec-v1")

        async def fixture_finalizer(command, state):
            # Assert END and exact object bytes before calling the real terminal
            # owner. This fixture intentionally does not implement 07-D activation.
            config = {
                "configurable": {
                    "thread_id": build_thread_id(
                        tenant_id=tenant, workspace_id=workspace, run_id=run
                    )
                }
            }
            head = await saver.aget_tuple(config)
            assert (
                head.checkpoint["channel_values"]["finalization_intent"]
                == state["finalization_intent"]
            )
            intent = state["finalization_intent"]
            key = intent["output_ref"].removeprefix("s3://" + packet["objects"]["bucket"] + "/")
            await objects.get_verified_object(
                bucket=packet["objects"]["bucket"],
                key=key,
                expected_sha256=intent["output_sha256"],
                expected_size_bytes=intent["output_size_bytes"],
                max_bytes=4194304,
            )
            async with scoped(tenant, workspace, None) as session:
                settled = (
                    await session.execute(
                        text("""
                    SELECT count(*) FROM ops.model_reservations r JOIN ops.model_attempts a
                      ON (a.tenant_id,a.workspace_id,a.reservation_id)=(r.tenant_id,r.workspace_id,r.id)
                    WHERE r.tenant_id=:t AND r.workspace_id=:w AND r.run_id=:r
                      AND r.status='settled' AND a.response_ref IS NOT NULL
                """),
                        {"t": UUID(tenant), "w": UUID(workspace), "r": UUID(run)},
                    )
                ).scalar_one()
                assert settled == 1
                row = (
                    (
                        await session.execute(
                            text("""
                    SELECT r.id,r.operation_key,r.request_hash,a.id AS attempt_id,
                        a.response_ref,a.response_sha256,a.response_size_bytes,a.response_key_id
                    FROM ops.model_reservations r JOIN ops.model_attempts a ON
                        (a.tenant_id,a.workspace_id,a.reservation_id)=(r.tenant_id,r.workspace_id,r.id)
                    WHERE r.tenant_id=:t AND r.workspace_id=:w AND r.run_id=:r
                """),
                            {"t": UUID(tenant), "w": UUID(workspace), "r": UUID(run)},
                        )
                    )
                    .mappings()
                    .one()
                )
            await receipts.read(
                ReceiptIdentity(
                    UUID(tenant),
                    UUID(workspace),
                    UUID(run),
                    UUID(command.lease_identity.job_id),
                    UUID(row["operation_key"]),
                    row["request_hash"],
                    row["id"],
                    row["attempt_id"],
                ),
                StagedReceipt(
                    row["response_ref"],
                    row["response_sha256"],
                    row["response_size_bytes"],
                    row["response_key_id"],
                ),
            )
            disposition = await owner.complete_execution(lease_identity=command.lease_identity)
            await pause("terminal")
            return disposition

        async with model_gateway_resources(
            settings, principal_check=live, response_store=receipts, session_factory=factory
        ) as gateway:
            gateway._ledger = Ledger()
            executor = LangGraphRunExecutor(
                state_owner=owner,
                checkpointer=saver,
                model_gateway=gateway,
                model_session_factory=factory,
                data_adapter=ExecutionDataAdapter(
                    RunDataService(object_store=objects, bucket=packet["objects"]["bucket"]), scoped
                ),
                finalizer=fixture_finalizer,
                settings=settings,
            )
            worker = JobWorker(
                database_url=os.environ["FIXTURE_SYNC_DATABASE"],
                tenant_id=tenant,
                workspace_id=workspace,
                worker_id="owned-" + str(os.getpid()),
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
