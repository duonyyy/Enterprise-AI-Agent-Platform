"""07-C recovery using real isolated PostgreSQL and a controlled HTTP transport."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import psycopg
import pytest
from agent_contracts.manifest import canonicalize_json
from agent_runtime.application.run_data import StoredObjectReceipt
from agent_runtime.llm.adapters.http_provider import HttpModelAdapter
from agent_runtime.llm.authority import ModelAuthority, ModelBinding
from agent_runtime.llm.budget_ledger import BudgetReservationRequest, PostgresModelBudgetLedger
from agent_runtime.llm.errors import (
    IdempotencyConflictError,
    ModelOutcomeUnknownError,
    ModelPolicyDeniedError,
    ModelUnavailableError,
)
from agent_runtime.llm.gateway import ModelGateway
from agent_runtime.llm.profile import TokenProfiler
from agent_runtime.llm.response_receipt import EncryptedResponseStore
from agent_runtime.llm.secrets import ScopedSecretResolver
from platform_common.execution import LeaseIdentity
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.integration import test_model_gateway_pipeline as fixture


class MemoryObjects:
    def __init__(self):
        self.data = {}

    async def put_immutable_object(self, *, bucket, key, data, expected_sha256, content_type):
        self.data[(bucket, key)] = data
        return StoredObjectReceipt(
            ref=f"s3://{bucket}/{key}",
            bucket=bucket,
            key=key,
            sha256=expected_sha256,
            size_bytes=len(data),
            content_type=content_type,
        )

    async def get_verified_object(self, *, bucket, key, **kwargs):
        return self.data[(bucket, key)]


class NoRedis:
    def set(self, *args, **kwargs):
        return True

    def close(self):
        pass


@pytest.mark.integration
@pytest.mark.anyio
async def test_settled_receipt_reused_without_second_http_and_stale_lease_denied(
    migrated_database, monkeypatch
):
    monkeypatch.setattr(fixture.redis.Redis, "from_url", lambda *_: NoRedis())
    scope = fixture._seed_scope(migrated_database["owner_url"])
    job, token = uuid4(), uuid4()
    with psycopg.connect(migrated_database["owner_url"]) as conn:
        conn.execute(
            "UPDATE runtime.runs SET status='running', started_at=now(), execution_deadline_at=now()+interval '10 minutes' WHERE id=%s",
            (scope["run_id"],),
        )
        conn.execute(
            "INSERT INTO runtime.jobs (tenant_id,workspace_id,id,run_id,job_type,status,leased_by,lease_token,leased_until,attempt) VALUES (%s,%s,%s,%s,'run','leased','worker-a',%s,now()+interval '5 minutes',1)",
            (scope["tenant_id"], scope["workspace_id"], job, scope["run_id"], token),
        )
    lease = LeaseIdentity(
        str(scope["tenant_id"]),
        str(scope["workspace_id"]),
        str(job),
        str(scope["run_id"]),
        "worker-a",
        1,
        str(token),
    )
    resolver = ScopedRuntimeKeyResolver(
        {
            (
                "agent-runtime",
                scope["tenant_id"],
                scope["workspace_id"],
                "runtime_execution",
                "fixture",
            ): bytes(range(32))
        }
    )
    store = EncryptedResponseStore(
        store=MemoryObjects(), bucket="fixture", key_resolver=resolver, primary_key_id="fixture"
    )
    engine = create_async_engine(
        fixture._async_url(migrated_database["app_url"]), poolclass=NullPool
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    calls = []
    unknown_usage = False

    def handler(request):
        calls.append(request)
        response = fixture._response()
        if unknown_usage:
            value = response.json()
            del value["usage"]
            return httpx.Response(200, json=value)
        return response

    fail_before_dispatch = True

    async def principal_check(principal):
        nonlocal fail_before_dispatch
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            reserved = conn.execute(
                "SELECT count(*) FROM ops.model_reservations WHERE tenant_id=%s AND status='reserved'",
                (scope["tenant_id"],),
            ).fetchone()[0]
        if fail_before_dispatch and reserved:
            fail_before_dispatch = False
            raise ModelUnavailableError("Owned authority outage after durable reservation")
        return principal

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        gateway = ModelGateway(
            budget_ledger=PostgresModelBudgetLedger(),
            secret_resolver=ScopedSecretResolver(),
            token_profiler=TokenProfiler(
                validated_utf8_models=frozenset({("test-provider", "test-model")})
            ),
            generation_adapter=HttpModelAdapter(
                client, default_base_url="https://api.testprovider.com/v1"
            ),
            authority=ModelAuthority(
                {
                    scope["model_id"]: ModelBinding(
                        fixture._profile(), "https://api.testprovider.com/v1"
                    )
                },
                principal_check=principal_check,
            ),
            response_store=store,
        )
        principal = fixture._principal(scope)
        request = fixture._make_req(scope)

        def fresh_run():
            next_run, next_job = uuid4(), uuid4()
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                conn.execute(
                    """INSERT INTO runtime.runs (tenant_id,workspace_id,id,agent_version_id,initiated_by,external_request_key,status,started_at,execution_deadline_at)
                    SELECT tenant_id,workspace_id,%s,agent_version_id,initiated_by,%s,'running',now(),now()+interval '10 minutes' FROM runtime.runs WHERE id=%s""",
                    (next_run, str(next_run), scope["run_id"]),
                )
                conn.execute(
                    "INSERT INTO runtime.jobs (tenant_id,workspace_id,id,run_id,job_type,status,leased_by,lease_token,leased_until,attempt) VALUES (%s,%s,%s,%s,'run','leased','worker-a',%s,now()+interval '5 minutes',1)",
                    (scope["tenant_id"], scope["workspace_id"], next_job, next_run, token),
                )
            scope["run_id"] = next_run
            return next_job, replace(lease, run_id=str(next_run), job_id=str(next_job))

        try:
            async with factory() as session:
                with pytest.raises(ModelUnavailableError):
                    await gateway.generate(
                        session,
                        request,
                        principal=principal,
                        run_id=scope["run_id"],
                        job_id=job,
                        lease=lease,
                    )
            assert calls == []
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                held_before_dispatch = conn.execute(
                    "SELECT id,status,expires_at FROM ops.model_reservations WHERE operation_key=%s",
                    (str(request.request_id),),
                ).fetchone()
                assert held_before_dispatch[1] == "reserved"
            async with factory() as session:
                first = await gateway.generate(
                    session,
                    request,
                    principal=principal,
                    run_id=scope["run_id"],
                    job_id=job,
                    lease=lease,
                )
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                assert conn.execute(
                    "SELECT id,expires_at FROM ops.model_reservations WHERE operation_key=%s",
                    (str(request.request_id),),
                ).fetchone() == (held_before_dispatch[0], held_before_dispatch[2])
            async with factory() as session:
                second = await gateway.generate(
                    session,
                    request,
                    principal=principal,
                    run_id=scope["run_id"],
                    job_id=job,
                    lease=lease,
                )
            assert second == first
            assert len(calls) == 1
            async with factory() as session:
                replay = await gateway.generate(
                    session,
                    request.model_copy(
                        update={"deadline": datetime.now(UTC) + timedelta(minutes=2)}
                    ),
                    principal=principal,
                    run_id=scope["run_id"],
                    job_id=job,
                    lease=lease,
                )
                assert replay == first
            # Same request with changed content, or a new key for the same
            # occurrence, cannot escape the original ledger/step identity.
            from agent_contracts.model_contracts import ModelMessage

            for changed in (
                request.model_copy(
                    update={"messages": [ModelMessage(role="user", content="changed")]}
                ),
                request.model_copy(update={"request_id": uuid4()}),
            ):
                async with factory() as session:
                    with pytest.raises(IdempotencyConflictError):
                        await gateway.generate(
                            session,
                            changed,
                            principal=principal,
                            run_id=scope["run_id"],
                            job_id=job,
                            lease=lease,
                        )
                    await session.commit()
            assert len(calls) == 1
            async with factory() as session:
                with pytest.raises(ModelPolicyDeniedError):
                    await gateway.generate(
                        session,
                        request,
                        principal=principal,
                        run_id=scope["run_id"],
                        job_id=job,
                        lease=replace(lease, lease_token=str(uuid4())),
                    )
            assert len(calls) == 1
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                assert (
                    conn.execute(
                        "SELECT count(*) FROM ops.model_usage WHERE tenant_id=%s",
                        (scope["tenant_id"],),
                    ).fetchone()[0]
                    == 1
                )
                assert (
                    conn.execute(
                        "SELECT count(*) FROM ops.model_reservations WHERE tenant_id=%s",
                        (scope["tenant_id"],),
                    ).fetchone()[0]
                    == 1
                )
                # SQL independently protects a previously pinned logical step.
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(
                        "UPDATE runtime.run_steps SET model_request_sha256=%s WHERE run_id=%s",
                        ("c" * 64, scope["run_id"]),
                    )
                conn.rollback()
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(
                        """INSERT INTO runtime.run_steps
                        (tenant_id,workspace_id,run_id,step_key,attempt,status,model_request_id,
                         model_request_sha256,model_reservation_id,model_attempt_id)
                        SELECT tenant_id,workspace_id,run_id,step_key,99,status,model_request_id,
                               %s,model_reservation_id,model_attempt_id FROM runtime.run_steps WHERE run_id=%s""",
                        ("d" * 64, scope["run_id"]),
                    )
                conn.rollback()
            # Simulate a crash after reservation commit, before dispatch.
            job, lease = fresh_run()
            pending = fixture._make_req(scope)
            async with factory() as session:
                prepared, _, envelope = await gateway._prepare(
                    session, pending, principal, scope["run_id"], job
                )
                payload = prepared.model_dump(mode="json", exclude={"deadline"})
                payload.update(
                    actor_id=principal.user_id, run_id=str(scope["run_id"]), job_id=str(job)
                )
                request_hash = hashlib.sha256(canonicalize_json(payload)).hexdigest()
                admitted = await gateway._ledger.reserve(
                    session,
                    BudgetReservationRequest(
                        tenant_id=scope["tenant_id"],
                        workspace_id=scope["workspace_id"],
                        caller_kind="user",
                        caller_id=scope["caller_id"],
                        model_config_id=scope["model_id"],
                        operation_key=str(pending.request_id),
                        request_hash=request_hash,
                        envelope=envelope,
                        run_id=scope["run_id"],
                        job_id=job,
                        expires_at=datetime.now(UTC) + timedelta(minutes=4),
                    ),
                )
                await session.commit()
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                expiry = conn.execute(
                    "SELECT expires_at FROM ops.model_reservations WHERE id=%s", (admitted.id,)
                ).fetchone()[0]
            async with factory() as session:
                await gateway.generate(
                    session,
                    pending,
                    principal=principal,
                    run_id=scope["run_id"],
                    job_id=job,
                    lease=lease,
                )
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                row = conn.execute(
                    "SELECT r.id,r.expires_at,a.id,r.status FROM ops.model_reservations r JOIN ops.model_attempts a ON a.reservation_id=r.id WHERE r.id=%s",
                    (admitted.id,),
                ).fetchone()
                assert row == (admitted.id, expiry, admitted.attempt_id, "settled")
            assert len(calls) == 2
            # A durable snapshot without usage cannot become a released answer.
            job, lease = fresh_run()
            no_usage = fixture._make_req(scope)
            unknown_usage = True
            async with factory() as session:
                with pytest.raises(ModelOutcomeUnknownError):
                    await gateway.generate(
                        session,
                        no_usage,
                        principal=principal,
                        run_id=scope["run_id"],
                        job_id=job,
                        lease=lease,
                    )
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                held = conn.execute(
                    """SELECT r.status,a.response_ref IS NOT NULL,r.reserved_cost_usd,
                    (SELECT count(*) FROM ops.model_usage u WHERE u.reservation_id=r.id)
                    FROM ops.model_reservations r JOIN ops.model_attempts a ON a.reservation_id=r.id
                    WHERE r.operation_key=%s""",
                    (str(no_usage.request_id),),
                ).fetchone()
                assert held[0:2] == ("unknown", True)
                assert held[2] > 0 and held[3] == 0
            async with factory() as session:
                with pytest.raises(ModelOutcomeUnknownError):
                    await gateway.generate(
                        session,
                        no_usage,
                        principal=principal,
                        run_id=scope["run_id"],
                        job_id=job,
                        lease=lease,
                    )
            assert len(calls) == 3
            unknown_usage = False

            # A dispatched attempt without a committed pointer is unknown, never re-sent.
            job, lease = fresh_run()
            ambiguous = fixture._make_req(scope)
            async with factory() as session:
                prepared, _, envelope = await gateway._prepare(
                    session, ambiguous, principal, scope["run_id"], job
                )
                payload = prepared.model_dump(mode="json", exclude={"deadline"})
                payload.update(
                    actor_id=principal.user_id, run_id=str(scope["run_id"]), job_id=str(job)
                )
                admitted = await gateway._ledger.reserve(
                    session,
                    BudgetReservationRequest(
                        tenant_id=scope["tenant_id"],
                        workspace_id=scope["workspace_id"],
                        caller_kind="user",
                        caller_id=scope["caller_id"],
                        model_config_id=scope["model_id"],
                        operation_key=str(ambiguous.request_id),
                        request_hash=hashlib.sha256(canonicalize_json(payload)).hexdigest(),
                        envelope=envelope,
                        run_id=scope["run_id"],
                        job_id=job,
                        expires_at=datetime.now(UTC) + timedelta(minutes=4),
                    ),
                )
                await session.commit()
                await gateway._ledger.mark_dispatched(
                    session,
                    tenant_id=scope["tenant_id"],
                    workspace_id=scope["workspace_id"],
                    reservation_id=admitted.id,
                    attempt_id=admitted.attempt_id,
                )
                await session.commit()
            async with factory() as session:
                with pytest.raises(ModelOutcomeUnknownError):
                    await gateway.generate(
                        session,
                        ambiguous,
                        principal=principal,
                        run_id=scope["run_id"],
                        job_id=job,
                        lease=lease,
                    )
            assert len(calls) == 3
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                assert (
                    conn.execute(
                        "SELECT status FROM ops.model_reservations WHERE id=%s", (admitted.id,)
                    ).fetchone()[0]
                    == "unknown"
                )
            async with factory() as session:
                from decimal import Decimal

                with psycopg.connect(migrated_database["owner_url"]) as conn:
                    dispatch = conn.execute(
                        "SELECT dispatch_token FROM ops.model_attempts WHERE id=%s",
                        (admitted.attempt_id,),
                    ).fetchone()[0]
                await gateway._ledger.settle(
                    session,
                    tenant_id=scope["tenant_id"],
                    workspace_id=scope["workspace_id"],
                    reservation_id=admitted.id,
                    attempt_id=admitted.attempt_id,
                    dispatch_token=dispatch,
                    provider="test-provider",
                    model_id="test-model",
                    input_tokens=5,
                    output_tokens=2,
                    usage_source="provider",
                    cost_usd=Decimal("0.00009"),
                )
                await session.commit()
            assert len(calls) == 3
        finally:
            await engine.dispose()
            resolver.close()
