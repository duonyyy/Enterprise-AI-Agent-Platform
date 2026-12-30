"""A04/A05: real scoped app sessions against a disposable PostgreSQL cluster."""

import asyncio
import json
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from control_api.core.database import get_db_session
from control_api.main import app
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.contract.agents.test_tool_contract import VECTORS, builtin
from tests.integration.agents.test_publish import publish_test_env as _publish_env

publish_test_env = _publish_env


@pytest.mark.integration
def test_registry(publish_test_env, monkeypatch):
    env = publish_test_env
    base = f"/v1/workspaces/{env['seeded']['ws_1a']}/tools"

    async def scenario():
        engine = create_async_engine(env["sa_url"], poolclass=NullPool)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def database():
            async with sessions() as session, session.begin():
                yield session

        app.dependency_overrides[get_db_session] = database

        def headers(actor):
            return {"Authorization": "Bearer " + env["tokens"][actor + "_1a"]}

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://testserver",
                headers=headers("owner"),
            ) as client:
                spec = builtin()
                tool = {
                    "toolKey": spec["toolKey"],
                    "displayName": "Synthetic lookup",
                    "kind": "builtin",
                }
                for role in ("dev", "viewer"):
                    assert (
                        await client.post(base, json=tool, headers=headers(role))
                    ).status_code == 403

                async def concurrent(url, body):
                    responses = await asyncio.gather(
                        *(client.post(url, json=body) for _ in range(3))
                    )
                    assert sorted(r.status_code for r in responses) == [200, 200, 201], [
                        r.text for r in responses
                    ]
                    assert len({r.json()["id"] for r in responses}) == 1
                    return responses[0].json()

                parent = await concurrent(base, tool)
                assert (
                    await client.post(base, json=dict(tool, displayName="Different"))
                ).status_code == 409
                url = base + "/" + parent["id"] + "/versions"
                original = await concurrent(url, spec)
                assert (await client.post(url, json=dict(spec, version=2))).status_code == 201
                assert (await client.post(url, json=spec)).json() == original
                changed = dict(spec, executionConfig=dict(spec["executionConfig"], timeoutMs=300))
                assert (await client.post(url, json=changed)).status_code == 409
                assert (await client.post(url, json=dict(spec, version=True))).status_code == 422
                assert (
                    await client.post(
                        url, content=b" " * 65537, headers={"Content-Type": "application/json"}
                    )
                ).status_code == 413
                page = (await client.get(url, params={"limit": 1})).json()
                assert set(page["items"][0]) == {"id", "risk", "version", "sha256"}
                assert (
                    len(
                        (await client.get(url, params={"cursor": page["nextCursor"]})).json()[
                            "items"
                        ]
                    )
                    == 1
                )
                assert (await client.get(url, headers=headers("dev"))).status_code in (403, 404)

                # The synthetic target is DB configuration only. No adapter, HTTP client or credential.
                from control_api.core.settings import settings

                draft = VECTORS["toolSpec"]
                target = VECTORS["target"]
                tenant, workspace = env["seeded"]["tenant_1"], env["seeded"]["ws_1a"]
                connection = target["connectionId"]
                approved = {
                    k: v for k, v in target.items() if k not in {"connectionId", "method", "path"}
                }
                http_tool = await client.post(
                    base,
                    json={
                        "toolKey": draft["toolKey"],
                        "displayName": "Synthetic draft",
                        "kind": "http",
                    },
                )
                endpoint = base + "/" + http_tool.json()["id"] + "/versions"
                assert (await client.post(endpoint, json=draft)).status_code == 422
                with psycopg.connect(env["owner_url"]) as db:
                    db.execute(
                        "INSERT INTO integration.connections (tenant_id,workspace_id,id,name,kind,config) VALUES (%s,%s,%s,'test-10-a','http',%s::jsonb)",
                        (tenant, workspace, connection, json.dumps(approved)),
                    )
                monkeypatch.setattr(settings, "environment", target["environment"])
                monkeypatch.setattr(
                    settings, "tool_test_targets", {f"{tenant}/{workspace}/{connection}": approved}
                )
                result = await client.post(endpoint, json=draft)
                assert result.status_code == 201, result.text
                assert result.json()["sha256"] == VECTORS["expected"]["toolDigest"]
                assert "normalizedOrigin" not in (await client.get(endpoint)).text
                with psycopg.connect(env["owner_url"]) as db:
                    db.execute(
                        "UPDATE integration.connections SET config='{}' WHERE id=%s", (connection,)
                    )
                assert (await client.post(endpoint, json=draft)).status_code == 422

                grant_url = base + "/" + parent["id"] + "/grants"
                role = {
                    "principalKind": "role",
                    "principalKey": "developer",
                    "allowedOperation": "invoke",
                }
                initial = await client.get(grant_url)
                assert initial.status_code == 200, initial.text
                assert (await client.post(grant_url, json=role)).status_code == 428
                assert (
                    await client.post(grant_url, json=role, headers={"If-Match": "*"})
                ).status_code == 422
                # The workspace role is current server state. No role grants are inferred from metadata management.
                for unsupported in (
                    {"principalKey": "viewer"},
                    {"principalKind": "service_account"},
                    {"allowedOperation": "manage"},
                    {"grantId": str(uuid4())},
                ):
                    denied = await client.post(
                        grant_url,
                        json=dict(role, **unsupported),
                        headers={"If-Match": initial.headers["etag"]},
                    )
                    assert denied.status_code == 422
                assert (await client.get(grant_url)).headers["etag"] == initial.headers["etag"]
                assert (await client.get(grant_url, headers=headers("dev"))).status_code == 403
                assert (await client.get(grant_url, headers=headers("viewer"))).status_code == 403
                visible = await client.get(base, headers=headers("dev"))
                assert parent["id"] not in visible.text
                stale = {"If-Match": initial.headers["etag"]}
                results = await asyncio.gather(
                    *(client.post(grant_url, json=role, headers=stale) for _ in range(2))
                )
                assert sorted(r.status_code for r in results) == [201, 412], [
                    r.text for r in results
                ]
                created = next(r for r in results if r.status_code == 201)
                old = grant_url + "/" + created.json()["id"]
                current = {"If-Match": created.headers["etag"]}
                replay = await client.post(grant_url, json=role, headers=current)
                assert replay.status_code == 200 and replay.json() == created.json()
                assert (await client.get(url, headers=headers("dev"))).status_code == 200
                with psycopg.connect(env["owner_url"]) as owner:
                    member = (tenant, workspace, env["seeded"]["dev_1a"])
                    for state, code in (("revoked", 403), ("active", 200)):
                        assert (
                            owner.execute(
                                "UPDATE iam.memberships SET status=%s WHERE tenant_id=%s AND workspace_id=%s AND user_id=%s",
                                (state, *member),
                            ).rowcount
                            == 1
                        )
                        owner.commit()
                        assert (await client.get(url, headers=headers("dev"))).status_code == code
                from tests.integration.agents.test_publish import _make_spec

                draft_spec = _make_spec(
                    "tool-pin", dict(env["deps"], tool_version_id=original["id"])
                )
                draft_spec["knowledgeRefs"] = []
                agent_base = base.removesuffix("/tools") + "/agents"
                agent = await client.post(
                    agent_base,
                    headers=headers("dev"),
                    json={"slug": "tool-pin", "display_name": "Tool pin", "spec": draft_spec},
                )
                assert agent.status_code == 201, agent.text
                agent_url = agent_base + "/" + agent.json()["agent_id"]
                publication = await client.post(
                    agent_url + "/publish",
                    headers=dict(headers("dev"), **{"Idempotency-Key": "registry-pin-v1"}),
                    json={"expected_revision": 1},
                )
                assert publication.status_code == 200, publication.text
                agent_version = publication.json()["agent_version_id"]
                body = {
                    "agent_version_id": agent_version,
                    "environment": "development",
                    "expected_publication_revision": 0,
                }
                denied = await client.post(agent_url + "/promotions", json=body)
                assert (
                    denied.status_code == 422
                    and denied.json()["detail"]["code"] == "dependency_not_permitted"
                ), denied.text
                owner_grant = await client.post(
                    grant_url, json=dict(role, principalKey="owner"), headers=current
                )
                assert owner_grant.status_code == 201
                promoted = await client.post(agent_url + "/promotions", json=body)
                assert promoted.status_code == 200, promoted.text
                assert (await client.post(url, json=dict(spec, version=3))).status_code == 201
                with psycopg.connect(env["owner_url"]) as db:
                    assert db.execute(
                        "SELECT b.tool_version_id,v.sha256 FROM catalog.agent_tool_bindings b JOIN catalog.tool_versions v ON v.id=b.tool_version_id WHERE b.agent_version_id=%s",
                        (agent_version,),
                    ).fetchone() == (UUID(original["id"]), original["sha256"])
                    with pytest.raises(psycopg.Error), db.transaction():
                        db.execute(
                            "UPDATE catalog.agent_tool_bindings SET tool_version_id=gen_random_uuid() WHERE agent_version_id=%s",
                            (agent_version,),
                        )
                owner_revoke = await client.delete(
                    grant_url + "/" + owner_grant.json()["id"],
                    headers={"If-Match": owner_grant.headers["etag"]},
                )
                assert owner_revoke.status_code == 204
                current = {"If-Match": owner_revoke.headers["etag"]}
                revokes = await asyncio.gather(
                    *(client.delete(old, headers=current) for _ in range(2))
                )
                assert sorted(r.status_code for r in revokes) == [204, 412]
                deleted = next(r for r in revokes if r.status_code == 204)
                assert deleted.headers["etag"] == f'"{parent["id"]}:4"'
                assert (await client.post(grant_url, json=role, headers=stale)).status_code == 412
                assert (await client.get(url, headers=headers("dev"))).status_code == 404
                renewed = await client.post(
                    grant_url, json=role, headers={"If-Match": deleted.headers["etag"]}
                )
                assert renewed.status_code == 201 and renewed.json() != created.json()
                assert renewed.headers["etag"] == f'"{parent["id"]}:5"'
                with psycopg.connect(env["app_url"]) as db:
                    _set_scope(db, tenant, workspace, env["seeded"]["owner_1a"])
                    assert db.execute(
                        """SELECT action, count(*) FROM governance.audit_events
                           WHERE tenant_id=%s AND workspace_id=%s
                           AND action IN ('tool.grant','tool.revoke')
                           AND resource_id IN (%s, %s, %s) GROUP BY action ORDER BY action""",
                        (
                            tenant,
                            workspace,
                            created.json()["id"],
                            owner_grant.json()["id"],
                            renewed.json()["id"],
                        ),
                    ).fetchall() == [("tool.grant", 3), ("tool.revoke", 2)]
                assert (
                    await client.delete(old, headers={"If-Match": renewed.headers["etag"]})
                ).status_code == 404
                assert (await client.get(grant_url)).json()["items"][0]["id"] == renewed.json()[
                    "id"
                ]

                with psycopg.connect(env["app_url"]) as db:
                    assert db.execute(
                        "SELECT current_user,rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user"
                    ).fetchone() == ("platform_app", False, False)
                    for tenant, workspace, expected in [
                        ("", "", 0),
                        (str(env["seeded"]["tenant_1"]), "", 0),
                        (str(env["seeded"]["tenant_1"]), str(env["seeded"]["ws_1a"]), 1),
                        (str(env["seeded"]["tenant_1"]), str(uuid4()), 0),
                        (str(uuid4()), str(env["seeded"]["ws_1a"]), 0),
                        ("", "", 0),
                    ]:
                        db.execute(
                            "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                            (tenant, workspace),
                        )
                        assert db.execute(
                            "SELECT count(*) FROM catalog.tools WHERE id=%s", (parent["id"],)
                        ).fetchone() == (expected,)
                        assert db.execute(
                            "SELECT count(*) FROM catalog.tool_grants WHERE id=%s",
                            (renewed.json()["id"],),
                        ).fetchone() == (expected,)
                        assert db.execute(
                            "SELECT count(*) FROM catalog.tool_versions WHERE id=%s",
                            (original["id"],),
                        ).fetchone() == (expected,)
                        if not expected:
                            with (
                                pytest.raises(psycopg.errors.InsufficientPrivilege),
                                db.transaction(),
                            ):
                                db.execute(
                                    "DELETE FROM catalog.tool_grants WHERE id=%s",
                                    (renewed.json()["id"],),
                                )
        finally:
            app.dependency_overrides.pop(get_db_session, None)
            await engine.dispose()

    asyncio.run(scenario())


