"""08-B security regressions using owned PostgreSQL/MinIO and test session state."""

import asyncio
from dataclasses import replace
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from control_api.core.settings import settings
from control_api.main import app
from control_api.modules.identity.services.session_service import session_manager
from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError
from sqlalchemy.exc import OperationalError

from tests.integration import test_agent_repository_fixes_real_postgres as agents
from tests.integration import test_knowledge_intake as intake
from tests.integration.test_knowledge_intake import (
    connections,
    create,
    headers,
    metadata,
    send,
)

pytestmark = pytest.mark.integration
environment = intake.environment
minio = intake.minio


def counts(env):
    with psycopg.connect(env["db"]["owner_url"]) as c:
        return tuple(
            c.execute("SELECT count(*) FROM " + table).fetchone()[0]
            for table in (
                "knowledge.document_versions",
                "runtime.jobs",
                "integration.outbox_events",
            )
        )


async def grant(client, env, base_path, role, permission, revision):
    result = await client.put(
        base_path + "/grants",
        headers={**headers(env), "If-Match": f'"r{revision}"'},
        json={
            "principal_kind": "user",
            "principal_key": str(env["users"][role]),
            "permission": permission,
        },
    )
    assert result.status_code == 201, result.text


@pytest.mark.parametrize(
    "change", ["bytes", "title", "source_uri", "upload_version", "different_document", "actor"]
)
def test_reserve_sql_failure_never_returns_a_prior_upload_receipt(environment, change):
    env = environment

    async def scenario():
        with connections(env) as (repo, _objects, store, engine):
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture"
                ) as client:
                    base = await create(client, env)
                    prefix = f"/v1/workspaces/{env['w']}/knowledge"
                    bp = prefix + "/bases/" + base["id"]
                    original = await send(client, env, bp + "/documents")
                    assert original.status_code == 202
                    path, data, role = bp + "/documents", b"Knowledge fixture\n", "owner"
                    meta = metadata(data)
                    if change == "bytes":
                        data = b"Different input"
                        meta = metadata(data)
                    elif change in ("title", "source_uri"):
                        meta[change] = (
                            "Different title"
                            if change == "title"
                            else "https://example.test/source"
                        )
                    elif change in ("upload_version", "different_document"):
                        document_id = original.json()["document_id"]
                        if change == "different_document":
                            other = await send(client, env, path, key="other-document-key-001")
                            assert other.status_code == 202
                            document_id = other.json()["document_id"]
                        path = prefix + f"/documents/{document_id}/versions"
                    else:
                        await grant(client, env, bp, "manager", "manage", 1)
                        await grant(client, env, bp, "manager", "write", 2)
                        role = "manager"
                    before = counts(env)

                    async def failed_reserve(*args, **kwargs):
                        raise OperationalError(
                            None, None, RuntimeError("Synthetic reserve failure")
                        )

                    with (
                        patch.object(repo, "reserve", failed_reserve),
                        patch.object(repo, "recover_acceptance") as recovery,
                    ):
                        result = await send(client, env, path, data=data, role=role, meta=meta)
                        assert result.status_code == 503, result.text
                        recovery.assert_not_called()
                    assert counts(env) == before
                    # Without the infrastructure fault, normal identity checks still apply.
                    result = await send(client, env, path, data=data, role=role, meta=meta)
                    assert result.status_code == (404 if change == "actor" else 409), result.text
                    assert counts(env) == before
            finally:
                await store.aclose()
                await engine.dispose()

    asyncio.run(scenario())


