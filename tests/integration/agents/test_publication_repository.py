"""Publication transactions, versions, rollback, and concurrency on PostgreSQL."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from control_api.core.database import get_db_session
from control_api.main import app
from run_migrations import run_migrations
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.fixtures.agent_spec_factory import make_agent_spec as _make_spec
from tests.integration.agents.repository_fixture import (
    repo_test_env,
)

__all__ = ["repo_test_env"]


@pytest.mark.integration
def test_it01_kb_binding_column_consistency_and_promotion_success(repo_test_env):
    """IT-01 (AG-FIX-01): Publish agent with KB binding, then promote.
    Validates that catalog.agent_knowledge_bindings uses base_id consistently,
    preventing SQL errors like 'akb.knowledge_base_id does not exist'.
    """
    sa_url = repo_test_env["sa_url"]
    ws_1a = repo_test_env["seeded"]["ws_1a"]
    dev_token = repo_test_env["tokens"]["dev_1a"]
    owner_token = repo_test_env["tokens"]["owner_1a"]
    deps = repo_test_env["deps"]
    owner_url = repo_test_env["owner_url"]

    async def _run():
        engine = create_async_engine(sa_url, poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override_db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db_session] = override_db
        transport = httpx.ASGITransport(app=app)

        try:
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
                # 1. Create draft with KB ref
                spec = _make_spec("agent-it01", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it01", "display_name": "Agent IT01", "spec": spec},
                )
                assert create_res.status_code == 201, create_res.text
                agent_id = UUID(create_res.json()["agent_id"])

                # 2. Publish revision 1
                pub_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it01"},
                    json={"expected_revision": 1},
                )
                assert pub_res.status_code == 200, pub_res.text
                version_id = UUID(pub_res.json()["agent_version_id"])

                # Verify KB binding in DB uses base_id
                with psycopg.connect(owner_url) as conn:
                    kb_rows = conn.execute(
                        "SELECT base_id FROM catalog.agent_knowledge_bindings WHERE agent_version_id = %s",
                        (version_id,),
                    ).fetchall()
                    assert len(kb_rows) == 1
                    assert kb_rows[0][0] == deps["kb_id"]

                # 3. Promote version to development
                promo_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(version_id),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert promo_res.status_code == 200, promo_res.text
                promo_data = promo_res.json()
                assert promo_data["version"] == 1
                assert promo_data["environment"] == "development"
                assert promo_data["revision"] == 1

                # Verify publication record in DB
                with psycopg.connect(owner_url) as conn:
                    pub_row = conn.execute(
                        "SELECT revision, agent_version_id FROM catalog.agent_publications WHERE agent_id = %s AND environment = 'development'",
                        (agent_id,),
                    ).fetchone()
                    assert pub_row is not None
                    assert pub_row[0] == 1
                    assert pub_row[1] == version_id

                # RF08: the shared emission path preserves first/change/no-op/rollback payloads.
                second_publish = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it01-v2"},
                    json={"expected_revision": 1},
                )
                assert second_publish.status_code == 200, second_publish.text
                second_version_id = UUID(second_publish.json()["agent_version_id"])
                for target, revision, expected_noop in (
                    (second_version_id, 1, False),
                    (second_version_id, 2, True),
                    (version_id, 2, False),
                ):
                    response = await client.post(
                        f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                        headers={"Authorization": f"Bearer {owner_token}"},
                        json={"agent_version_id": str(target), "environment": "development", "expected_publication_revision": revision},
                    )
                    assert response.status_code == 200, response.text
                    assert response.json()["is_noop"] is expected_noop

                with psycopg.connect(owner_url) as conn:
                    publication_id, final_revision, final_target = conn.execute(
                        "SELECT id, revision, agent_version_id FROM catalog.agent_publications WHERE agent_id = %s AND environment = 'development'",
                        (agent_id,),
                    ).fetchone()
                    assert (final_revision, final_target) == (3, version_id)
                    events = conn.execute(
                        "SELECT payload FROM integration.outbox_events WHERE aggregate_id = %s AND event_type = 'agent.promoted' ORDER BY (payload->'data'->>'revision')::int",
                        (agent_id,),
                    ).fetchall()
                    audits = conn.execute(
                        "SELECT details_redacted FROM governance.audit_events WHERE action = 'agent.promote' AND resource_id = %s ORDER BY (details_redacted->>'new_revision')::int",
                        (str(publication_id),),
                    ).fetchall()
                    assert conn.execute(
                        "SELECT count(*) FROM integration.outbox_events "
                        "WHERE aggregate_id=%s AND event_type='agent.published'",
                        (agent_id,),
                    ).fetchone() == (2,)
                assert len(events) == len(audits) == 3, "Authorized no-op must emit neither audit nor outbox"
                for index, (target, version, previous) in enumerate(
                    ((version_id, 1, None), (second_version_id, 2, (version_id, 1)), (version_id, 1, (second_version_id, 2))), start=1,
                ):
                    envelope = events[index - 1][0]
                    data = envelope["data"]
                    UUID(data["id"])
                    assert envelope == {"id": data["id"], "topic": "catalog.agent.events", "partition_key": envelope["partition_key"], "headers": {}, "data": data}
                    assert envelope["partition_key"].endswith(f":{ws_1a}")
                    expected_event = {"id": data["id"], "type": "agent.promoted", "aggregate_id": str(agent_id), "publication_id": str(publication_id), "environment": "development", "version": version, "agent_version_id": str(target), "revision": index, "is_first": index == 1, "is_rollback": index == 3}
                    expected_audit = {"agent_id": str(agent_id), "environment": "development", "target_version_id": str(target), "version": version, "previous_revision": index - 1, "new_revision": index, "is_first": index == 1, "is_rollback": index == 3}
                    if previous is not None:
                        previous_id, previous_version = previous
                        expected_event.update(previous_version=previous_version, previous_revision=index - 1)
                        expected_audit.update(previous_version_id=str(previous_id), previous_version=previous_version)
                    assert data == expected_event
                    assert audits[index - 1][0] == expected_audit
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())








@pytest.mark.integration
def test_it15_model_settings_snapshot_preserves_tokens_and_strips_secrets(repo_test_env):
    """IT-15 (AG-FIX-04): Model settings snapshot preserves max_output_tokens and temperature,
    while completely stripping secrets (secret_token, api_key, credentials).
    """
    sa_url = repo_test_env["sa_url"]
    ws_1a = repo_test_env["seeded"]["ws_1a"]
    dev_token = repo_test_env["tokens"]["dev_1a"]
    deps = repo_test_env["deps"]
    owner_url = repo_test_env["owner_url"]

    async def _run():
        engine = create_async_engine(sa_url, poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override_db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db_session] = override_db
        transport = httpx.ASGITransport(app=app)

        try:
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
                # 1. Update model config settings with valid allowed params and forbidden secrets
                with psycopg.connect(owner_url) as conn:
                    conn.execute(
                        """
                        UPDATE catalog.model_configs
                        SET settings = %s
                        WHERE id = %s
                        """,
                        (
                            psycopg.types.json.Json({
                                "temperature": 0.7,
                                "max_output_tokens": 4096,
                                "top_p": 0.95,
                                "seed": 42,
                                "api_key": "sk-proj-super-secret-key",
                                "secret_token": "token-xyz-12345",
                                "private_key": "-----BEGIN PRIVATE KEY-----",
                            }),
                            deps["model_id"],
                        ),
                    )

                # 2. Create and publish draft
                spec = _make_spec("agent-it15", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it15", "display_name": "Agent IT15", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                pub_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it15"},
                    json={"expected_revision": 1},
                )
                assert pub_res.status_code == 200, pub_res.text
                version_id = UUID(pub_res.json()["agent_version_id"])

                # 3. Direct DB inspect of manifest snapshot
                with psycopg.connect(owner_url) as conn:
                    row = conn.execute(
                        "SELECT bundle_manifest FROM catalog.agent_versions WHERE id = %s",
                        (version_id,),
                    ).fetchone()
                    assert row is not None
                    manifest = row[0]
                    model_snapshot = manifest["dependencies"]["model"]
                    settings_snapshot = model_snapshot.get("effectiveSettings", model_snapshot.get("settings", {}))

                    # Preserved keys
                    assert settings_snapshot["max_output_tokens"] == 4096
                    assert settings_snapshot["temperature"] == 0.7
                    assert settings_snapshot["top_p"] == 0.95
                    assert settings_snapshot["seed"] == 42

                    # Stripped secrets
                    assert "api_key" not in settings_snapshot
                    assert "secret_token" not in settings_snapshot
                    assert "private_key" not in settings_snapshot
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())


@pytest.mark.integration
def test_it16_inactive_model_or_skill_rejected_at_publish_and_promote(repo_test_env):
    """IT-16 (AG-FIX-04): Inactive model config or inactive skill is rejected at Publish and Promote."""
    sa_url = repo_test_env["sa_url"]
    ws_1a = repo_test_env["seeded"]["ws_1a"]
    dev_token = repo_test_env["tokens"]["dev_1a"]
    owner_token = repo_test_env["tokens"]["owner_1a"]
    deps = repo_test_env["deps"]
    owner_url = repo_test_env["owner_url"]

    async def _run():
        engine = create_async_engine(sa_url, poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override_db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db_session] = override_db
        transport = httpx.ASGITransport(app=app)

        try:
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
                # 1. Inactive model at publish
                with psycopg.connect(owner_url) as conn:
                    conn.execute("UPDATE catalog.model_configs SET status = 'disabled' WHERE id = %s", (deps["model_id"],))

                spec = _make_spec("agent-it16-a", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it16-a", "display_name": "Agent IT16 A", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                pub_fail_model = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it16-m"},
                    json={"expected_revision": 1},
                )
                assert pub_fail_model.status_code == 422

                # Restore model
                with psycopg.connect(owner_url) as conn:
                    conn.execute("UPDATE catalog.model_configs SET status = 'active' WHERE id = %s", (deps["model_id"],))

                # 2. Inactive skill at publish
                with psycopg.connect(owner_url) as conn:
                    conn.execute("UPDATE catalog.skills SET status = 'archived' WHERE id = %s", (deps["skill_id"],))

                pub_fail_skill = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it16-s"},
                    json={"expected_revision": 1},
                )
                assert pub_fail_skill.status_code == 422

                # Restore skill & publish valid version
                with psycopg.connect(owner_url) as conn:
                    conn.execute("UPDATE catalog.skills SET status = 'active' WHERE id = %s", (deps["skill_id"],))

                pub_ok = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it16-ok"},
                    json={"expected_revision": 1},
                )
                assert pub_ok.status_code == 200
                version_id = UUID(pub_ok.json()["agent_version_id"])

                # 3. Disable model after publish -> Promote must fail
                with psycopg.connect(owner_url) as conn:
                    conn.execute("UPDATE catalog.model_configs SET status = 'disabled' WHERE id = %s", (deps["model_id"],))

                promo_fail_model = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(version_id),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert promo_fail_model.status_code == 422
                assert promo_fail_model.json()["detail"]["code"] == "dependency_unavailable"

                # Restore model, disable skill -> Promote must fail
                with psycopg.connect(owner_url) as conn:
                    conn.execute("UPDATE catalog.model_configs SET status = 'active' WHERE id = %s", (deps["model_id"],))
                    conn.execute("UPDATE catalog.skills SET status = 'archived' WHERE id = %s", (deps["skill_id"],))

                promo_fail_skill = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(version_id),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert promo_fail_skill.status_code == 422
                assert promo_fail_skill.json()["detail"]["code"] == "dependency_unavailable"

                # Restore skill for subsequent tests
                with psycopg.connect(owner_url) as conn:
                    conn.execute("UPDATE catalog.skills SET status = 'active' WHERE id = %s", (deps["skill_id"],))
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())


# ===========================================================================
# Group B: Concurrency, Locking & TOCTOU Elimination (AG-FIX-03, AG-FIX-05)
# ===========================================================================





@pytest.mark.integration
def test_it07_share_lock_contention_blocks_concurrent_delete(repo_test_env):
    """IT-07 (AG-FIX-03): Real PostgreSQL lock contention test.
    Proves that SELECT ... FOR SHARE locks rows and genuinely blocks concurrent DELETE transactions.
    """
    owner_url = repo_test_env["owner_url"]
    deps = repo_test_env["deps"]

    # Session 1: Acquire FOR SHARE lock on tool_grants row
    with psycopg.connect(owner_url) as conn1:
        conn1.execute("BEGIN")
        row = conn1.execute(
            "SELECT 1 FROM catalog.tool_grants WHERE tool_id = %s AND principal_key = 'owner' FOR SHARE",
            (deps["tool_id"],),
        ).fetchone()
        assert row is not None

        # Session 2: Attempt concurrent DELETE with lock_timeout
        with psycopg.connect(owner_url) as conn2:
            conn2.execute("SET lock_timeout = '200ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                conn2.execute(
                    "DELETE FROM catalog.tool_grants WHERE tool_id = %s AND principal_key = 'owner'",
                    (deps["tool_id"],),
                )

        # Release Session 1 lock
        conn1.execute("COMMIT")

    # Session 3: Now delete succeeds without blocking
    with psycopg.connect(owner_url) as conn3:
        conn3.execute(
            "DELETE FROM catalog.tool_grants WHERE tool_id = %s AND principal_key = 'owner'",
            (deps["tool_id"],),
        )


@pytest.mark.integration
def test_it08_concurrent_publishes_serialize_cleanly(repo_test_env):
    """IT-08: Two concurrent publish requests on the same draft with different Idempotency-Keys.
    Must serialize under draft FOR UPDATE lock: one succeeds with v1 (draft becomes rev 2),
    and the second either publishes v2 or fails with 412 (stale draft revision).
    No duplicate version numbers or unhandled deadlocks.
    """
    sa_url = repo_test_env["sa_url"]
    ws_1a = repo_test_env["seeded"]["ws_1a"]
    dev_token = repo_test_env["tokens"]["dev_1a"]
    deps = repo_test_env["deps"]
    owner_url = repo_test_env["owner_url"]

    async def _run():
        engine = create_async_engine(sa_url, poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override_db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db_session] = override_db
        transport = httpx.ASGITransport(app=app)

        try:
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
                spec = _make_spec("agent-it08", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it08", "display_name": "Agent IT08", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                async def _pub(key: str):
                    return await client.post(
                        f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                        headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": key},
                        json={"expected_revision": 1},
                    )

                res1, res2 = await asyncio.gather(_pub("pub-it08-1"), _pub("pub-it08-2"))
                statuses = {res1.status_code, res2.status_code}

                # Both serialize under draft lock and create sequential versions (or 1 creates v1 and 2nd gets serialized)
                assert 200 in statuses
                if statuses == {200}:
                    with psycopg.connect(owner_url) as conn:
                        versions = conn.execute(
                            "SELECT version FROM catalog.agent_versions WHERE agent_id = %s ORDER BY version",
                            (agent_id,),
                        ).fetchall()
                        assert [v[0] for v in versions] == [1, 2]
                else:
                    assert 412 in statuses
                    with psycopg.connect(owner_url) as conn:
                        versions = conn.execute(
                            "SELECT version FROM catalog.agent_versions WHERE agent_id = %s ORDER BY version",
                            (agent_id,),
                        ).fetchall()
                        assert len(versions) == 1
                        assert versions[0][0] == 1
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())


@pytest.mark.integration
def test_it11_concurrent_promote_cas_race_single_winner(repo_test_env):
    """IT-11: Two concurrent Promote requests with the same expected_publication_revision (CAS race).
    Exactly 1 request succeeds (CAS winner); the other returns 412 (StaleRevisionError).
    """
    sa_url = repo_test_env["sa_url"]
    ws_1a = repo_test_env["seeded"]["ws_1a"]
    dev_token = repo_test_env["tokens"]["dev_1a"]
    owner_token = repo_test_env["tokens"]["owner_1a"]
    deps = repo_test_env["deps"]
    owner_url = repo_test_env["owner_url"]

    async def _run():
        engine = create_async_engine(sa_url, poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override_db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db_session] = override_db
        transport = httpx.ASGITransport(app=app)

        try:
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
                spec = _make_spec("agent-it11", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it11", "display_name": "Agent IT11", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                pub_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it11"},
                    json={"expected_revision": 1},
                )
                assert pub_res.status_code == 200
                v1_id = UUID(pub_res.json()["agent_version_id"])

                # First promote to establish revision 1
                first_promo = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(v1_id),
                        "environment": "production",
                        "expected_publication_revision": 0,
                    },
                )
                assert first_promo.status_code == 200
                assert first_promo.json()["revision"] == 1

                # Publish version 2 (draft revision is still 1 since publish does not increment draft revision)
                pub_v2 = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it11-v2"},
                    json={"expected_revision": 1},
                )
                assert pub_v2.status_code == 200
                v2_id = UUID(pub_v2.json()["agent_version_id"])

                # Two concurrent promotes expecting revision 1 to promote to v2
                async def _promote_v2():
                    return await client.post(
                        f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                        headers={"Authorization": f"Bearer {owner_token}"},
                        json={
                            "agent_version_id": str(v2_id),
                            "environment": "production",
                            "expected_publication_revision": 1,
                        },
                    )

                r1, r2 = await asyncio.gather(_promote_v2(), _promote_v2())
                status_codes = {r1.status_code, r2.status_code}
                assert status_codes == {200, 412}

                with psycopg.connect(owner_url) as conn:
                    pub = conn.execute(
                        "SELECT revision, agent_version_id FROM catalog.agent_publications WHERE agent_id = %s AND environment = 'production'",
                        (agent_id,),
                    ).fetchone()
                    assert pub[0] == 2
                    assert pub[1] == v2_id
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())


@pytest.mark.integration
def test_it12_concurrent_first_promote_race_single_creator(repo_test_env):
    """IT-12: Concurrent first Promote requests on an environment (expected_publication_revision = 0).
    Exactly 1 request creates revision 1; the other receives 412 StaleRevisionError.
    No duplicate publication row or constraint violation.
    """
    sa_url = repo_test_env["sa_url"]
    ws_1a = repo_test_env["seeded"]["ws_1a"]
    dev_token = repo_test_env["tokens"]["dev_1a"]
    owner_token = repo_test_env["tokens"]["owner_1a"]
    deps = repo_test_env["deps"]
    owner_url = repo_test_env["owner_url"]

    async def _run():
        engine = create_async_engine(sa_url, poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override_db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db_session] = override_db
        transport = httpx.ASGITransport(app=app)

        try:
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
                spec = _make_spec("agent-it12", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it12", "display_name": "Agent IT12", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                pub_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it12"},
                    json={"expected_revision": 1},
                )
                assert pub_res.status_code == 200
                v1_id = UUID(pub_res.json()["agent_version_id"])

                async def _first_promote():
                    return await client.post(
                        f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                        headers={"Authorization": f"Bearer {owner_token}"},
                        json={
                            "agent_version_id": str(v1_id),
                            "environment": "staging",
                            "expected_publication_revision": 0,
                        },
                    )

                r1, r2 = await asyncio.gather(_first_promote(), _first_promote())
                assert {r1.status_code, r2.status_code} == {200, 412}

                with psycopg.connect(owner_url) as conn:
                    rows = conn.execute(
                        "SELECT revision FROM catalog.agent_publications WHERE agent_id = %s AND environment = 'staging'",
                        (agent_id,),
                    ).fetchall()
                    assert len(rows) == 1
                    assert rows[0][0] == 1
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())




# ===========================================================================
# Group C: Idempotency, CAS & Transactional Guarantees
# ===========================================================================

# ===========================================================================
# Group D: RLS & Tenant Isolation
# ===========================================================================



@pytest.mark.integration
def test_it19_set_local_connection_reset_hygiene(repo_test_env):
    """IT-19: SET LOCAL reset hygiene: RLS session settings reset when connection returns to pool."""
    app_url = repo_test_env["app_url"]
    tenant_1 = str(repo_test_env["seeded"]["tenant_1"])

    with psycopg.connect(app_url) as conn:
        with conn.transaction():
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant_1,))
            val = conn.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0]
            assert val == tenant_1

        # In next transaction on same connection, local setting must revert to empty/null
        with conn.transaction():
            val_after = conn.execute("SELECT current_setting('app.tenant_id', true)").fetchone()[0]
            assert val_after in ("", None)


@pytest.mark.integration
def test_it20_negative_domain_error_cases(repo_test_env):
    """IT-20: Negative test cases:
    - Publish with random non-existent UUID -> 404.
    - Promote version belonging to another agent -> 404/422.
    - Promote by user with suspended membership -> 403.
    - Publish archived agent draft -> 409.
    """
    sa_url = repo_test_env["sa_url"]
    ws_1a = repo_test_env["seeded"]["ws_1a"]
    dev_token = repo_test_env["tokens"]["dev_1a"]
    owner_token = repo_test_env["tokens"]["owner_1a"]
    viewer_token = repo_test_env["tokens"]["viewer_1a"]
    deps = repo_test_env["deps"]
    owner_url = repo_test_env["owner_url"]

    async def _run():
        engine = create_async_engine(sa_url, poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override_db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db_session] = override_db
        transport = httpx.ASGITransport(app=app)

        try:
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
                # 1. Non-existent agent publish -> 404
                random_agent = uuid4()
                res_404 = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{random_agent}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-404"},
                    json={"expected_revision": 1},
                )
                assert res_404.status_code == 404

                # Create valid agent and publish
                spec = _make_spec("agent-it20", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it20", "display_name": "Agent IT20", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                pub_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it20"},
                    json={"expected_revision": 1},
                )
                assert pub_res.status_code == 200
                v1_id = UUID(pub_res.json()["agent_version_id"])

                # 2. Promote non-existent version ID -> 404
                random_ver = uuid4()
                res_ver_404 = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(random_ver),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert res_ver_404.status_code == 404

                # 3. Promote by Viewer -> 403 Forbidden
                res_viewer = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {viewer_token}"},
                    json={
                        "agent_version_id": str(v1_id),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert res_viewer.status_code == 403

                # 4. Revoke owner membership -> 403 Forbidden
                with psycopg.connect(owner_url) as conn:
                    conn.execute(
                        "UPDATE iam.memberships SET status = 'revoked' WHERE user_id = %s",
                        (repo_test_env["seeded"]["owner_1a"],),
                    )

                res_suspended = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(v1_id),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert res_suspended.status_code == 403

                # Restore owner membership
                with psycopg.connect(owner_url) as conn:
                    conn.execute(
                        "UPDATE iam.memberships SET status = 'active' WHERE user_id = %s",
                        (repo_test_env["seeded"]["owner_1a"],),
                    )

                # 5. Archive agent draft, then attempt new publish -> 409 Conflict
                with psycopg.connect(owner_url) as conn:
                    conn.execute("UPDATE catalog.agents SET archived_at = now() WHERE id = %s", (agent_id,))

                res_archived = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-archived"},
                    json={"expected_revision": 1},
                )
                assert res_archived.status_code == 409
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())






@pytest.mark.integration
@pytest.mark.parametrize(
    ("operation", "failure_table"),
    [
        ("publish", "catalog.agent_publish_receipts"),
        ("publish", "governance.audit_events"),
        ("publish", "integration.outbox_events"),
        ("promote", "governance.audit_events"),
        ("promote", "integration.outbox_events"),
    ],
)
def test_post_write_fault_rolls_back_entire_lifecycle_transaction(
    repo_test_env: dict[str, Any], operation: str, failure_table: str
) -> None:
    """C08/D09: inject after domain writes, then compare authoritative DB state."""
    env = repo_test_env
    tenant_id = env["seeded"]["tenant_1"]
    workspace_id = env["seeded"]["ws_1a"]
    tables = (
        "catalog.agent_versions", "catalog.agent_tool_bindings",
        "catalog.agent_skill_bindings", "catalog.agent_knowledge_bindings",
        "catalog.agent_publish_receipts", "catalog.agent_publications",
        "governance.audit_events", "integration.outbox_events",
    )

    def counts() -> dict[str, int]:
        with psycopg.connect(env["owner_url"]) as conn:
            # Table identifiers are fixed test constants, never request data.
            return {
                table: conn.execute(
                    f"SELECT count(*) FROM {table} WHERE tenant_id = %s AND workspace_id = %s",
                    (tenant_id, workspace_id),
                ).fetchone()[0]
                for table in tables
            }

    async def scenario() -> None:
        engine = create_async_engine(env["sa_url"], poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override_database():
            async with factory() as session:
                yield session

        prior = dict(app.dependency_overrides)
        app.dependency_overrides[get_db_session] = override_database
        injected = False
        writes_before_failure: list[str] = []

        def fail_write(_conn, _cursor, statement, _parameters, _context, _executemany):
            nonlocal injected
            if statement.lstrip().startswith(("INSERT INTO", "UPDATE")):
                writes_before_failure.append(statement)
            if statement.lstrip().startswith(f"INSERT INTO {failure_table} "):
                injected = True
                raise SQLAlchemyError("Controlled lifecycle regression fault")

        listener_installed = False
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver"
            ) as client:
                developer = {"Authorization": f"Bearer {env['tokens']['dev_1a']}"}
                spec = _make_spec("fault-review", env["deps"])
                created = await client.post(
                    f"/v1/workspaces/{workspace_id}/agents", headers=developer,
                    json={"slug": "fault-review", "display_name": "Fault regression", "spec": spec},
                )
                assert created.status_code == 201, created.text
                agent_id = created.json()["agent_id"]
                prefix = f"/v1/workspaces/{workspace_id}/agents/{agent_id}"
                version_id = None
                if operation == "promote":
                    published = await client.post(
                        f"{prefix}/publish", headers={**developer, "Idempotency-Key": "setup"},
                        json={"expected_revision": 1},
                    )
                    assert published.status_code == 200, published.text
                    version_id = published.json()["agent_version_id"]
                before = counts()
                event.listen(engine.sync_engine, "before_cursor_execute", fail_write)
                listener_installed = True
                if operation == "publish":
                    result = await client.post(
                        f"{prefix}/publish", headers={**developer, "Idempotency-Key": "fault"},
                        json={"expected_revision": 1},
                    )
                    domain_table = "catalog.agent_versions"
                else:
                    result = await client.post(
                        f"{prefix}/promotions",
                        headers={"Authorization": f"Bearer {env['tokens']['owner_1a']}"},
                        json={"agent_version_id": version_id, "environment": "development", "expected_publication_revision": 0},
                    )
                    domain_table = "catalog.agent_publications"
                assert result.status_code == 503, result.text
                assert injected, "The intended post-write failure point must execute"
                assert any(f"INSERT INTO {domain_table} " in sql for sql in writes_before_failure)
                assert counts() == before, "Versions, bindings, receipt, pointer, audit and outbox must all roll back"
        finally:
            if listener_installed:
                event.remove(engine.sync_engine, "before_cursor_execute", fail_write)
            app.dependency_overrides.clear()
            app.dependency_overrides.update(prior)
            await engine.dispose()

    asyncio.run(scenario())


# ============================================================================
# Step 04 Final Review Defect Regressions (RF04-02 .. RF04-06) — Real PostgreSQL
# ============================================================================


@pytest.mark.integration
@pytest.mark.parametrize(
    "kind,expected_field",
    [
        ("toolRefs", "toolRefs[1]"),
        ("skillRefs", "skillRefs[1]"),
        ("knowledgeRefs", "knowledgeRefs[1]"),
        ("two_versions_one_skill", "skillRefs[1]"),
    ],
)
def test_rf04_02_duplicate_and_conflicting_refs_diagnosed_and_rejected_422_real_postgres(
    repo_test_env, kind: str, expected_field: str
):
    """RF04-02: Duplicate/conflicting bindings are saved in draft (201), diagnosed ready=false,
    and rejected by publish with domain 422 (never 503) and zero partial writes."""
    env = repo_test_env
    spec = _make_spec(f"dup-{kind.lower()}", env["deps"])
    if kind == "two_versions_one_skill":
        version_2 = uuid4()
        with psycopg.connect(env["owner_url"]) as conn:
            conn.execute(
                "INSERT INTO catalog.skill_versions "
                "(tenant_id, workspace_id, id, skill_id, version, manifest, skill_md, bundle_ref, bundle_sha256) "
                "VALUES (%s, %s, %s, %s, 2, '{}', '# Skill v2', 's3://skills/v2', %s)",
                (env["seeded"]["tenant_1"], env["seeded"]["ws_1a"], version_2, env["deps"]["skill_id"], "d" * 64),
            )
        spec["skillRefs"].append({"skillId": str(env["deps"]["skill_id"]), "skillVersionId": str(version_2)})
    elif kind == "skillRefs":
        first = spec["skillRefs"][0]
        spec["skillRefs"].append(
            {"skillId": first["skillId"].upper(), "skillVersionId": first["skillVersionId"].upper()}
        )
    else:
        # Also verify case-normalized UUID comparison
        spec[kind].append(spec[kind][0].upper())

    async def scenario():
        engine = create_async_engine(env["sa_url"], poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override():
            async with factory() as session, session.begin():
                yield session

        prior = dict(app.dependency_overrides)
        app.dependency_overrides[get_db_session] = override
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver"
            ) as client:
                base = f"/v1/workspaces/{env['seeded']['ws_1a']}/agents"
                headers = {"Authorization": f"Bearer {env['tokens']['dev_1a']}"}

                created = await client.post(
                    base,
                    headers=headers,
                    json={"slug": f"dup-{kind.lower()}", "display_name": f"Dup {kind}", "spec": spec},
                )
                assert created.status_code == 201, created.text
                agent_id = created.json()["agent_id"]

                validated = await client.post(f"{base}/{agent_id}/validate", headers=headers)
                assert validated.status_code == 200, validated.text
                val_body = validated.json()
                assert val_body["ready"] is False
                assert any(
                    d["field"] == expected_field and d["code"] == "invalid_spec"
                    for d in val_body["diagnostics"]
                ), f"Expected diagnostic for {expected_field}, got {val_body['diagnostics']}"

                published = await client.post(
                    f"{base}/{agent_id}/publish",
                    headers={**headers, "Idempotency-Key": str(uuid4())},
                    json={"expected_revision": 1},
                )
                assert published.status_code == 422, published.text

                with psycopg.connect(env["owner_url"]) as conn:
                    versions = conn.execute(
                        "SELECT count(*) FROM catalog.agent_versions WHERE agent_id = %s",
                        (agent_id,),
                    ).fetchone()[0]
                    receipts = conn.execute(
                        "SELECT count(*) FROM catalog.agent_publish_receipts WHERE agent_id = %s",
                        (agent_id,),
                    ).fetchone()[0]
                    assert versions == 0
                    assert receipts == 0
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(prior)
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_rf04_02_two_distinct_tool_versions_of_same_tool_remain_publishable_real_postgres(
    repo_test_env,
):
    """RF04-02: Schema UNIQUE (tenant_id,workspace_id,agent_version_id,tool_version_id) permits
    two distinct tool_version_ids of the same parent tool."""
    env = repo_test_env
    tool_ver_2 = uuid4()
    with psycopg.connect(env["owner_url"]) as conn:
        conn.execute(
            "INSERT INTO catalog.tool_versions "
            "(tenant_id, workspace_id, id, tool_id, version, input_schema, output_schema, risk, sha256) "
            "VALUES (%s, %s, %s, %s, 2, '{}'::jsonb, '{}'::jsonb, 'read', %s)",
            (env["seeded"]["tenant_1"], env["seeded"]["ws_1a"], tool_ver_2, env["deps"]["tool_id"], "e" * 64),
        )
    spec = _make_spec("two-tool-vers", env["deps"])
    spec["toolRefs"].append(str(tool_ver_2))

    async def scenario():
        engine = create_async_engine(env["sa_url"], poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override():
            async with factory() as session, session.begin():
                yield session

        prior = dict(app.dependency_overrides)
        app.dependency_overrides[get_db_session] = override
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver"
            ) as client:
                base = f"/v1/workspaces/{env['seeded']['ws_1a']}/agents"
                headers = {"Authorization": f"Bearer {env['tokens']['dev_1a']}"}

                created = await client.post(
                    base,
                    headers=headers,
                    json={"slug": "two-tool-vers", "display_name": "Two Tool Versions", "spec": spec},
                )
                assert created.status_code == 201, created.text
                agent_id = created.json()["agent_id"]

                validated = await client.post(f"{base}/{agent_id}/validate", headers=headers)
                assert validated.status_code == 200 and validated.json()["ready"] is True

                published = await client.post(
                    f"{base}/{agent_id}/publish",
                    headers={**headers, "Idempotency-Key": str(uuid4())},
                    json={"expected_revision": 1},
                )
                assert published.status_code == 200, published.text
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(prior)
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.parametrize("repo_test_env", [26], indirect=True)
def test_rf04_03_promote_and_rollback_reject_tool_mutated_to_unsupported_mcp_real_postgres(
    repo_test_env,
):
    """RF04-03: Parent catalog.tools.kind changed to 'mcp' after publish must be rejected
    under FOR SHARE parent lock during promote and rollback, without mutating pointers."""
    env = repo_test_env

    async def scenario():
        engine = create_async_engine(env["sa_url"], poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override():
            async with factory() as session, session.begin():
                yield session

        prior = dict(app.dependency_overrides)
        app.dependency_overrides[get_db_session] = override
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver"
            ) as client:
                base = f"/v1/workspaces/{env['seeded']['ws_1a']}/agents"
                dev_headers = {"Authorization": f"Bearer {env['tokens']['dev_1a']}"}
                owner_headers = {"Authorization": f"Bearer {env['tokens']['owner_1a']}"}

                created = await client.post(
                    base,
                    headers=dev_headers,
                    json={
                        "slug": "mcp-drift-promote",
                        "display_name": "MCP Drift Promote",
                        "spec": _make_spec("mcp-drift-promote", env["deps"]),
                    },
                )
                assert created.status_code == 201, created.text
                agent_id = created.json()["agent_id"]

                # Publish v1 while tool is builtin
                pub_v1 = await client.post(
                    f"{base}/{agent_id}/publish",
                    headers={**dev_headers, "Idempotency-Key": str(uuid4())},
                    json={"expected_revision": 1},
                )
                assert pub_v1.status_code == 200, pub_v1.text
                v1_id = pub_v1.json()["agent_version_id"]

                # Legacy drift is possible only before 0027 protects the Tool identity.
                with psycopg.connect(env["owner_url"]) as conn:
                    conn.execute(
                        "UPDATE catalog.tools SET kind = 'mcp' WHERE id = %s",
                        (env["deps"]["tool_id"],),
                    )

                assert run_migrations(env["owner_url"]) == ["0027", "0028", "0029", "0030"]
                with (
                    psycopg.connect(env["owner_url"]) as conn,
                    pytest.raises(psycopg.errors.CheckViolation),
                ):
                    conn.execute(
                        "UPDATE catalog.tools SET kind='builtin' WHERE id=%s",
                        (env["deps"]["tool_id"],),
                    )

                revalidated = await client.post(f"{base}/{agent_id}/validate", headers=dev_headers)
                assert revalidated.status_code == 200
                assert revalidated.json()["ready"] is False

                promoted = await client.post(
                    f"{base}/{agent_id}/promotions",
                    headers=owner_headers,
                    json={
                        "agent_version_id": v1_id,
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert promoted.status_code == 422, promoted.text
                assert promoted.json()["detail"]["code"] == "unsupported_capability"

                with psycopg.connect(env["owner_url"]) as conn:
                    pointers = conn.execute(
                        "SELECT count(*) FROM catalog.agent_publications WHERE agent_id = %s",
                        (agent_id,),
                    ).fetchone()[0]
                    assert pointers == 0

                # Also verify rollback path: publish v2 without tools, promote v2, then try rollback to v1 (MCP tool)
                spec_no_tools = _make_spec("mcp-drift-promote", env["deps"])
                spec_no_tools["toolRefs"] = []
                patched = await client.patch(
                    f"{base}/{agent_id}",
                    headers={**dev_headers, "If-Match": '"1"'},
                    json={"spec": spec_no_tools},
                )
                assert patched.status_code == 200, patched.text
                pub_v2 = await client.post(
                    f"{base}/{agent_id}/publish",
                    headers={**dev_headers, "Idempotency-Key": str(uuid4())},
                    json={"expected_revision": 2},
                )
                assert pub_v2.status_code == 200, pub_v2.text
                v2_id = pub_v2.json()["agent_version_id"]

                promote_v2 = await client.post(
                    f"{base}/{agent_id}/promotions",
                    headers=owner_headers,
                    json={
                        "agent_version_id": v2_id,
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert promote_v2.status_code == 200, promote_v2.text

                rollback_v1 = await client.post(
                    f"{base}/{agent_id}/promotions",
                    headers=owner_headers,
                    json={
                        "agent_version_id": v1_id,
                        "environment": "development",
                        "expected_publication_revision": 1,
                    },
                )
                assert rollback_v1.status_code == 422, rollback_v1.text
                assert rollback_v1.json()["detail"]["code"] == "unsupported_capability"

                with psycopg.connect(env["owner_url"]) as conn:
                    row = conn.execute(
                        "SELECT agent_version_id, revision FROM catalog.agent_publications "
                        "WHERE agent_id = %s AND environment = 'development'",
                        (agent_id,),
                    ).fetchone()
                    assert str(row[0]) == v2_id
                    assert row[1] == 1
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(prior)
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.parametrize("bad_revision", [False, True, "0", 1.5, 2_147_483_648])
def test_rf04_04_promote_rejects_non_integer_and_out_of_range_revisions_real_postgres(
    repo_test_env, bad_revision
):
    """RF04-04: Non-integer/coerced or out-of-range expected_publication_revision returns 422
    and creates zero publication pointers."""
    env = repo_test_env

    async def scenario():
        engine = create_async_engine(env["sa_url"], poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override():
            async with factory() as session, session.begin():
                yield session

        prior = dict(app.dependency_overrides)
        app.dependency_overrides[get_db_session] = override
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver"
            ) as client:
                base = f"/v1/workspaces/{env['seeded']['ws_1a']}/agents"
                headers = {"Authorization": f"Bearer {env['tokens']['owner_1a']}"}

                created = await client.post(
                    base,
                    headers=headers,
                    json={
                        "slug": "strict-rev-promote",
                        "display_name": "Strict Rev Promote",
                        "spec": _make_spec("strict-rev-promote", env["deps"]),
                    },
                )
                assert created.status_code == 201, created.text
                agent_id = created.json()["agent_id"]

                pub = await client.post(
                    f"{base}/{agent_id}/publish",
                    headers={**headers, "Idempotency-Key": str(uuid4())},
                    json={"expected_revision": 1},
                )
                assert pub.status_code == 200, pub.text

                promoted = await client.post(
                    f"{base}/{agent_id}/promotions",
                    headers=headers,
                    json={
                        "agent_version_id": pub.json()["agent_version_id"],
                        "environment": "production",
                        "expected_publication_revision": bad_revision,
                    },
                )
                assert promoted.status_code == 422, promoted.text

                with psycopg.connect(env["owner_url"]) as conn:
                    pointers = conn.execute(
                        "SELECT count(*) FROM catalog.agent_publications WHERE agent_id = %s",
                        (agent_id,),
                    ).fetchone()[0]
                    assert pointers == 0
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(prior)
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_rf04_05_uncanonicalizable_revision_and_spec_return_422_not_500_real_postgres(
    repo_test_env,
):
    """RF04-05: Oversized revisions (2**53, 10**80) and uncanonicalizable spec numbers
    (limits.maxTotalTokens = 2**53) fail closed with 422 / ready=false and never 500."""
    env = repo_test_env

    async def scenario():
        engine = create_async_engine(env["sa_url"], poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override():
            async with factory() as session, session.begin():
                yield session

        prior = dict(app.dependency_overrides)
        app.dependency_overrides[get_db_session] = override
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver"
            ) as client:
                base = f"/v1/workspaces/{env['seeded']['ws_1a']}/agents"
                headers = {"Authorization": f"Bearer {env['tokens']['dev_1a']}"}

                # 1. Oversized expected_revision rejected at DTO boundary (422, not 500)
                created = await client.post(
                    base,
                    headers=headers,
                    json={
                        "slug": "oversized-rev-test",
                        "display_name": "Oversized Rev Test",
                        "spec": _make_spec("oversized-rev-test", env["deps"]),
                    },
                )
                assert created.status_code == 201, created.text
                agent_id = created.json()["agent_id"]

                for bad_rev in (2**53, 10**80):
                    pub = await client.post(
                        f"{base}/{agent_id}/publish",
                        headers={**headers, "Idempotency-Key": str(uuid4())},
                        json={"expected_revision": bad_rev},
                    )
                    assert pub.status_code == 422, pub.text

                # 2. Uncanonicalizable spec number: draft saves (201), validate reports ready=false, publish returns 422
                large_spec = _make_spec("uncanon-spec-test", env["deps"])
                large_spec["limits"]["maxTotalTokens"] = 2**53
                created_large = await client.post(
                    base,
                    headers=headers,
                    json={
                        "slug": "uncanon-spec-test",
                        "display_name": "Uncanon Spec Test",
                        "spec": large_spec,
                    },
                )
                assert created_large.status_code == 201, created_large.text
                large_agent_id = created_large.json()["agent_id"]

                validated = await client.post(f"{base}/{large_agent_id}/validate", headers=headers)
                assert validated.status_code == 200, validated.text
                assert validated.json()["ready"] is False
                assert any(
                    d["field"] == "spec" and d["code"] == "invalid_spec"
                    for d in validated.json()["diagnostics"]
                )

                pub_large = await client.post(
                    f"{base}/{large_agent_id}/publish",
                    headers={**headers, "Idempotency-Key": str(uuid4())},
                    json={"expected_revision": 1},
                )
                assert pub_large.status_code == 422, pub_large.text

                with psycopg.connect(env["owner_url"]) as conn:
                    versions = conn.execute(
                        "SELECT count(*) FROM catalog.agent_versions WHERE agent_id = %s",
                        (large_agent_id,),
                    ).fetchone()[0]
                    assert versions == 0
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(prior)
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_rf04_06_output_schema_properties_allowed_while_credentials_rejected_real_postgres(
    repo_test_env,
):
    """RF04-06: Structured output schema containing property names like 'total_tokens' and benign
    stop delimiters publishes cleanly (200), while credential-bearing response_format or stop_sequences
    are still rejected (422 invalid_model_setting)."""
    env = repo_test_env
    format_setting = {
        "type": "json_schema",
        "json_schema": {
            "name": "usage",
            "schema": {
                "type": "object",
                "properties": {"total_tokens": {"type": "integer"}},
                "required": ["total_tokens"],
                "additionalProperties": False,
            },
        },
    }
    with psycopg.connect(env["owner_url"]) as conn:
        conn.execute(
            "UPDATE catalog.model_configs SET settings = %s::jsonb WHERE id = %s",
            (
                json.dumps(
                    {
                        "response_format": format_setting,
                        "stop_sequences": ["</secret_section>", "Password:"],
                    }
                ),
                env["deps"]["model_id"],
            ),
        )

    async def scenario():
        engine = create_async_engine(env["sa_url"], poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override():
            async with factory() as session, session.begin():
                yield session

        prior = dict(app.dependency_overrides)
        app.dependency_overrides[get_db_session] = override
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver"
            ) as client:
                base = f"/v1/workspaces/{env['seeded']['ws_1a']}/agents"
                headers = {"Authorization": f"Bearer {env['tokens']['dev_1a']}"}

                created = await client.post(
                    base,
                    headers=headers,
                    json={
                        "slug": "output-schema-ok",
                        "display_name": "Output Schema OK",
                        "spec": _make_spec("output-schema-ok", env["deps"]),
                    },
                )
                assert created.status_code == 201, created.text
                agent_id = created.json()["agent_id"]

                validated = await client.post(f"{base}/{agent_id}/validate", headers=headers)
                assert validated.status_code == 200 and validated.json()["ready"] is True

                pub_ok = await client.post(
                    f"{base}/{agent_id}/publish",
                    headers={**headers, "Idempotency-Key": str(uuid4())},
                    json={"expected_revision": 1},
                )
                assert pub_ok.status_code == 200, pub_ok.text

                # Now inject an actual credential-bearing key into response_format -> MUST reject 422
                with psycopg.connect(env["owner_url"]) as conn:
                    conn.execute(
                        "UPDATE catalog.model_configs SET settings = %s::jsonb WHERE id = %s",
                        (
                            json.dumps(
                                {
                                    "response_format": {
                                        "type": "json_object",
                                        "api_key": "sk-proj-forbidden1234567890",
                                    }
                                }
                            ),
                            env["deps"]["model_id"],
                        ),
                    )

                pub_bad_rf = await client.post(
                    f"{base}/{agent_id}/publish",
                    headers={**headers, "Idempotency-Key": str(uuid4())},
                    json={"expected_revision": 1},
                )
                assert pub_bad_rf.status_code == 422, pub_bad_rf.text
                assert pub_bad_rf.json()["detail"]["code"] == "invalid_model_setting"

                # Inject an actual embedded credential into stop_sequences -> MUST reject 422
                with psycopg.connect(env["owner_url"]) as conn:
                    conn.execute(
                        "UPDATE catalog.model_configs SET settings = %s::jsonb WHERE id = %s",
                        (
                            json.dumps(
                                {
                                    "stop_sequences": [
                                        "Bearer eyJhbGciOiJIUzI1NiJ9.secretpayload"
                                    ]
                                }
                            ),
                            env["deps"]["model_id"],
                        ),
                    )

                pub_bad_stop = await client.post(
                    f"{base}/{agent_id}/publish",
                    headers={**headers, "Idempotency-Key": str(uuid4())},
                    json={"expected_revision": 1},
                )
                assert pub_bad_stop.status_code == 422, pub_bad_stop.text
                assert pub_bad_stop.json()["detail"]["code"] == "invalid_model_setting"
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(prior)
            await engine.dispose()

    asyncio.run(scenario())