def _set_scope(db, tenant, workspace, actor):
    db.execute(
        """SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true),
                  set_config('app.user_id',%s,true)""",
        (str(tenant), str(workspace), str(actor)),
    )


def _check_grant_boundary(app_url, seed, tool):
    tenant, workspace = seed["tenant_1"], seed["ws_1a"]
    owner = seed["owner_1a"]
    writer = "SELECT * FROM catalog.mutate_tool_grant(%s,%s,%s,%s)"
    with psycopg.connect(app_url, autocommit=True) as db:
        assert db.execute("SELECT current_user").fetchone() == ("platform_app",)
        for t, w, actor in [
            ("", "", ""),
            (tenant, "", owner),
            (tenant, workspace, ""),
            (uuid4(), workspace, owner),
            (tenant, uuid4(), owner),
            (tenant, workspace, seed["dev_1a"]),
        ]:
            with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
                _set_scope(db, t, w, actor)
                db.execute(writer, (tool, 0, "operator", None))
        with db.transaction():
            _set_scope(db, tenant, workspace, owner)
            old, rev = db.execute(writer, (tool, 0, "operator", None)).fetchone()
            assert rev == 1
            assert db.execute(writer, (tool, 1, "operator", None)).fetchone() == (old, 1)
            with pytest.raises(psycopg.errors.NoDataFound), db.transaction():
                db.execute(writer, (tool, 0, None, old))
            with pytest.raises(psycopg.errors.InvalidParameterValue), db.transaction():
                db.execute(writer, (tool, 1, "operator", old))
            assert db.execute(writer, (tool, 1, None, old)).fetchone() == (old, 2)

        # Reuse the same physical connection after COMMIT, without an actor or scope.
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute(writer, (tool, 2, "operator", None))
        with db.transaction():
            _set_scope(db, tenant, workspace, owner)
            for statement, params in [
                (
                    """INSERT INTO catalog.tool_grants
                    (tenant_id,workspace_id,tool_id,id,principal_kind,principal_key,allowed_operation)
                    VALUES (%s,%s,%s,%s,'role','operator','invoke')""",
                    (tenant, workspace, tool, old),
                ),
                (
                    """INSERT INTO catalog.tool_grants
                    (tenant_id,workspace_id,tool_id,principal_kind,principal_key,allowed_operation)
                    VALUES (%s,%s,%s,'role','operator','invoke')""",
                    (tenant, workspace, tool),
                ),
                ("DELETE FROM catalog.tool_grants WHERE tool_id=%s", (tool,)),
                ("UPDATE catalog.tools SET grant_revision=17 WHERE id=%s", (tool,)),
                ("DELETE FROM catalog.tools WHERE id=%s", (tool,)),
                (
                    """INSERT INTO catalog.tools
                    (tenant_id,workspace_id,tool_key,display_name,kind,grant_revision)
                    VALUES (%s,%s,'forged','test','builtin',17)""",
                    (tenant, workspace),
                ),
            ]:
                with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
                    db.execute(statement, params)
            with db.transaction(force_rollback=True):
                transient, rev = db.execute(writer, (tool, 2, "operator", None)).fetchone()
                assert rev == 3
            assert db.execute(
                "SELECT count(*) FROM governance.audit_events WHERE resource_id=%s",
                (str(transient),),
            ).fetchone() == (0,)
            new, rev = db.execute(writer, (tool, 2, "operator", None)).fetchone()
            assert rev == 3 and new not in (old, transient)
            assert db.execute(writer, (tool, 3, None, old)).fetchone() is None
            assert db.execute(
                "SELECT grant_revision FROM catalog.tools WHERE id=%s", (tool,)
            ).fetchone() == (3,)