def test_acceptance_recovery_binds_exact_operation_and_current_write_authority(environment):
    env = environment

    async def scenario():
        with connections(env) as (repo, _objects, store, engine):
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture"
                ) as client:
                    base = await create(client, env)
                    bp = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}"
                    captured = []
                    reserve = repo.reserve

                    async def capture(*args, **kwargs):
                        r = await reserve(*args, **kwargs)
                        captured.append((r, args[4]))
                        return r

                    with patch.object(repo, "reserve", capture):
                        result = await send(client, env, bp + "/documents")
                    assert result.status_code == 202
                    r, digest = captured[0]
                    actor = Actor(env["t"], env["w"], env["users"]["owner"])
                    key = "fixture-key-00000001"
                    assert await repo.recover_acceptance(actor, r, key, digest) == result.json()
                    for reservation, supplied_key, supplied_hash, code in (
                        (r, key, "0" * 64, "idempotency_hash_conflict"),
                        (r, "different-key-00001", digest, "backend_unavailable"),
                        (replace(r, document_id=uuid4()), key, digest, "backend_unavailable"),
                        (replace(r, version_id=uuid4()), key, digest, "backend_unavailable"),
                    ):
                        with pytest.raises(KnowledgeError, match=code):
                            await repo.recover_acceptance(
                                actor, reservation, supplied_key, supplied_hash
                            )
                    await grant(client, env, bp, "manager", "manage", 1)
                    await grant(client, env, bp, "manager", "write", 2)
                    foreign = Actor(env["t"], env["w"], env["users"]["manager"])
                    with pytest.raises(KnowledgeError, match="not_found"):
                        await repo.recover_acceptance(foreign, r, key, digest)
                    with psycopg.connect(env["db"]["owner_url"]) as c:
                        c.execute(
                            "DELETE FROM knowledge.base_grants WHERE base_id=%s AND permission='write' AND principal_key=%s",
                            (UUID(base["id"]), str(actor.user_id)),
                        )
                    with pytest.raises(KnowledgeError, match="forbidden"):
                        await repo.recover_acceptance(actor, r, key, digest)
                    assert counts(env) == (1, 1, 1)
            finally:
                await store.aclose()
                await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "fault", ["before_commit", "lookup_down", "session_revoked", "write_revoked"]
)
def test_uncertain_acceptance_fails_closed_without_fresh_confirmation(environment, fault):
    env = environment

    async def scenario():
        with connections(env) as (repo, _objects, store, engine):
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture"
                ) as client:
                    base = await create(client, env)
                    bp = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}"
                    finalize = repo._finalize
                    recover = repo.recover_acceptance

                    async def ambiguous(*args, **kwargs):
                        if fault != "before_commit":
                            await finalize(*args, **kwargs)
                        if fault == "session_revoked":
                            session_manager.revoke_session_by_token(env["tokens"]["owner"])
                        if fault == "write_revoked":
                            with psycopg.connect(env["db"]["owner_url"]) as c:
                                c.execute(
                                    "DELETE FROM knowledge.base_grants WHERE base_id=%s AND permission='write' AND principal_key=%s",
                                    (UUID(base["id"]), str(env["users"]["owner"])),
                                )
                        raise OperationalError(
                            None, None, RuntimeError("Synthetic acceptance ACK loss")
                        )

                    async def lookup(*args, **kwargs):
                        if fault == "lookup_down":
                            raise OperationalError(
                                None, None, RuntimeError("Synthetic lookup outage")
                            )
                        return await recover(*args, **kwargs)

                    with (
                        patch.object(repo, "_finalize", ambiguous),
                        patch.object(repo, "recover_acceptance", lookup),
                    ):
                        result = await send(client, env, bp + "/documents")
                    expected = {
                        "before_commit": 503,
                        "lookup_down": 503,
                        "session_revoked": 401,
                        "write_revoked": 403,
                    }
                    assert result.status_code == expected[fault], result.text
                    assert counts(env) == ((1, 0, 0) if fault == "before_commit" else (1, 1, 1))
                    if fault == "lookup_down":
                        replay = await send(client, env, bp + "/documents")
                        assert replay.status_code == 202
                        assert counts(env) == (1, 1, 1)
            finally:
                await store.aclose()
                await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize("permission", ["read", "write", "manage"])
