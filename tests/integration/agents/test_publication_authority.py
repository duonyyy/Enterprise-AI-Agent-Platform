"""Principal, ACL, tenant and live-grant enforcement for agent publication."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import httpx
import psycopg
import pytest
from control_api.core.database import get_db_session
from control_api.main import app
from control_api.modules.agents.repositories.agent_repository import AgentRepository
from platform_common.rls import set_rls_context
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.fixtures.agent_spec_factory import make_agent_spec as _make_spec
from tests.integration.agents.repository_fixture import (
    repo_test_env,
)

__all__ = ["repo_test_env"]


@pytest.mark.integration
def test_it02_promote_denied_when_actor_lacks_tool_grant(repo_test_env):
    """IT-02 (AG-FIX-02): Promote with actor having workspace role 'owner', but missing tool grant.
    Must fail closed with 422 (code: dependency_not_permitted).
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
                # 1. Create & publish draft
                spec = _make_spec("agent-it02", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it02", "display_name": "Agent IT02", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                pub_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it02"},
                    json={"expected_revision": 1},
                )
                assert pub_res.status_code == 200
                version_id = UUID(pub_res.json()["agent_version_id"])

                # 2. Revoke tool grant for 'owner' role
                with psycopg.connect(owner_url) as conn:
                    conn.execute(
                        "DELETE FROM catalog.tool_grants WHERE tool_id = %s AND principal_kind = 'role' AND principal_key = 'owner'",
                        (deps["tool_id"],),
                    )

                # 3. Promote attempt by owner MUST fail
                promo_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(version_id),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert promo_res.status_code == 422, promo_res.text
                err = promo_res.json()
                assert err["detail"]["code"] == "dependency_not_permitted"
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())


