"""Kill a compaction worker and recover with a new lease and no original request."""

import asyncio
import multiprocessing
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from agent_contracts.compaction_spec import CompactionRequest
from agent_runtime.auth import RedisParentSessionVerifier
from agent_runtime.context.compactor import CompactionPlanner
from agent_runtime.persistence.checkpoint_crypto import CheckpointKeyring
from agent_runtime.persistence.checkpoint_saver import (
    CheckpointConflictError,
    PostgresCheckpointSaver,
)
from agent_runtime.persistence.compaction_attempts import AttemptIdentity, read_state
from agent_runtime.persistence.compaction_store import CompactionStore
from agent_runtime.settings import RuntimeSettings
from platform_common.compaction_envelope import CompactionEnvelope
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.runtime_keys import ScopedRuntimeKeyResolver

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
from tests.integration.runtime.checkpoints.test_langgraph_persistence import (
    _make_async_scoped_factory,
)
from tests.integration.runtime.execution.test_admission import TEST_BUCKET
from tests.unit.context.test_extractive_compactor import fixture_counter


def _compact(app_url, lease, key, encryption_key, redis_url, minio, request_json, phase, pipe):
    commit_barrier = None

    async def pause(request_id, object_version=None):
        pipe.send((str(request_id), object_version))
        await asyncio.Event().wait()

    class PausingSaver(PostgresCheckpointSaver):
        async def _write_context(self, session, lease, run, payload, state, **options):
            nonlocal commit_barrier
            head = await super()._write_context(session, lease, run, payload, state, **options)
            if request_json is not None and state.active_artifact:
                position = (
                    state.activation_receipts[-1].request_id,
                    state.active_artifact.object_version,
                )
                if phase == "uncommitted":
                    await pause(*position)
                if phase == "commit_ack":
                    commit_barrier = position
            return head

    async def run():
        settings = RuntimeSettings(
            redis_url=redis_url, run_execution_key=key.hex(), s3_bucket=TEST_BUCKET
        )
        verifier = RedisParentSessionVerifier(settings)
        keys = ScopedRuntimeKeyResolver(
            {
                (
                    "agent-runtime",
                    UUID(lease.tenant_id),
                    UUID(lease.workspace_id),
                    "runtime_compaction",
                    "v1",
                ): encryption_key
            }
        )
        try:
            async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                objects = S3SigV4ObjectStore(
                    endpoint=minio[0],
                    access_key=minio[1],
                    secret_key=minio[2],
                    bucket=TEST_BUCKET,
                    client=client,
                )
                session_factory = _make_async_scoped_factory(app_url)

                @asynccontextmanager
                async def scoped(tenant, workspace, user):
                    async with session_factory(tenant, workspace, user) as session:
                        yield session
                    if commit_barrier is not None:
                        await pause(*commit_barrier)

                saver = PausingSaver(
                    session_factory=scoped,
                    lease_identity=lease,
                    keyring=CheckpointKeyring.from_primary(key),
                )
                store = CompactionStore(
                    saver, objects, CompactionEnvelope(keys, "v1"), settings, verifier
                )
                if request_json is not None:
                    original = CompactionRequest.model_validate_json(request_json)
                    if phase == "before_reserve":
                        await pause(original.request_id)
                    request = await store.reserve_attempt(original)
                    if phase == "reserved":
                        await pause(request.request_id)
                    candidate = CompactionPlanner().plan(request, fixture_counter()).candidate
                    assert candidate is not None
                    if phase == "candidate":
                        await pause(request.request_id)

                    async def pause_put(response):
                        if response.request.method == "PUT" and response.status_code == 200:
                            version = response.headers["x-amz-version-id"]
                            await pause(request.request_id, version)

                    if phase == "put_ack":
                        client.event_hooks["response"].append(pause_put)
                    handle = await store.materialize(request, candidate)
                    if phase in {"active", "uncommitted", "commit_ack"}:
                        await store.activate(request, handle)
                    await pause(request.request_id, handle.object_version)

                recovered = await store.recover_active()
                if phase == "before_reserve":
                    assert recovered is None
                    with pytest.raises(
                        CheckpointConflictError, match="lacks a recoverable reservation"
                    ):
                        await store.recover_reservation()
                    pipe.send(("absent", None, None))
                    return
                if recovered is None:
                    request = await store.recover_reservation()
                    candidate = CompactionPlanner().plan(request, fixture_counter()).candidate
                    assert candidate is not None
                    handle = await store.materialize(request, candidate)
                    await store.activate(request, handle)
                    recovered = await store.recover_active()
                assert recovered is not None
                request, candidate = recovered
                receipt = await store.resolve(request)
                assert receipt and receipt.context_revision == 1
                pipe.send(
                    (
                        str(request.request_id),
                        receipt.artifact.object_version,
                        AttemptIdentity.from_request(request).receipt.input_digest,
                    )
                )
        finally:
            verifier.close()
            keys.close()
            pipe.close()

    asyncio.run(run())


