"""Real PostgreSQL transaction test for the 07-C receipt/ledger seam."""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import psycopg
import pytest
from agent_runtime.llm.budget_ledger import PostgresModelBudgetLedger
from agent_runtime.llm.errors import SettlementConflictError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.integration.model_gateway import pipeline_fixture as model_fixture


class _NoRedis:
    def set(self, *args, **kwargs):
        return True

    def close(self):
        pass


@pytest.mark.integration
@pytest.mark.anyio
async def test_receipt_pointer_rolls_back_with_settlement_on_bad_token(
    migrated_database, monkeypatch
):
    monkeypatch.setattr(model_fixture.redis.Redis, "from_url", lambda *_: _NoRedis())
    scope = model_fixture._seed_scope(migrated_database["owner_url"])
    tenant, workspace = scope["tenant_id"], scope["workspace_id"]
    reservation, attempt, token = uuid4(), uuid4(), uuid4()
    with psycopg.connect(migrated_database["owner_url"]) as conn:
        budget = conn.execute(
            "SELECT id FROM ops.workspace_budgets WHERE tenant_id=%s AND workspace_id=%s",
            (tenant, workspace),
        ).fetchone()[0]
        conn.execute("UPDATE ops.workspace_budgets SET reserved_usd=0.1 WHERE id=%s", (budget,))
        conn.execute(
            """
            INSERT INTO ops.model_reservations
            (tenant_id,workspace_id,id,operation_key,request_hash,caller_kind,caller_id,
             model_config_id,budget_id,run_id,status,reserved_tokens,reserved_cost_usd,
             pricing_snapshot,pricing_version,expires_at)
            VALUES (%s,%s,%s,%s,%s,'user',%s,%s,%s,%s,'dispatched',100,0.1,
                    '{}'::jsonb,'fixture',now()+interval '1 hour')
            """,
            (
                tenant,
                workspace,
                reservation,
                str(uuid4()),
                "a" * 64,
                scope["caller_id"],
                scope["model_id"],
                budget,
                scope["run_id"],
            ),
        )
        conn.execute(
            """
            INSERT INTO ops.model_attempts
            (tenant_id,workspace_id,id,reservation_id,attempt_number,status,dispatch_token,dispatched_at)
            VALUES (%s,%s,%s,%s,1,'dispatched',%s,now())
            """,
            (tenant, workspace, attempt, reservation, token),
        )
    engine = create_async_engine(
        model_fixture._async_url(migrated_database["app_url"]), poolclass=NullPool
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    ledger = PostgresModelBudgetLedger()
    settlement = {
        "tenant_id": tenant,
        "workspace_id": workspace,
        "reservation_id": reservation,
        "attempt_id": attempt,
        "dispatch_token": token,
        "provider": "fixture",
        "model_id": "fixture",
        "input_tokens": 5,
        "output_tokens": 2,
        "usage_source": "provider",
        "cost_usd": Decimal("0.01"),
    }
    pointer = {
        "tenant_id": tenant,
        "workspace_id": workspace,
        "reservation_id": reservation,
        "attempt_id": attempt,
        "response_ref": "s3://fixture/object",
        "response_sha256": "b" * 64,
        "response_size_bytes": 42,
        "response_key_id": "fixture-key",
    }
    try:
        async with factory() as session:
            await ledger.settle(session, **settlement)
            with pytest.raises(SettlementConflictError):
                await ledger.attach_response_receipt(session, **pointer, dispatch_token=uuid4())
            await session.rollback()
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            row = conn.execute(
                """SELECT r.status, a.response_ref, b.reserved_usd, b.spent_usd,
                   (SELECT count(*) FROM ops.model_usage u WHERE u.reservation_id=r.id)
                   FROM ops.model_reservations r JOIN ops.model_attempts a ON a.reservation_id=r.id
                   JOIN ops.workspace_budgets b ON b.id=r.budget_id WHERE r.id=%s""",
                (reservation,),
            ).fetchone()
            assert row == ("dispatched", None, Decimal("0.1"), Decimal(0), 0)
        async with factory() as session:
            with pytest.raises(SettlementConflictError):
                await ledger.attach_response_receipt(
                    session, **{**pointer, "workspace_id": uuid4()}, dispatch_token=token
                )
            await session.rollback()
        async with factory() as session:
            await ledger.settle(session, **settlement)
            await ledger.attach_response_receipt(session, **pointer, dispatch_token=token)
            await session.commit()
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            row = conn.execute(
                """SELECT r.status, a.response_ref, b.reserved_usd, b.spent_usd,
                   (SELECT count(*) FROM ops.model_usage u WHERE u.reservation_id=r.id)
                   FROM ops.model_reservations r JOIN ops.model_attempts a ON a.reservation_id=r.id
                   JOIN ops.workspace_budgets b ON b.id=r.budget_id WHERE r.id=%s""",
                (reservation,),
            ).fetchone()
            assert row == ("settled", "s3://fixture/object", Decimal(0), Decimal("0.01"), 1)
        # Even the owner cannot rewrite a committed pointer or its dispatch binding.
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "UPDATE ops.model_attempts SET response_ref=%s WHERE id=%s",
                    ("s3://fixture/replaced", attempt),
                )
            conn.rollback()
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "UPDATE ops.model_attempts SET dispatch_token=%s WHERE id=%s",
                    (uuid4(), attempt),
                )
            conn.rollback()
        async with factory() as session:
            with pytest.raises(SettlementConflictError):
                await ledger.attach_response_receipt(session, **pointer, dispatch_token=token)
            await session.rollback()
    finally:
        await engine.dispose()
