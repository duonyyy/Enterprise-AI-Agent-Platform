"""An unknown-outcome closer cannot use a lease that expires during its lock wait."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import psycopg
import pytest
from agent_runtime.application.execution.state_owner import ExecutionStateOwner
from platform_common.execution import ExecutionDispositionType, LeaseIdentity
from platform_common.rls import set_rls_context
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.integration.model_gateway import pipeline_fixture as fixture
from tests.integration.runtime.recovery.test_gateway_receipt_replay import NoRedis


@pytest.mark.integration
@pytest.mark.anyio
async def test_failure_closer_rechecks_lease_after_real_job_lock_wait(
    migrated_database, monkeypatch
):
    monkeypatch.setattr(fixture.redis.Redis, "from_url", lambda *_: NoRedis())
    scope = fixture._seed_scope(migrated_database["owner_url"])
    job, token = uuid4(), uuid4()
    with psycopg.connect(migrated_database["owner_url"]) as conn:
        conn.execute(
            "UPDATE runtime.runs SET status='running',started_at=now(),execution_deadline_at=now()+interval '5 minutes' WHERE id=%s",
            (scope["run_id"],),
        )
        conn.execute(
            "INSERT INTO runtime.jobs (tenant_id,workspace_id,id,run_id,job_type,status,leased_by,lease_token,leased_until,attempt) VALUES (%s,%s,%s,%s,'run','leased','closer',%s,now()+interval '5 minutes',1)",
            (scope["tenant_id"], scope["workspace_id"], job, scope["run_id"], token),
        )
    lease = LeaseIdentity(
        str(scope["tenant_id"]),
        str(scope["workspace_id"]),
        str(job),
        str(scope["run_id"]),
        "closer",
        1,
        str(token),
    )
    engine = create_async_engine(
        fixture._async_url(migrated_database["app_url"]), poolclass=NullPool
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def scoped(tenant, workspace, user):
        async with factory() as session, session.begin():
            await set_rls_context(session, tenant_id=tenant, workspace_id=workspace)
            yield session

    task = None
    try:
        with psycopg.connect(migrated_database["owner_url"]) as blocker:
            blocker.execute(
                "UPDATE runtime.jobs SET leased_until=clock_timestamp()+interval '2 seconds' WHERE id=%s",
                (job,),
            )
            owner = ExecutionStateOwner(session_factory=scoped)
            task = asyncio.create_task(
                owner.fail_execution(
                    lease_identity=lease,
                    error_code="model_outcome_unknown",
                    closed_reason="outcome_unknown",
                )
            )
            async with asyncio.timeout(5):
                while True:
                    blocker.execute("SELECT pg_stat_clear_snapshot()")
                    waiting = blocker.execute(
                        "SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock' AND query LIKE '%runtime.jobs%')"
                    ).fetchone()[0]
                    if waiting:
                        assert blocker.execute(
                            "SELECT clock_timestamp()<leased_until FROM runtime.jobs WHERE id=%s",
                            (job,),
                        ).fetchone()[0], (
                            "Positive control: the lease is valid when the writer blocks"
                        )
                        break
                    if task.done():
                        raise AssertionError("Closer exited before the owned job lock barrier")
                    await asyncio.sleep(0.01)
                while not blocker.execute(
                    "SELECT clock_timestamp()>=leased_until FROM runtime.jobs WHERE id=%s", (job,)
                ).fetchone()[0]:
                    await asyncio.sleep(0.01)
            blocker.commit()
        result = await asyncio.wait_for(task, timeout=5)
        assert result.disposition == ExecutionDispositionType.LOST_LEASE
        assert not result.terminal
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            assert (
                conn.execute(
                    "SELECT status FROM runtime.runs WHERE id=%s", (scope["run_id"],)
                ).fetchone()[0]
                == "running"
            )
            assert (
                conn.execute(
                    "SELECT count(*) FROM runtime.run_events WHERE run_id=%s", (scope["run_id"],)
                ).fetchone()[0]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT count(*) FROM governance.audit_events WHERE resource_id=%s",
                    (str(scope["run_id"]),),
                ).fetchone()[0]
                == 0
            )
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()
