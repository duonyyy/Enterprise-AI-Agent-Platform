"""Abrupt process exits at approval park boundaries on the caller-owned test fixture."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

from agent_runtime.application.execution import tool_approval
from agent_runtime.application.execution.grant import ExecutionGrant
from agent_runtime.persistence.checkpoint_crypto import CheckpointKeyring
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver
from platform_common.approval_intent import PURPOSE, ApprovalIntent
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.execution import LeaseIdentity
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.rls import set_rls_context
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


async def main(path: Path, boundary: str) -> None:
    args = json.loads(path.read_bytes())
    grant = ExecutionGrant.from_dict(args["grant"])
    scope = UUID(grant.tenant_id), UUID(grant.workspace_id)
    engine = create_async_engine(args["async_database_url"])
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def scoped(t, w, u=None):
        async with factory() as session, session.begin():
            await set_rls_context(session, tenant_id=t, workspace_id=w, user_id=u)
            yield session

    store = S3SigV4ObjectStore(
        endpoint=args["s3_url"], access_key=args["s3_user"], secret_key=args["s3_key"], bucket=args["s3_bucket"]
    )
    parents = RedisIngestSessionAuthority(args["redis_url"])
    keys = ScopedRuntimeKeyResolver({
        ("agent-runtime", *scope, PURPOSE, "fixture"): bytes.fromhex(args["intent_key"])
    })

    class CrashSaver(PostgresCheckpointSaver):
        def bind_lease(self, lease_identity):
            # The inherited binder creates an ordinary saver instance. Crash
            # hooks are deliberately attached only in this test process.
            bound = super().bind_lease(lease_identity)
            persist = bound.aput

            async def checkpoint(*a, **kw):
                if boundary == "before_checkpoint":
                    os._exit(23)
                result = await persist(*a, **kw)
                if boundary == "after_checkpoint":
                    os._exit(23)
                return result

            bound.aput = checkpoint
            return bound

    append = tool_approval.append_approval_event
    if boundary == "before_wait_commit":
        async def append_and_crash(*a, **kw):
            await append(*a, **kw)
            os._exit(23)
        tool_approval.append_approval_event = append_and_crash
    try:
        approval = await tool_approval.park_tool_approval(
            sessions=scoped, outbox=PostgresOutboxEventBus(factory),
            saver=CrashSaver(session_factory=scoped, keyring=CheckpointKeyring(bytes.fromhex(args["checkpoint_key"]))),
            store=store, keys=keys, key_id="fixture", sessions_authority=parents,
            lease=LeaseIdentity(**args["lease"]), grant=grant,
            intent=ApprovalIntent.model_validate_json(json.dumps(args["intent"])),
        )
        if boundary == "after_wait_commit":
            os._exit(23)
        print(approval, flush=True)
    finally:
        await store.aclose()
        await parents.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), sys.argv[2]))