@pytest.mark.integration
@pytest.mark.anyio
@pytest.mark.parametrize(
    "phase",
    [
        "before_reserve",
        "reserved",
        "candidate",
        "put_ack",
        "staged",
        "uncommitted",
        "commit_ack",
        "active",
    ],
)
async def test_compaction_process_recovers_pinned_request(
    case, prepared_run, versioned, redis_cluster, phase
):
    make_store, original, _, _ = prepared_run
    before = case.counts()
    context = multiprocessing.get_context("spawn")
    minio = (versioned["url"], versioned["app_user"], versioned["app_secret"])

    def start(lease, request_json):
        receiver, sender = context.Pipe(duplex=False)
        worker = context.Process(
            target=_compact,
            args=(
                case.app,
                lease,
                case.key,
                case.envelope_key,
                redis_cluster["url"],
                minio,
                request_json,
                phase,
                sender,
            ),
        )
        worker.start()
        sender.close()
        return worker, receiver

    worker, pipe = start(case.lease, original.model_dump_json())
    try:
        assert pipe.poll(30), "Worker never reached its durable boundary"
        request_id, original_version = pipe.recv()
    finally:
        if worker.is_alive():
            worker.kill()
        worker.join(timeout=10)
        pipe.close()
    assert worker.exitcode not in (0, None)

    at_crash = case.counts()
    committed = phase in {"active", "commit_ack"}
    if phase == "before_reserve":
        assert at_crash == before
        source_digest = None
    else:
        assert at_crash[1] == before[1] + (2 if committed else 1)
        if committed:
            current = await make_store().recover_active()
            assert current is not None
            reserved, candidate = current
            assert candidate.request_id == reserved.request_id
        else:
            reserved = await make_store().recover_reservation()
        assert str(reserved.request_id) == request_id
        source_digest = AttemptIdentity.from_request(reserved).receipt.input_digest

    replacement = replace(
        case.lease,
        leased_by="cp04-replacement",
        lease_token=str(uuid4()),
        attempt=case.lease.attempt + 1,
    )
    with psycopg.connect(case.owner) as connection:
        connection.execute(
            "UPDATE runtime.jobs SET leased_by=%s, lease_token=%s, attempt=%s, "
            "leased_until=clock_timestamp()+interval '90 seconds' WHERE id=%s",
            (
                replacement.leased_by,
                replacement.lease_token,
                replacement.attempt,
                replacement.job_id,
            ),
        )

    worker, pipe = start(replacement, request_json=None)
    try:
        assert pipe.poll(30), "Replacement did not recover without request JSON"
        recovered_id, recovered_version, recovered_digest = pipe.recv()
        worker.join(timeout=10)
        assert worker.exitcode == 0
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join(timeout=10)
        pipe.close()
    if phase == "before_reserve":
        assert (recovered_id, recovered_version, recovered_digest) == ("absent", None, None)
        assert case.counts() == before
        return
    assert (recovered_id, recovered_digest) == (request_id, source_digest)
    if original_version is not None:
        assert recovered_version == original_version

    after = case.counts()
    for index in (1, 3, 4):
        assert after[index] == before[index] + 2
    head = await case.saver().bind_lease(replacement).aget_tuple(case.config)
    assert head and not head.pending_writes
    state = read_state(head.checkpoint["channel_values"])
    assert state.context_revision == state.activation_count == 1
    assert len(state.attempt_receipts) == len(state.activation_receipts) == 1
    assert state.active_artifact and state.active_artifact.object_version == recovered_version
