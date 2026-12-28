"""Test-only child process: real Gateway/factory/auth/HTTP, deterministic crash barriers."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

from agent_contracts.model_contracts import ModelGenerationRequest, ModelMessage
from agent_runtime.application.run_data import RunDataError
from agent_runtime.auth import (
    RedisParentSessionVerifier,
    RuntimePrincipal,
    revalidate_runtime_authorization,
    set_parent_session_verifier,
)
from agent_runtime.llm.budget_ledger import PostgresModelBudgetLedger
from agent_runtime.llm.composition import model_gateway_resources
from agent_runtime.llm.errors import (
    IdempotencyConflictError,
    ModelOutcomeUnknownError,
    ModelPolicyDeniedError,
)
from agent_runtime.llm.response_receipt import EncryptedResponseStore, ReceiptIntegrityError
from agent_runtime.persistence.object_store import S3SigV4ObjectStore
from agent_runtime.settings import RuntimeSettings
from platform_common.execution import LeaseIdentity
from platform_common.rls import set_rls_context
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool


async def pause(stage: str) -> None:
    print("BARRIER:" + stage, flush=True)
    await asyncio.Event().wait()


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--packet", type=Path, required=True)
    parser.add_argument("--stop", default="")
    parser.add_argument("--action", choices=["generate", "replay", "claim"], default="generate")
    args = parser.parse_args()
    packet = json.loads(args.packet.read_text(encoding="utf-8"))
    scope = packet["scope"]
    principal = RuntimePrincipal(
        **{
            **packet["principal"],
            "scopes": frozenset(packet["principal"]["scopes"]),
            "token_scopes": frozenset(packet["principal"]["token_scopes"]),
            "roles": tuple(packet["principal"]["roles"]),
        }
    )

    class BarrierSession(AsyncSession):
        async def commit(self):
            await super().commit()
            phase = self.info.pop("crash_phase", None)
            if args.stop == "commit_ack" and phase == "settled":
                raise OSError("Owned fixture dropped acknowledgement after server commit")
            if args.action == "generate" and args.stop == phase:
                await pause(phase)

    class BarrierLedger(PostgresModelBudgetLedger):
        async def reserve(self, session, request):
            if args.stop == "before_reserve":
                await pause("before_reserve")
            result = await super().reserve(session, request)
            session.info["crash_phase"] = "reserved"
            return result

        async def mark_dispatched(self, session, **kwargs):
            result = await super().mark_dispatched(session, **kwargs)
            session.info["crash_phase"] = "dispatched"
            return result

        async def settle(self, session, **kwargs):
            if args.action == "generate" and args.stop == "response":
                await pause("response")
            result = await super().settle(session, **kwargs)
            session.info["crash_phase"] = "settled"
            return result

        async def attach_response_receipt(self, session, **kwargs):
            await super().attach_response_receipt(session, **kwargs)
            if args.stop == "pointer_tx":
                await pause("pointer_tx")

    engine = create_async_engine(
        os.environ["MODEL_CRASH_DATABASE_URL"],
        poolclass=NullPool,
        connect_args={"ssl": False},  # Owned loopback PG protocol relay only.
    )
    factory = async_sessionmaker(engine, class_=BarrierSession, expire_on_commit=False)
    settings = RuntimeSettings(
        _env_file=None,
        environment="test",
        redis_url=os.environ["MODEL_CRASH_REDIS_URL"],
        model_gateway_config_path=packet["routes_path"],
        model_gateway_allow_local_endpoints=True,
    )
    verifier = RedisParentSessionVerifier(settings)
    set_parent_session_verifier(verifier)

    @asynccontextmanager
    async def scoped(tenant, workspace, user):
        async with factory() as session, session.begin():
            await set_rls_context(session, tenant_id=tenant, workspace_id=workspace, user_id=user)
            yield session

    async def check(user):
        return await revalidate_runtime_authorization(
            user, required_scope="run:start", session_factory=scoped, settings=settings
        )

    objects = None
    resolver = None
    try:
        if args.action == "claim":
            from datetime import timedelta

            async with factory() as session, session.begin():
                leases = await PostgresModelBudgetLedger().claim_unknown_attempts(
                    session,
                    tenant_id=UUID(scope["tenant_id"]),
                    workspace_id=UUID(scope["workspace_id"]),
                    worker_id="restored-process",
                    limit=100,
                    lease_for=timedelta(minutes=1),
                )
            print(
                "RESULT:" + json.dumps({"leases": [str(x.reservation_id) for x in leases]}),
                flush=True,
            )
            return
        receipt_config = packet.get("receipt")
        objects = None
        resolver = None
        receipts = None
        lease = None
        if receipt_config:
            objects = S3SigV4ObjectStore(**receipt_config["objects"])
            resolver = ScopedRuntimeKeyResolver(
                {}
                if receipt_config.get("omit_key")
                else {
                    (
                        "agent-runtime",
                        UUID(scope["tenant_id"]),
                        UUID(scope["workspace_id"]),
                        "runtime_execution",
                        "fixture",
                    ): Path(receipt_config["key_path"]).read_bytes()
                }
            )

            class BarrierReceipts(EncryptedResponseStore):
                async def stage(self, identity, response):
                    if args.stop == "before_object":
                        await pause("before_object")
                    staged = await super().stage(identity, response)
                    if args.stop == "object":
                        await pause("object")
                    return staged

            receipts = BarrierReceipts(
                store=objects,
                bucket=receipt_config["objects"]["bucket"],
                key_resolver=resolver,
                primary_key_id="fixture",
            )
            lease = LeaseIdentity(**receipt_config["lease"])
        async with model_gateway_resources(
            settings, principal_check=check, response_store=receipts, session_factory=factory
        ) as gateway:
            # Fault hooks wrap successful ledger calls; orchestration, commits,
            # scopes, normalization and network transport remain production code.
            gateway._ledger = BarrierLedger()
            request = ModelGenerationRequest(
                requestId=UUID(packet["request_id"]),
                tenantId=UUID(scope["tenant_id"]),
                workspaceId=UUID(scope["workspace_id"]),
                modelConfigId=UUID(scope["model_id"]),
                requestedProvider="test-provider",
                requestedModel="test-model",
                messages=[ModelMessage(role="user", content="Synthetic crash recovery check.")],
            )
            async with factory() as session:
                try:
                    result = await gateway.generate(
                        session,
                        request,
                        principal=principal,
                        run_id=UUID(scope["run_id"]),
                        job_id=UUID(lease.job_id) if lease else None,
                        lease=lease,
                    )
                    print(
                        "RESULT:"
                        + json.dumps(
                            {"outcome": "generated", "request_id": str(result.request_id)}
                        ),
                        flush=True,
                    )
                except ModelOutcomeUnknownError:
                    if lease is not None:
                        from agent_runtime.application.execution.state_owner import (
                            ExecutionStateOwner,
                        )

                        outcome = await ExecutionStateOwner(
                            session_factory=scoped, settings=settings
                        ).fail_execution(
                            lease_identity=lease,
                            error_code="model_outcome_unknown",
                            closed_reason="outcome_unknown",
                        )
                        assert outcome.terminal
                    print('RESULT:{"outcome":"unknown"}', flush=True)
                except IdempotencyConflictError:
                    print('RESULT:{"outcome":"replay_conflict"}', flush=True)
                except ModelPolicyDeniedError:
                    print('RESULT:{"outcome":"denied"}', flush=True)
                except (LookupError, ReceiptIntegrityError, RunDataError):
                    print('RESULT:{"outcome":"unavailable"}', flush=True)
    finally:
        if objects is not None:
            await objects.aclose()
        if resolver is not None:
            resolver.close()
        set_parent_session_verifier(None)
        verifier.close()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