def test_user_grant_normalizes_uuid_and_preserves_noop_revision(environment, permission):
    env = environment

    async def scenario():
        with connections(env) as (_repo, _objects, store, engine):
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture"
                ) as client:
                    base = await create(client, env)
                    bp = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}"
                    target = str(env["users"]["reader"])
                    payload = {
                        "principal_kind": "user",
                        "principal_key": target.upper(),
                        "permission": permission,
                    }
                    first = await client.put(
                        bp + "/grants", headers={**headers(env), "If-Match": '"r1"'}, json=payload
                    )
                    assert first.status_code == 201, first.text
                    assert first.json()["principal_key"] == target
                    payload["principal_key"] = target
                    again = await client.put(
                        bp + "/grants", headers={**headers(env), "If-Match": '"r2"'}, json=payload
                    )
                    assert again.status_code == 200 and again.json() == first.json()
                    assert again.headers["etag"] == '"r2"'
                    effective = await client.get(bp, headers=headers(env, "reader"))
                    assert effective.status_code == 200 and effective.json()[
                        "effective_actions"
                    ] == [permission]
                    with psycopg.connect(env["db"]["owner_url"]) as c:
                        assert c.execute(
                            "SELECT count(*) FROM knowledge.base_grants WHERE principal_key=%s AND base_id=%s",
                            (target, UUID(base["id"])),
                        ).fetchone() == (1,)
                    if permission == "manage":
                        grants = await client.get(bp + "/grants", headers=headers(env))
                        original_manager = next(
                            g
                            for g in grants.json()["items"]
                            if g["permission"] == "manage"
                            and g["principal_key"] == str(env["users"]["owner"])
                        )
                        removed = await client.delete(
                            bp + "/grants/" + original_manager["id"],
                            headers={**headers(env), "If-Match": '"r2"'},
                        )
                        assert removed.status_code == 204
                        last = await client.delete(
                            bp + "/grants/" + first.json()["id"],
                            headers={**headers(env, "reader"), "If-Match": '"r3"'},
                        )
                        assert last.status_code == 403
            finally:
                await store.aclose()
                await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "authorization", ["Basic invalid", "Bearer", "", "invalid", "Bearer invalid"]
)
def test_invalid_authorization_with_cookie_cannot_read_or_create_base(environment, authorization):
    env = environment

    async def scenario():
        with connections(env) as (_repo, _objects, store, engine):
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://fixture",
                    cookies={settings.session_cookie_name: env["tokens"]["owner"]},
                ) as client:
                    path = f"/v1/workspaces/{env['w']}/knowledge/bases"
                    invalid = {"Authorization": authorization, "Origin": "http://fixture"}
                    result = await client.post(
                        path, headers=invalid, json={"slug": "denied-auth", "name": "Synthetic"}
                    )
                    assert result.status_code == 401, result.text
                    assert (await client.get(path, headers=invalid)).status_code == 401
                    with psycopg.connect(env["db"]["owner_url"]) as c:
                        assert c.execute("SELECT count(*) FROM knowledge.bases").fetchone() == (0,)
                        assert c.execute(
                            "SELECT count(*) FROM governance.audit_events WHERE action='knowledge.base.created'"
                        ).fetchone() == (0,)
                    for slug, auth in (("cookie-only", {}), ("valid-bearer", headers(env))):
                        valid = await client.post(
                            path,
                            headers={**auth, "Origin": "http://fixture"},
                            json={"slug": slug, "name": "Synthetic"},
                        )
                        assert valid.status_code == 201, valid.text
            finally:
                await store.aclose()
                await engine.dispose()

    asyncio.run(scenario())


repo_test_env = agents.repo_test_env


def test_retrieval_intersects_sealed_current_agent_binding_and_actor_read(repo_test_env):
    from control_api.core.database import get_db_session
    from control_api.modules.knowledge.repositories.repository import KnowledgeRepository
    from control_api.modules.knowledge.repositories.retrieval import (
        AgentBinding,
        RetrievalRepository,
    )
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    env = repo_test_env
    seeded = env["seeded"]
    workspace = seeded["ws_1a"]
    base = env["deps"]["kb_id"]
    reader = Actor(seeded["tenant_1"], workspace, seeded["dev_1a"])
    denied = replace(reader, user_id=seeded["viewer_1a"])

    async def scenario():
        engine = create_async_engine(env["sa_url"])
        factory = async_sessionmaker(engine, expire_on_commit=False)
        repo = RetrievalRepository(KnowledgeRepository(factory))

        async def db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db_session] = db
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver"
            ) as client:
                path = f"/v1/workspaces/{workspace}/agents"
                draft = await client.post(
                    path,
                    headers=headers(env, "dev_1a"),
                    json={
                        "slug": "agent-read",
                        "display_name": "Read",
                        "spec": agents._make_spec("agent-read", env["deps"]),
                    },
                )
                assert draft.status_code == 201
                path += "/" + draft.json()["agent_id"]
                for revision in (0, 1):
                    pub = await client.post(
                        path + "/publish",
                        headers={
                            **headers(env, "dev_1a"),
                            "Idempotency-Key": f"query-publish-{revision}",
                        },
                        json={"expected_revision": 1},
                    )
                    assert pub.status_code == 200
                    binding = AgentBinding(UUID(pub.json()["agent_version_id"]), "development")
                    with pytest.raises(KnowledgeError, match="not_found"):
                        await repo.pins(reader, base, binding)
                    promoted = await client.post(
                        path + "/promotions",
                        headers=headers(env, "owner_1a"),
                        json={
                            "agent_version_id": str(binding.version),
                            "environment": "development",
                            "expected_publication_revision": revision,
                        },
                    )
                    assert promoted.status_code == 200
                    assert await repo.pins(reader, base, binding) == ()
                    with pytest.raises(KnowledgeError, match="not_found"):
                        await repo.pins(denied, base, binding)
                    if revision == 0:
                        original = binding
                with pytest.raises(KnowledgeError, match="not_found"):
                    await repo.pins(reader, base, original)
        finally:
            app.dependency_overrides.pop(get_db_session, None)
            await engine.dispose()

    asyncio.run(scenario())