@pytest.mark.integration
def test_grant_writer_denies_real_foreign_tools(publish_test_env):
    from tests.integration.agents.test_publish import _seed_tenants_and_workspaces

    env = publish_test_env
    seed = env["seeded"]
    other = _seed_tenants_and_workspaces(env["owner_url"])
    sibling = uuid4()
    with psycopg.connect(env["owner_url"]) as db:
        db.execute(
            "INSERT INTO iam.workspaces (tenant_id,id,slug,name) VALUES (%s,%s,'sibling','Sibling')",
            (seed["tenant_1"], sibling),
        )
        tools = [
            db.execute(
                """INSERT INTO catalog.tools (tenant_id,workspace_id,tool_key,display_name,kind)
                   VALUES (%s,%s,'foreign_tool','Other','builtin') RETURNING id""",
                pair,
            ).fetchone()[0]
            for pair in [(seed["tenant_1"], sibling), (other["tenant_1"], other["ws_1a"])]
        ]
    with psycopg.connect(env["app_url"]) as db:
        _set_scope(db, seed["tenant_1"], seed["ws_1a"], seed["owner_1a"])
        for tool_id in tools:
            with pytest.raises(psycopg.errors.NoDataFound), db.transaction():
                db.execute(
                    "SELECT * FROM catalog.mutate_tool_grant(%s,0,'developer',NULL)", (tool_id,)
                )
        assert db.execute(
            "SELECT count(*) FROM catalog.tools WHERE id=ANY(%s)", (tools,)
        ).fetchone() == (0,)
    with psycopg.connect(env["owner_url"]) as db:
        assert db.execute(
            "SELECT grant_revision FROM catalog.tools WHERE id=ANY(%s)", (tools,)
        ).fetchall() == [(0,), (0,)]
        assert db.execute(
            "SELECT count(*) FROM catalog.tool_grants WHERE tool_id=ANY(%s)", (tools,)
        ).fetchone() == (0,)


