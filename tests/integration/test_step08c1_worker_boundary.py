"""C1 queue safeguards on real app-role PostgreSQL; RECONCILE test adapters only.

No fixture pretends to issue Knowledge authority. Ingest positive/activation
tests remain blocked until the issuer and processing schema are approved.
"""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import uuid4

import psycopg
import pytest
from jobs_worker.leases import LostJobLeaseError, require_current_lease
from jobs_worker.worker import JobExecutionError, JobType, JobWorker
from platform_common.execution import ExecutionDisposition, ExecutionDispositionType
from sqlalchemy import URL, text

pytestmark = pytest.mark.integration


class BenignAdapter:
    """Test-only controllable asynchronous work; never a production parser."""

    def __init__(self, disposition=ExecutionDispositionType.COMPLETED):
        self.disposition = disposition

    async def execute(self, command):
        return ExecutionDisposition(self.disposition, command.lease_identity)


@pytest.fixture
def queue(migrated_database):
    t, w, other_w, foreign_t, foreign_w = [uuid4() for _ in range(5)]
    owner = migrated_database["owner_url"]
    with psycopg.connect(owner) as conn:
        for tenant in (t, foreign_t):
            conn.execute(
                "INSERT INTO iam.tenants(id,slug,name) VALUES(%s,%s,'C1 fixture')",
                (tenant, str(tenant)),
            )
        for tenant, workspace in ((t, w), (t, other_w), (foreign_t, foreign_w)):
            conn.execute(
                "INSERT INTO iam.workspaces(tenant_id,id,slug,name) VALUES(%s,%s,%s,'C1 fixture')",
                (tenant, workspace, str(workspace)),
            )
    info = psycopg.conninfo.conninfo_to_dict(migrated_database["app_url"])
    url = URL.create(
        "postgresql+psycopg",
        username=info["user"],
        password=info["password"],
        host=info["host"],
        port=int(info["port"]),
        database=info["dbname"],
    )
    workers = []

    def worker(**kwargs):
        instance = JobWorker(
            url.render_as_string(hide_password=False),
            str(t),
            str(w),
            worker_id="reused-worker",
            heartbeat_interval_seconds=0.03,
            async_handlers={JobType.RECONCILE: BenignAdapter()},
            **kwargs,
        )
        workers.append(instance)
        return instance

    def seed(kind="reconcile", max_attempts=3):
        job = uuid4()
        with psycopg.connect(owner) as conn:
            conn.execute(
                "INSERT INTO runtime.jobs(tenant_id,workspace_id,id,job_type,max_attempts) VALUES(%s,%s,%s,%s,%s)",
                (t, w, job, kind, max_attempts),
            )
        return job

    def state(job):
        with psycopg.connect(owner) as conn:
            return conn.execute(
                "SELECT status,leased_by,lease_token,attempt,leased_until,available_at,payload_ref,closed_reason FROM runtime.jobs WHERE id=%s",
                (job,),
            ).fetchone()

    yield {
        "owner": owner,
        "app": migrated_database["app_url"],
        "worker": worker,
        "seed": seed,
        "state": state,
        "t": t,
        "w": w,
        "other_w": other_w,
        "foreign_t": foreign_t,
        "foreign_w": foreign_w,
    }
    for instance in workers:
        instance._engine.dispose()


def test_competing_claimers_and_reused_worker_token_cannot_write(queue):
    job = queue["seed"]()
    workers = [queue["worker"](), queue["worker"]()]
    barrier = threading.Barrier(2)

    def claim(worker):
        barrier.wait(timeout=5)
        return worker.lease_next_job()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, workers))
    assert sum(c is not None for c in claims) == 1
    old = next(c for c in claims if c is not None)
    with psycopg.connect(queue["owner"]) as conn:
        conn.execute(
            "UPDATE runtime.jobs SET leased_until=clock_timestamp()-interval '1 second' WHERE id=%s",
            (job,),
        )
    assert not workers[0].extend_lease(old)
    assert workers[0].reclaim_expired_leases() >= 1
    with psycopg.connect(queue["owner"]) as conn:
        conn.execute("UPDATE runtime.jobs SET available_at=clock_timestamp() WHERE id=%s", (job,))
    new = workers[0].lease_next_job()
    assert new.attempt == old.attempt + 1
    assert new.leased_by == old.leased_by
    assert new.lease_token != old.lease_token
    before = queue["state"](job)
    assert not workers[0].extend_lease(old)
    for operation in (
        lambda: workers[0]._complete(old),
        lambda: workers[0]._fail(old, RuntimeError()),
        lambda: workers[0]._fail(old, RuntimeError(), retry=False),
    ):
        with pytest.raises(LostJobLeaseError):
            operation()
        assert queue["state"](job) == before
    with pytest.raises(LostJobLeaseError), workers[0]._engine.begin() as conn:
        workers[0]._set_scope(conn)
        require_current_lease(conn, old.to_lease_identity())
        pytest.fail("Stale lease passed the activation transaction guard")
    assert queue["state"](job) == before
    workers[0]._complete(new)
    assert queue["state"](job)[0] == "done"