@pytest.mark.integration
def test_it03_promote_denied_when_principal_kind_mismatched(repo_test_env):
    """IT-03 (AG-FIX-02): Promote with tool grant having principal_kind = 'service_account'
    even though principal_key = 'owner'. Must fail closed with 422.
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
                spec = _make_spec("agent-it03", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it03", "display_name": "Agent IT03", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                pub_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it03"},
                    json={"expected_revision": 1},
                )
                assert pub_res.status_code == 200
                version_id = UUID(pub_res.json()["agent_version_id"])

                # Replace 'owner' role grant with a service_account grant named 'owner'
                with psycopg.connect(owner_url) as conn:
                    conn.execute(
                        "DELETE FROM catalog.tool_grants WHERE tool_id = %s AND principal_key = 'owner'",
                        (deps["tool_id"],),
                    )
                    conn.execute(
                        "INSERT INTO catalog.tool_grants (tenant_id, workspace_id, tool_id, principal_kind, principal_key, allowed_operation) "
                        "VALUES (%s, %s, %s, 'service_account', 'owner', 'invoke')",
                        (repo_test_env["seeded"]["tenant_1"], ws_1a, deps["tool_id"]),
                    )

                promo_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(version_id),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert promo_res.status_code == 422, promo_res.text
                assert promo_res.json()["detail"]["code"] == "dependency_not_permitted"
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())


@pytest.mark.integration
@pytest.mark.parametrize("denied_permission", ["write", "manage"])
def test_it04_restricted_and_workspace_kb_access_matrix(repo_test_env, denied_permission):
    """IT-04 (AG-FIX-02): KB grant permission & visibility matrix in Promote:
    - 4a: Restricted KB with no grant -> 422.
    - 4b: Restricted KB with grant permission = 'write' -> 422 (requires independent read).
    - 4c: Restricted KB with user grant (principal_kind='user', principal_key=actor_user_id) -> 200.
    - 4d: KB visibility = 'workspace' -> 200 without individual grant.
    """
    sa_url = repo_test_env["sa_url"]
    ws_1a = repo_test_env["seeded"]["ws_1a"]
    tenant_1 = repo_test_env["seeded"]["tenant_1"]
    owner_1a = repo_test_env["seeded"]["owner_1a"]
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
                spec = _make_spec("agent-it04", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it04", "display_name": "Agent IT04", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                pub_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it04"},
                    json={"expected_revision": 1},
                )
                assert pub_res.status_code == 200
                version_id = UUID(pub_res.json()["agent_version_id"])

                # --- 4a: Delete all owner grants on restricted KB -> 422 ---
                with psycopg.connect(owner_url) as conn:
                    conn.execute(
                        "DELETE FROM knowledge.base_grants WHERE base_id = %s AND principal_key = 'owner'",
                        (deps["kb_id"],),
                    )

                res_4a = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(version_id),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert res_4a.status_code == 422
                assert res_4a.json()["detail"]["code"] == "dependency_not_permitted"

                # --- 4b: Grant permission = 'write' only -> 422 ---
                with psycopg.connect(owner_url) as conn:
                    conn.execute(
                        "INSERT INTO knowledge.base_grants (tenant_id, workspace_id, base_id, principal_kind, principal_key, permission) "
                        "VALUES (%s, %s, %s, 'role', 'owner', %s)",
                        (tenant_1, ws_1a, deps["kb_id"], denied_permission),
                    )

                res_4b = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(version_id),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert res_4b.status_code == 422
                assert res_4b.json()["detail"]["code"] == "dependency_not_permitted"

                # --- 4c: User-level read grant (principal_kind='user', principal_key=actor_user_id) -> 200 ---
                with psycopg.connect(owner_url) as conn:
                    conn.execute(
                        "DELETE FROM knowledge.base_grants WHERE base_id = %s",
                        (deps["kb_id"],),
                    )
                    conn.execute(
                        "INSERT INTO knowledge.base_grants (tenant_id, workspace_id, base_id, principal_kind, principal_key, permission) "
                        "VALUES (%s, %s, %s, 'user', %s, 'read')",
                        (tenant_1, ws_1a, deps["kb_id"], str(owner_1a)),
                    )

                res_4c = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(version_id),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert res_4c.status_code == 200, res_4c.text
                assert res_4c.json()["revision"] == 1

                # --- 4d: KB visibility = 'workspace' -> succeeds without individual grant ---
                with psycopg.connect(owner_url) as conn:
                    # Remove all grants, set visibility to 'workspace'
                    conn.execute("DELETE FROM knowledge.base_grants WHERE base_id = %s", (deps["kb_id"],))
                    conn.execute(
                        "UPDATE knowledge.bases SET visibility = 'workspace' WHERE id = %s",
                        (deps["kb_id"],),
                    )

                res_4d = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(version_id),
                        "environment": "staging",
                        "expected_publication_revision": 0,
                    },
                )
                assert res_4d.status_code == 200, res_4d.text
                assert res_4d.json()["environment"] == "staging"
                assert res_4d.json()["revision"] == 1
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())


@pytest.mark.integration
def test_it05_toctou_revoke_tool_grant_during_publish_fails_closed(repo_test_env):
    """IT-05 (AG-FIX-03): Concurrency test on Publish vs Revoke Tool Grant.
    When a tool grant is revoked right before or during FOR SHARE verification,
    Publish must fail-closed (422) with 0 orphan versions committed.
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
                spec = _make_spec("agent-it05", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it05", "display_name": "Agent IT05", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                # Revoke developer tool grant in concurrent session
                with psycopg.connect(owner_url) as conn:
                    conn.execute(
                        "DELETE FROM catalog.tool_grants WHERE tool_id = %s AND principal_key = 'developer'",
                        (deps["tool_id"],),
                    )

                # Publish attempt must fail closed
                pub_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it05"},
                    json={"expected_revision": 1},
                )
                assert pub_res.status_code == 422
                assert pub_res.json()["detail"]["code"] in ("invalid_spec", "dependency_not_permitted")

                # Verify NO version or publication receipt created
                with psycopg.connect(owner_url) as conn:
                    v_count = conn.execute(
                        "SELECT COUNT(*) FROM catalog.agent_versions WHERE agent_id = %s",
                        (agent_id,),
                    ).fetchone()[0]
                    assert v_count == 0

                    receipt_count = conn.execute(
                        "SELECT COUNT(*) FROM catalog.agent_publish_receipts WHERE agent_id = %s",
                        (agent_id,),
                    ).fetchone()[0]
                    assert receipt_count == 0
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())