@pytest.mark.integration
def test_grant_writer_privileges_and_rollback(publish_test_env):
    env = publish_test_env
    _check_grant_boundary(env["app_url"], env["seeded"], env["deps"]["tool_id"])


@pytest.mark.integration
@pytest.mark.parametrize("head", [26, 27])
def test_upgrade_from_0026_snapshot(isolated_database, postgres_cluster, tmp_path, head):
    import shutil
    from pathlib import Path

    from run_migrations import run_migrations
    from test_postgres_fixture import (
        backup_database,
        database_url,
        restore_database,
        temporary_database,
    )

    from tests.integration.agents.test_publish import (
        _seed_dependencies,
        _seed_tenants_and_workspaces,
    )

    old = tmp_path / f"through{head}"
    old.mkdir()
    for migration in (Path(__file__).resolve().parents[3] / "database/migrations").glob("*.sql"):
        if int(migration.name[:4]) <= head:
            shutil.copyfile(migration, old / migration.name)
    owner = isolated_database["owner_url"]
    assert run_migrations(owner, old)[-1] == f"{head:04d}"
    seed = _seed_tenants_and_workspaces(owner)
    deps = _seed_dependencies(owner, seed["tenant_1"], seed["ws_1a"], seed["dev_1a"])
    source_db = psycopg.conninfo.conninfo_to_dict(owner)["dbname"]
    backup = tmp_path / f"through{head}.dump"
    backup_database({**postgres_cluster, "primary_db": source_db}, backup)
    with temporary_database(postgres_cluster, "tool_upgrade") as db_name:
        restore_database(postgres_cluster, backup, db_name)
        url = database_url(postgres_cluster, db_name)
        assert run_migrations(url) == (["0027", "0028", "0029", "0030"] if head == 26 else ["0028", "0029", "0030"])
        assert run_migrations(url) == []
        with psycopg.connect(database_url(postgres_cluster, db_name, app=True)) as db:
            db.execute(
                "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                (str(seed["tenant_1"]), str(seed["ws_1a"])),
            )
            row = db.execute(
                "SELECT t.grant_revision,v.sha256,v.execution_config FROM catalog.tool_versions v JOIN catalog.tools t ON t.id=v.tool_id WHERE v.id=%s",
                (deps["tool_version_id"],),
            ).fetchone()
            assert row == (0, "b" * 64, {})
            with pytest.raises(psycopg.Error), db.transaction():
                db.execute(
                    "UPDATE catalog.tool_versions SET version=8 WHERE id=%s",
                    (deps["tool_version_id"],),
                )
        _check_grant_boundary(
            database_url(postgres_cluster, db_name, app=True), seed, deps["tool_id"]
        )