@pytest.mark.parametrize("mutation", ["attempt", "worker", "tenant", "workspace", "run", "token"])
def test_full_identity_fence_denies_without_mutating_database(queue, mutation):
    job = queue["seed"]()
    worker = queue["worker"]()
    claim = worker.lease_next_job()
    changes = {
        "attempt": {"attempt": claim.attempt + 1},
        "worker": {"leased_by": "other"},
        "tenant": {"tenant_id": str(queue["foreign_t"])},
        "workspace": {"workspace_id": str(queue["other_w"])},
        "run": {"run_id": str(uuid4())},
        "token": {"lease_token": str(uuid4())},
    }
    invalid = replace(claim, **changes[mutation])
    before = queue["state"](job)
    assert worker.extend_lease(invalid) is False
    for operation in (
        lambda: worker._complete(invalid),
        lambda: worker._fail(invalid, RuntimeError()),
    ):
        with pytest.raises((LostJobLeaseError, JobExecutionError)):
            operation()
    assert queue["state"](job) == before


def test_no_handler_or_authority_never_consumes_ingest(queue):
    job = queue["seed"]("ingest")
    worker = queue["worker"]()
    # Even a supplied handler is not an authority verifier. Covers NULL and
    # arbitrary non-NULL references without inventing a reviewed credential.
    worker._async_handlers[JobType.INGEST] = BenignAdapter()
    worker._handlers[JobType.INGEST] = lambda _: None
    for ref in (None, "invalid-authority-ref", str(uuid4())):
        with psycopg.connect(queue["owner"]) as conn:
            conn.execute("UPDATE runtime.jobs SET payload_ref=%s WHERE id=%s", (ref, job))
        before = queue["state"](job)
        assert worker.lease_next_job() is None
        assert queue["state"](job) == before
    reconcile = queue["seed"]()
    gated = queue["worker"](require_execution_authority=True)
    assert gated.lease_next_job() is None
    assert queue["state"](reconcile)[0:4] == ("queued", None, None, 0)
    worker._async_handlers.clear()
    assert worker.lease_next_job() is None
    worker._async_handlers[JobType.RECONCILE] = object()
    assert worker.lease_next_job() is None
    assert queue["state"](reconcile)[0:4] == ("queued", None, None, 0)


def test_transaction_rollback_and_app_role_rls(queue):
    job = queue["seed"]()
    worker = queue["worker"]()
    claim = worker.lease_next_job()
    before = queue["state"](job)
    with pytest.raises(RuntimeError, match="rollback probe"), worker._engine.begin() as conn:
        worker._set_scope(conn)
        require_current_lease(conn, claim.to_lease_identity())
        conn.execute(
            text(
                "UPDATE runtime.jobs SET payload_ref='synthetic-staging' WHERE id=CAST(:job AS uuid)"
            ),
            {"job": str(job)},
        )
        raise RuntimeError("rollback probe")
    assert queue["state"](job) == before
    with psycopg.connect(queue["app"]) as conn:
        assert conn.execute(
            "SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ).fetchone() == (False, False)
        for tenant, workspace in (
            (None, None),
            (queue["t"], queue["other_w"]),
            (queue["foreign_t"], queue["foreign_w"]),
        ):
            conn.execute(
                "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                (str(tenant) if tenant else "", str(workspace) if workspace else ""),
            )
            assert conn.execute(
                "SELECT count(*) FROM runtime.jobs WHERE id=%s", (job,)
            ).fetchone() == (0,)
            assert (
                conn.execute(
                    "UPDATE runtime.jobs SET payload_ref='denied' WHERE id=%s", (job,)
                ).rowcount
                == 0
            )
    assert queue["state"](job) == before


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["complete", "cancel", "lost", "timeout", "stop"])
async def test_slow_benign_adapter_keeps_heartbeat_and_cancellation_responsive(queue, mode):
    job = queue["seed"]()
    worker = queue["worker"](extension_timeout_seconds=0.3 if mode == "timeout" else 5)
    entered, exited = asyncio.Event(), asyncio.Event()
    release = threading.Event()

    class SlowAdapter:
        async def execute(self, command):
            entered.set()
            try:
                await asyncio.to_thread(release.wait, 5)
                return ExecutionDisposition(
                    ExecutionDispositionType.COMPLETED, command.lease_identity
                )
            finally:
                release.set()
                exited.set()

    worker._async_handlers[JobType.RECONCILE] = SlowAdapter()
    claim = worker.lease_next_job()
    task = asyncio.create_task(worker.process_job_async(claim))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        initial = queue["state"](job)[4]
        async with asyncio.timeout(2):
            while queue["state"](job)[4] <= initial:
                await asyncio.sleep(0.01)
        assert not task.done(), "Slow handler must still be running after a heartbeat"
        if mode == "complete":
            release.set()
            assert await asyncio.wait_for(task, 2) is True
            assert queue["state"](job)[0] == "done"
        elif mode == "timeout":
            assert await asyncio.wait_for(task, 2) is False
            assert queue["state"](job)[0] == "dead"
            assert queue["state"](job)[7] == "outcome_unknown"
        elif mode == "lost":
            with psycopg.connect(queue["owner"]) as conn:
                conn.execute(
                    "UPDATE runtime.jobs SET status='dead',lease_token=NULL,leased_by=NULL,leased_until=NULL WHERE id=%s",
                    (job,),
                )
            before = queue["state"](job)
            assert await asyncio.wait_for(task, 2) is False
            assert queue["state"](job) == before
        else:
            if mode == "stop":
                worker.stop()
            else:
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            assert queue["state"](job)[0] == "leased"
        assert exited.is_set()
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_explicit_safe_retry_is_bounded_by_job_limit(queue):
    job = queue["seed"](max_attempts=1)
    worker = queue["worker"]()
    worker._async_handlers[JobType.RECONCILE] = BenignAdapter(
        ExecutionDispositionType.RETRY_SCHEDULED
    )
    claim = worker.lease_next_job()
    assert not await worker.process_job_async(claim)
    assert queue["state"](job)[0] == "dead"
    assert queue["state"](job)[7] == "attempts_exhausted"