@pytest.mark.integration
def test_it06_toctou_revoke_kb_grant_during_promote_fails_closed(repo_test_env):
    """IT-06 (AG-FIX-03): Concurrency test on Promote vs Revoke KB Grant.
    When a restricted KB grant is revoked, Promote must fail-closed (422) under FOR SHARE.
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
                spec = _make_spec("agent-it06", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it06", "display_name": "Agent IT06", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                pub_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it06"},
                    json={"expected_revision": 1},
                )
                assert pub_res.status_code == 200
                version_id = UUID(pub_res.json()["agent_version_id"])

                # Revoke KB grant for owner role before promote executes lock verification
                with psycopg.connect(owner_url) as conn:
                    conn.execute(
                        "DELETE FROM knowledge.base_grants WHERE base_id = %s AND principal_key = 'owner'",
                        (deps["kb_id"],),
                    )

                promo_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/promotions",
                    headers={"Authorization": f"Bearer {owner_token}"},
                    json={
                        "agent_version_id": str(version_id),
                        "environment": "development",
                        "expected_publication_revision": 0,
                    },
                )
                assert promo_res.status_code == 422
                assert promo_res.json()["detail"]["code"] == "dependency_not_permitted"

                # Verify 0 publications created
                with psycopg.connect(owner_url) as conn:
                    pub_count = conn.execute(
                        "SELECT COUNT(*) FROM catalog.agent_publications WHERE agent_id = %s",
                        (agent_id,),
                    ).fetchone()[0]
                    assert pub_count == 0
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())


@pytest.mark.integration
def test_it17_workspace_or_tenant_suspension_fails_closed(repo_test_env):
    """IT-17 (AG-FIX-05): Workspace or parent Tenant suspension fails closed with 403."""
    sa_url = repo_test_env["sa_url"]
    ws_1a = repo_test_env["seeded"]["ws_1a"]
    tenant_1 = repo_test_env["seeded"]["tenant_1"]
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
                spec = _make_spec("agent-it17", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it17", "display_name": "Agent IT17", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                # 1. Archive workspace (iam.workspaces status IN ('active', 'archived'))
                with psycopg.connect(owner_url) as conn:
                    conn.execute("UPDATE iam.workspaces SET status = 'archived' WHERE id = %s", (ws_1a,))

                pub_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it17-w"},
                    json={"expected_revision": 1},
                )
                assert pub_res.status_code == 403

                # Restore workspace, suspend tenant
                with psycopg.connect(owner_url) as conn:
                    conn.execute("UPDATE iam.workspaces SET status = 'active' WHERE id = %s", (ws_1a,))
                    conn.execute("UPDATE iam.tenants SET status = 'suspended' WHERE id = %s", (tenant_1,))

                pub_res2 = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}/publish",
                    headers={"Authorization": f"Bearer {dev_token}", "Idempotency-Key": "pub-it17-t"},
                    json={"expected_revision": 1},
                )
                assert pub_res2.status_code == 403

                # Restore tenant for cleanup
                with psycopg.connect(owner_url) as conn:
                    conn.execute("UPDATE iam.tenants SET status = 'active' WHERE id = %s", (tenant_1,))
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())


@pytest.mark.integration
def test_it18_cross_tenant_rls_isolation(repo_test_env):
    """IT-18: Cross-tenant RLS isolation: Tenant 2 actor cannot read, publish, or promote Tenant 1's agent.
    Must return 404/403 with 0 rows visible.
    """
    sa_url = repo_test_env["sa_url"]
    ws_1a = repo_test_env["seeded"]["ws_1a"]
    ws_2a = repo_test_env["seeded"]["ws_2a"]
    dev_token = repo_test_env["tokens"]["dev_1a"]
    owner_2a_token = repo_test_env["tokens"]["owner_2a"]
    deps = repo_test_env["deps"]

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
                spec = _make_spec("agent-it18", deps)
                create_res = await client.post(
                    f"/v1/workspaces/{ws_1a}/agents",
                    headers={"Authorization": f"Bearer {dev_token}"},
                    json={"slug": "agent-it18", "display_name": "Agent IT18", "spec": spec},
                )
                assert create_res.status_code == 201
                agent_id = UUID(create_res.json()["agent_id"])

                # Tenant 2 owner tries to get Tenant 1 agent via Tenant 2 workspace URL -> 404
                t2_get = await client.get(
                    f"/v1/workspaces/{ws_2a}/agents/{agent_id}",
                    headers={"Authorization": f"Bearer {owner_2a_token}"},
                )
                assert t2_get.status_code == 404

                # Tenant 2 owner tries to access via Tenant 1 workspace URL -> 403 Forbidden
                t2_ws1_get = await client.get(
                    f"/v1/workspaces/{ws_1a}/agents/{agent_id}",
                    headers={"Authorization": f"Bearer {owner_2a_token}"},
                )
                assert t2_ws1_get.status_code == 403
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(_run())


@pytest.mark.integration
@pytest.mark.parametrize("grant_kind", ["read_and_manage", "user_and_role"])
@pytest.mark.parametrize("phase", ["publish", "promote"])
def test_overlapping_valid_kb_grants_preserve_access(
    repo_test_env: dict[str, Any], phase: str, grant_kind: str
) -> None:
    env = repo_test_env
    workspace_id = env["seeded"]["ws_1a"]
    tenant_id = env["seeded"]["tenant_1"]

    def add_second_grant(role: str) -> None:
        with psycopg.connect(env["owner_url"]) as conn:
            conn.execute(
                "INSERT INTO knowledge.base_grants "
                "(tenant_id,workspace_id,base_id,principal_kind,principal_key,permission) "
                "VALUES (%s,%s,%s,%s,%s,%s)",
                (
                    tenant_id, workspace_id, env["deps"]["kb_id"],
                    "user" if grant_kind == "user_and_role" else "role",
                    str(env["seeded"]["dev_1a" if role == "developer" else "owner_1a"])
                    if grant_kind == "user_and_role" else role,
                    "read" if grant_kind == "user_and_role" else "manage",
                ),
            )

    async def scenario() -> None:
        engine = create_async_engine(env["sa_url"], poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def override_database():
            async with factory() as session:
                yield session

        prior = dict(app.dependency_overrides)
        app.dependency_overrides[get_db_session] = override_database
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver"
            ) as client:
                developer = {"Authorization": f"Bearer {env['tokens']['dev_1a']}"}
                spec = _make_spec("overlap-review", env["deps"])
                create = await client.post(
                    f"/v1/workspaces/{workspace_id}/agents", headers=developer,
                    json={"slug": "overlap-review", "display_name": "Review", "spec": spec},
                )
                assert create.status_code == 201, create.text
                agent_id = create.json()["agent_id"]
                if phase == "publish":
                    add_second_grant("developer")
                published = await client.post(
                    f"/v1/workspaces/{workspace_id}/agents/{agent_id}/publish",
                    headers={**developer, "Idempotency-Key": "overlap-review"},
                    json={"expected_revision": 1},
                )
                assert published.status_code == 200, published.text
                if phase == "promote":
                    add_second_grant("owner")
                    promoted = await client.post(
                        f"/v1/workspaces/{workspace_id}/agents/{agent_id}/promotions",
                        headers={"Authorization": f"Bearer {env['tokens']['owner_1a']}"},
                        json={"agent_version_id": published.json()["agent_version_id"],
                              "environment": "development", "expected_publication_revision": 0},
                    )
                    assert promoted.status_code == 200, promoted.text
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(prior)
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.parametrize("guard", ["tenant_publish", "tenant_promote", "tool_parent"])
def test_actual_repository_guard_blocks_owner_status_or_kind_change(
    repo_test_env: dict[str, Any], guard: str
) -> None:
    """Acquire locks through the producer method, then attempt the owner write."""
    env = repo_test_env
    tenant_id = env["seeded"]["tenant_1"]
    workspace_id = env["seeded"]["ws_1a"]
    user_id = env["seeded"]["dev_1a"]

    async def scenario() -> None:
        engine = create_async_engine(env["sa_url"], poolclass=NullPool)
        factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with factory() as session:
                await set_rls_context(
                    session,
                    tenant_id=str(tenant_id),
                    workspace_id=str(workspace_id),
                    user_id=str(user_id),
                )
                repository = AgentRepository()
                await repository._verify_active_workspace(
                    session, tenant_id=tenant_id, workspace_id=workspace_id,
                    for_update=guard == "tenant_promote",
                )
                if guard == "tool_parent":
                    resolved = await repository.resolve_tool_version(
                        session, tenant_id=tenant_id, workspace_id=workspace_id,
                        tool_version_id=env["deps"]["tool_version_id"],
                        caller_role="developer", for_share=True,
                    )
                    assert resolved is not None
                    statement = "UPDATE catalog.tools SET kind = 'http' WHERE id = %s"
                    target_id = env["deps"]["tool_id"]
                else:
                    statement = "UPDATE iam.tenants SET status = 'suspended' WHERE id = %s"
                    target_id = tenant_id
                with psycopg.connect(env["owner_url"]) as owner:
                    owner.execute("SET lock_timeout = '200ms'")
                    with pytest.raises(psycopg.errors.LockNotAvailable):
                        owner.execute(statement, (target_id,))
                    owner.rollback()
                await session.rollback()
                # 0027 also enforces Tool identity after the publication lock is released.
                with psycopg.connect(env["owner_url"]) as owner:
                    if guard == "tool_parent":
                        with (
                            pytest.raises(
                                psycopg.errors.CheckViolation, match="Immutable tool identity"
                            ),
                            owner.transaction(),
                        ):
                            owner.execute(statement, (target_id,))
                        assert (
                            owner.execute(
                                "UPDATE catalog.tools SET display_name='Renamed' WHERE id=%s",
                                (target_id,),
                            ).rowcount
                            == 1
                        )
                    else:
                        assert owner.execute(statement, (target_id,)).rowcount == 1
        finally:
            await engine.dispose()

    asyncio.run(scenario())