@pytest.mark.anyio
@pytest.mark.parametrize("operation", ["heartbeat", "complete", "retry", "fail"])
async def test_fence_checks_database_clock_after_lock_wait(queue, operation):
    job = queue["seed"]()
    worker = queue["worker"]()
    claim = worker.lease_next_job()
    actions = {
        "heartbeat": lambda: worker.extend_lease(claim),
        "complete": lambda: worker._complete(claim),
        "retry": lambda: worker._fail(claim, RuntimeError()),
        "fail": lambda: worker._fail(claim, RuntimeError(), retry=False),
    }
    task = None
    try:
        with psycopg.connect(queue["owner"]) as blocker:
            blocker.execute(
                "UPDATE runtime.jobs SET leased_until=clock_timestamp()+interval '0.4 seconds' WHERE id=%s",
                (job,),
            )
            task = asyncio.create_task(asyncio.to_thread(actions[operation]))
            async with asyncio.timeout(0.9):
                while True:
                    blocker.execute("SELECT pg_stat_clear_snapshot()")
                    waiting = blocker.execute(
                        "SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock' AND query LIKE 'SELECT id FROM runtime.jobs%')"
                    ).fetchone()[0]
                    if waiting:
                        assert blocker.execute(
                            "SELECT clock_timestamp()<leased_until FROM runtime.jobs WHERE id=%s",
                            (job,),
                        ).fetchone()[0]
                        break
                    assert not task.done()
                    await asyncio.sleep(0.005)
                while blocker.execute(
                    "SELECT clock_timestamp()<leased_until FROM runtime.jobs WHERE id=%s", (job,)
                ).fetchone()[0]:
                    await asyncio.sleep(0.005)
            blocker.commit()
        before = queue["state"](job)
        if operation == "heartbeat":
            assert await asyncio.wait_for(task, 2) is False
        else:
            with pytest.raises(LostJobLeaseError):
                await asyncio.wait_for(task, 2)
        assert queue["state"](job) == before
    finally:
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.anyio
async def test_handler_exception_does_not_leak_content_or_blind_retry(queue, caplog):
    job = queue["seed"]()
    worker = queue["worker"]()

    class FailedAdapter:
        async def execute(self, command):
            raise RuntimeError("PRIVATE-DOCUMENT-CANARY")

    worker._async_handlers[JobType.RECONCILE] = FailedAdapter()
    claim = worker.lease_next_job()
    assert not await worker.process_job_async(claim)
    assert queue["state"](job)[0] == "dead"
    assert queue["state"](job)[7] == "outcome_unknown"
    assert "PRIVATE-DOCUMENT-CANARY" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", ["none", "wrong_fence"])
async def test_extension_requires_explicit_exact_fenced_result(queue, invalid):
    job = queue["seed"]()
    worker = queue["worker"]()

    class InvalidAdapter:
        async def execute(self, command):
            if invalid == "none":
                return None
            return ExecutionDisposition(
                ExecutionDispositionType.COMPLETED,
                replace(command.lease_identity, lease_token=str(uuid4())),
            )

    worker._async_handlers[JobType.RECONCILE] = InvalidAdapter()
    claim = worker.lease_next_job()
    with pytest.raises(JobExecutionError, match="exact fenced disposition"):
        await worker.process_job_async(claim)
    assert queue["state"](job)[0] == "dead"
    assert queue["state"](job)[7] == "outcome_unknown"
