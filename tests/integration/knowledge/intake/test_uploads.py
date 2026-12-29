"""08-B real PostgreSQL app role + MinIO through mounted HTTP routes.

Only session store is in-memory: no IdP or Redis availability claim. No parser/model.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import secrets
import subprocess
import sys
import zipfile
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from control_api.core.settings import settings
from control_api.main import app
from control_api.modules.identity.repositories.session_repository import InMemoryRevocationStore
from control_api.modules.identity.services.session_service import session_manager
from control_api.modules.knowledge.api.dependencies import get_objects, get_repository
from control_api.modules.knowledge.dto.validation import canonical, metadata_plan
from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError
from control_api.modules.knowledge.repositories.repository import KnowledgeRepository
from control_api.modules.knowledge.repositories.storage import KnowledgeObjects
from platform_common.object_contracts import RunDataStorageUnavailableError
from platform_common.object_store import S3SigV4ObjectStore
from run_migrations import run_migrations
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from test_postgres_fixture import docker

from tests.integration.knowledge.indexing.test_object_vector_durability import (
    cycle,
    endpoint,
    owned_service,
)

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(scope="module")
def minio():
    secret = secrets.token_hex(24)
    app_secret = secrets.token_hex(24)
    with owned_service(
        "enterprise-agent-platform-minio:silo-20261226",
        9000,
        "/data",
        ("server", "/data"),
        ("MINIO_ROOT_USER=fixture_root", f"MINIO_ROOT_PASSWORD={secret}"),
    ) as resource:
        url = endpoint(resource, "/minio/health/ready")
        docker(
            "exec",
            resource["container_id"],
            "mc",
            "alias",
            "set",
            "fixture",
            "http://127.0.0.1:9000",
            "fixture_root",
            secret,
        )
        docker("exec", resource["container_id"], "mc", "mb", "fixture/knowledge-fixture")
        docker(
            "exec",
            resource["container_id"],
            "mc",
            "admin",
            "user",
            "add",
            "fixture",
            "fixture_app",
            app_secret,
        )
        docker(
            "exec",
            resource["container_id"],
            "mc",
            "admin",
            "policy",
            "attach",
            "fixture",
            "readwrite",
            "--user",
            "fixture_app",
        )
        yield resource, url, app_secret


@pytest.fixture
def environment(isolated_database, minio, monkeypatch):
    run_migrations(isolated_database["owner_url"], ROOT / "database/migrations")
    t, w, other_w, foreign_t, foreign_w = [uuid4() for _ in range(5)]
    users = {
        role: uuid4() for role in ("owner", "admin", "writer", "manager", "reader", "outsider")
    }
    with psycopg.connect(isolated_database["owner_url"]) as c:
        for tenant in (t, foreign_t):
            c.execute(
                "INSERT INTO iam.tenants(id,slug,name) VALUES(%s,%s,%s)",
                (tenant, "t-" + tenant.hex[:12], "Fixture"),
            )
        for tenant, workspace in ((t, w), (t, other_w), (foreign_t, foreign_w)):
            c.execute(
                "INSERT INTO iam.workspaces(tenant_id,id,slug,name) VALUES(%s,%s,%s,%s)",
                (tenant, workspace, "w-" + workspace.hex[:12], "Fixture"),
            )
        for role, user in users.items():
            c.execute(
                "INSERT INTO iam.users(id,issuer,subject) VALUES(%s,%s,%s)",
                (user, settings.oidc_issuer, str(user)),
            )
            c.execute(
                "INSERT INTO iam.memberships(tenant_id,workspace_id,user_id,role) VALUES(%s,%s,%s,%s)",
                (t, w, user, role if role in ("owner", "admin") else "developer"),
            )
        for tenant, workspace in ((t, other_w), (foreign_t, foreign_w)):
            c.execute(
                "INSERT INTO iam.memberships(tenant_id,workspace_id,user_id,role) VALUES(%s,%s,%s,'owner')",
                (tenant, workspace, users["owner"]),
            )
    monkeypatch.setattr(settings, "knowledge_intake_enabled", True)
    monkeypatch.setattr(session_manager, "denylist", InMemoryRevocationStore())
    sessions = {
        role: session_manager.create_session(str(user), settings.oidc_issuer, str(user))
        for role, user in users.items()
    }
    tokens = {role: pair[1] for role, pair in sessions.items()}
    yield {
        "db": isolated_database,
        "minio": (minio[0], endpoint(minio[0], "/minio/health/ready"), minio[2]),
        "t": t,
        "w": w,
        "other_w": other_w,
        "foreign_t": foreign_t,
        "foreign_w": foreign_w,
        "users": users,
        "tokens": tokens,
        "sessions": sessions,
    }


@contextmanager
def connections(env):
    info = psycopg.conninfo.conninfo_to_dict(env["db"]["app_url"])
    url = f"postgresql+asyncpg://{info['user']}:{info['password']}@{info['host']}:{info['port']}/{info['dbname']}"
    engine = create_async_engine(url, poolclass=NullPool)
    repo = KnowledgeRepository(async_sessionmaker(engine, expire_on_commit=False))
    _resource, url, secret = env["minio"]
    store = S3SigV4ObjectStore(
        endpoint=url, access_key="fixture_app", secret_key=secret, bucket="knowledge-fixture"
    )
    objects = KnowledgeObjects(store)

    async def object_dep():
        yield objects

    app.dependency_overrides[get_repository] = lambda: repo
    app.dependency_overrides[get_objects] = object_dep
    try:
        yield repo, objects, store, engine
    finally:
        app.dependency_overrides.pop(get_repository, None)
        app.dependency_overrides.pop(get_objects, None)


def headers(env, role="owner"):
    return {"Authorization": "Bearer " + env["tokens"][role]}


def test_knowledge_hold_is_explicit_owner_only_and_revision_checked(environment):
    env = environment
    with connections(env) as (_repo, _objects, store, engine):

        async def scenario():
            path = f"/v1/workspaces/{env['w']}/governance/retention-policies/knowledge_content"
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture"
            ) as client:
                assert (await client.get(path, headers=headers(env))).status_code == 404
                body = {"legal_hold": True, "change_ref": str(uuid4())}
                create_headers = {**headers(env), "If-None-Match": "*"}
                denied = await client.put(
                    path, json=body, headers={**headers(env, "admin"), "If-None-Match": "*"}
                )
                assert denied.status_code == 403, denied.text
                created = await client.put(path, json=body, headers=create_headers)
                assert created.status_code == 201, created.text
                assert created.json() == {
                    "data_class": "knowledge_content",
                    "retention_days": 30,
                    "legal_hold": True,
                    "revision": 1,
                }
                duplicate = await client.put(path, json=body, headers=create_headers)
                assert duplicate.status_code == 412, duplicate.text
                released = await client.put(
                    path,
                    json={**body, "legal_hold": False},
                    headers={**headers(env), "If-Match": created.headers["etag"]},
                )
                assert released.status_code == 200, released.text
                assert released.json()["legal_hold"] is False and released.json()["revision"] == 2
                stale = await client.put(
                    path, json=body, headers={**headers(env), "If-Match": created.headers["etag"]}
                )
                assert stale.status_code == 412, stale.text
                base = await create(client, env)
                with psycopg.connect(env["db"]["owner_url"]) as connection:
                    connection.execute(
                        """
                        INSERT INTO knowledge.documents
                         (tenant_id,workspace_id,base_id,title,deleted_at,purge_claim_id,
                          purge_generation,purge_plan_ref,purge_plan_sha256,purge_plan_size_bytes)
                        VALUES(%s,%s,%s,'Synthetic claimed document',clock_timestamp()-interval '721 hours',
                          %s,1,'fixture-plan-identity',%s,1)
                    """,
                        (env["t"], env["w"], base["id"], uuid4(), "a" * 64),
                    )
                raced = await client.put(
                    path, json=body, headers={**headers(env), "If-Match": released.headers["etag"]}
                )
                assert raced.status_code == 409, raced.text
                assert raced.json()["detail"]["code"] == "purge_in_progress"
                assert (await client.get(path, headers=headers(env))).json() == released.json()
            with psycopg.connect(env["db"]["owner_url"]) as connection:
                events = connection.execute(
                    """
                    SELECT details_redacted->>'change_ref' FROM governance.audit_events
                    WHERE tenant_id=%s AND workspace_id=%s AND action='governance.knowledge_content.hold'
                """,
                    (env["t"], env["w"]),
                ).fetchall()
                assert events == [(body["change_ref"],)] * 3
            await store.aclose()
            await engine.dispose()

        asyncio.run(scenario())


def metadata(data=b"Knowledge fixture\n", filename="fixture.txt", mime="text/plain"):
    return {
        "title": "Synthetic document",
        "filename": filename,
        "declared_mime": mime,
        "checksum_sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
    }


async def send(
    client,
    env,
    path,
    data=b"Knowledge fixture\n",
    key="fixture-key-00000001",
    role="owner",
    meta=None,
):
    m = meta or metadata(data)
    return await client.post(
        path,
        headers={**headers(env, role), "Idempotency-Key": key},
        files={
            "metadata": (None, json.dumps(m), "application/json"),
            "file": ("untrusted-name.txt", data, m["declared_mime"]),
        },
    )


async def create(client, env, slug="fixture-base"):
    response = await client.post(
        f"/v1/workspaces/{env['w']}/knowledge/bases",
        headers=headers(env),
        json={"slug": slug, "name": "Fixture"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_version_history_filters_before_paging_and_invalidates_stale_cursor(environment):
    env = environment
    with connections(env) as (_repo, _objects, store, engine):

        async def scenario():
            try:
                prefix = f"/v1/workspaces/{env['w']}/knowledge"
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture"
                ) as client:
                    base = await create(client, env)
                    with psycopg.connect(env["db"]["owner_url"]) as connection:
                        for user, permission in (
                            ("reader", "read"),
                            ("writer", "write"),
                            ("manager", "manage"),
                        ):
                            connection.execute(
                                """
                                INSERT INTO knowledge.base_grants
                                (tenant_id,workspace_id,base_id,principal_kind,principal_key,permission)
                                VALUES(%s,%s,%s,'user',%s,%s)
                            """,
                                (
                                    env["t"],
                                    env["w"],
                                    base["id"],
                                    str(env["users"][user]),
                                    permission,
                                ),
                            )
                    first = await send(client, env, f"{prefix}/bases/{base['id']}/documents")
                    document = first.json()["document_id"]
                    path = f"{prefix}/documents/{document}/versions"
                    second = await send(
                        client, env, path, role="writer", key="history-version-0002"
                    )
                    assert second.status_code == 202, second.text
                    page = await client.get(
                        path, headers=headers(env, "manager"), params={"limit": 1}
                    )
                    assert page.status_code == 200, page.text
                    body = page.json()
                    assert [item["version"] for item in body["items"]] == [2]
                    assert body["items"][0]["latest_ingestion_job"]["status"] == "queued"
                    token = body["next_cursor"]
                    assert token
                    other = await client.get(path, headers=headers(env), params={"cursor": token})
                    assert other.status_code == 404
                    older = await client.get(
                        path, headers=headers(env, "manager"), params={"cursor": token}
                    )
                    assert [item["version"] for item in older.json()["items"]] == [1]
                    assert (
                        await client.get(path, headers=headers(env, "reader"))
                    ).status_code == 404
                    assert (
                        await client.get(path, headers=headers(env, "writer"))
                    ).status_code == 403
                    assert (
                        await client.get(path, headers=headers(env, "admin"))
                    ).status_code == 404
                    added = await send(client, env, path, key="history-version-0003")
                    assert added.status_code == 202, added.text
                    stale = await client.get(
                        path, headers=headers(env, "manager"), params={"cursor": token}
                    )
                    assert stale.status_code == 409
                    assert stale.json()["detail"]["code"] == "stale_version"
            finally:
                await store.aclose()
                await engine.dispose()

        asyncio.run(scenario())


def test_http_upload_replay_new_version_queue_outbox_bytes_and_fresh_process_state(environment):
    env = environment

    async def scenario():
        with connections(env) as (_repo, objects, store, engine):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture"
            ) as client:
                base = await create(client, env)
                prefix = f"/v1/workspaces/{env['w']}/knowledge"
                path = prefix + f"/bases/{base['id']}/documents"
                first = await send(client, env, path)
                assert first.status_code == 202, first.text
                receipt = first.json()
                assert receipt["receipt_phase"] == "accepted"
                assert (await send(client, env, path)).json() == receipt
                conflict = await send(client, env, path, b"different bytes")
                assert conflict.status_code == 409
                assert conflict.json()["detail"]["code"] == "idempotency_hash_conflict"
                control = await client.get(
                    prefix + "/documents/" + receipt["document_id"], headers=headers(env)
                )
                assert control.status_code == 200 and control.headers["etag"] == '"r2"'
                assert set(control.json()) == {
                    "id",
                    "base_id",
                    "revision",
                    "created_at",
                    "deleted_at",
                    "restore_until",
                }
                second = await send(
                    client,
                    env,
                    prefix + "/documents/" + receipt["document_id"] + "/versions",
                    key="fixture-key-00000002",
                )
                assert second.status_code == 202, second.text
                assert second.json()["version"] == 2
                job = await client.get(
                    prefix + "/ingestion-jobs/" + receipt["ingestion_job_id"], headers=headers(env)
                )
                assert job.json()["status"] == "queued" and job.json()["attempt"] == 0
                assert job.json()["stage"] == "queued"
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    rows = c.execute(
                        "SELECT object_key,checksum_sha256,intake_ref,intake_sha256,intake_size_bytes FROM knowledge.document_versions WHERE id=%s",
                        (UUID(receipt["document_version_id"]),),
                    ).fetchone()
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.ingestion_jobs"
                    ).fetchone() == (2,)
                    assert c.execute(
                        "SELECT count(*) FROM runtime.jobs WHERE job_type='ingest' AND status='queued' AND run_id IS NULL"
                    ).fetchone() == (2,)
                    assert c.execute(
                        "SELECT count(*) FROM integration.outbox_events WHERE event_type='knowledge.upload.accepted.v1'"
                    ).fetchone() == (2,)
                    assert c.execute(
                        "SELECT count(*) FROM governance.audit_events WHERE action='knowledge.upload.accepted'"
                    ).fetchone() == (2,)
                    event = c.execute(
                        "SELECT payload FROM integration.outbox_events LIMIT 1"
                    ).fetchone()[0]
                    assert "filename" not in json.dumps(
                        event
                    ) and "Synthetic document" not in json.dumps(event)
                assert (
                    await objects.get(rows[0], rows[1].strip(), len(b"Knowledge fixture\n"))
                    == b"Knowledge fixture\n"
                )
                intake = json.loads(await objects.get(rows[2], rows[3], rows[4]))
                assert intake["authority_ref"] is None
                assert intake["metadata"] == metadata()
                assert base["id"] in rows[0] and "fixture.txt" not in rows[0]
            await store.aclose()
            await engine.dispose()
        # New engine + storage client after disposing all service instances. MinIO restart as well.
        cycle(env["minio"][0], False)
        env["minio"] = (
            env["minio"][0],
            endpoint(env["minio"][0], "/minio/health/ready"),
            env["minio"][2],
        )
        with connections(env) as (_repo, objects, store, engine):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture"
            ) as client:
                lookup = await client.get(
                    prefix + f"/bases/{base['id']}/upload-receipt",
                    headers={**headers(env), "Idempotency-Key": "fixture-key-00000001"},
                )
                assert lookup.json() == receipt
                assert (await send(client, env, path)).json() == receipt
                assert (
                    await objects.get(rows[0], rows[1].strip(), len(b"Knowledge fixture\n"))
                    == b"Knowledge fixture\n"
                )
            await store.aclose()
            await engine.dispose()
        info = psycopg.conninfo.conninfo_to_dict(env["db"]["app_url"])
        child_env = {
            **os.environ,
            "DATABASE_URL": f"postgresql+asyncpg://{info['user']}:{info['password']}@{info['host']}:{info['port']}/{info['dbname']}",
            "KNOWLEDGE_INTAKE_ENABLED": "true",
            "AUTH_STORE_TYPE": "memory",
            "ENVIRONMENT": "development",
            "S3_ENDPOINT": env["minio"][1],
            "S3_ACCESS_KEY": "fixture_app",
            "S3_SECRET_KEY": env["minio"][2],
            "S3_BUCKET": "knowledge-fixture",
            "JWT_SECRET_KEY": settings.jwt_secret_key.get_secret_value(),
            "KN_FIXTURE_SESSION_STATE": json.dumps(asdict(env["sessions"]["owner"][0])),
            "KN_FIXTURE_TOKEN": env["tokens"]["owner"],
            "KN_FIXTURE_RECEIPT": json.dumps(receipt),
            "KN_FIXTURE_PREFIX": prefix + f"/bases/{base['id']}",
            "PYTHONPATH": os.pathsep.join(
                str(ROOT / p)
                for p in (
                    "apps/control-api/src",
                    "libs/python/platform-common/src",
                    "libs/python/agent-contracts/src",
                )
            ),
        }
        child = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-B", str(ROOT / "tests/helpers/knowledge_restart_probe.py")],
            cwd=ROOT,
            env=child_env,
            capture_output=True,
            check=False,
            text=True,
            timeout=30,
        )
        assert child.returncode == 0, "Fresh-process probe failed: " + child.stderr[-1200:]
        assert (
            child.stdout.strip()
            == "PASS fresh-process HTTP receipt and replay; no duplicate admission"
        )

    asyncio.run(scenario())


def test_concurrent_key_collision_and_scoped_acl_no_admin_bypass(environment):
    env = environment

    async def scenario():
        with connections(env) as (_repo, _objects, store, engine):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture"
            ) as client:
                base = await create(client, env)
                prefix = f"/v1/workspaces/{env['w']}/knowledge"
                bp = prefix + f"/bases/{base['id']}"
                results = await asyncio.gather(
                    send(client, env, bp + "/documents"), send(client, env, bp + "/documents")
                )
                assert all(r.status_code in (202, 409) for r in results), [r.text for r in results]
                assert any(r.status_code == 202 for r in results)
                replay = await send(client, env, bp + "/documents")
                receipt = replay.json()
                assert replay.status_code == 202
                assert (await client.get(bp, headers=headers(env, "admin"))).status_code == 404
                revision = 1
                for role, permission in [
                    ("writer", "write"),
                    ("manager", "manage"),
                    ("reader", "read"),
                ]:
                    grant = await client.put(
                        bp + "/grants",
                        headers={**headers(env), "If-Match": f'"r{revision}"'},
                        json={
                            "principal_kind": "user",
                            "principal_key": str(env["users"][role]),
                            "permission": permission,
                        },
                    )
                    assert grant.status_code == 201, grant.text
                    revision += 1
                for role in ("writer", "manager", "reader"):
                    get = await client.get(bp, headers=headers(env, role))
                    assert get.status_code == 200
                    assert get.json()["effective_actions"] == [
                        {"writer": "write", "manager": "manage", "reader": "read"}[role]
                    ]
                assert (
                    await client.get(bp + "/documents", headers=headers(env, "writer"))
                ).status_code == 403
                for role in ("reader", "writer"):
                    assert (
                        await client.get(
                            prefix
                            + "/document-versions/"
                            + receipt["document_version_id"]
                            + "/receipt",
                            headers=headers(env, role),
                        )
                    ).status_code == 404
                m = await client.get(
                    prefix + "/document-versions/" + receipt["document_version_id"] + "/receipt",
                    headers=headers(env, "manager"),
                )
                assert m.json() == receipt and "filename" not in m.text
                assert (
                    await send(
                        client, env, bp + "/documents", role="manager", key="manager-no-write-01"
                    )
                ).status_code == 403
                assert (
                    await send(
                        client, env, bp + "/documents", role="writer", key="writer-accepted-0001"
                    )
                ).status_code == 202
                for workspace in (env["other_w"], env["foreign_w"]):
                    assert (
                        await client.get(
                            f"/v1/workspaces/{workspace}/knowledge/bases/" + base["id"],
                            headers=headers(env),
                        )
                    ).status_code == 404
                cookies = {settings.session_cookie_name: env["tokens"]["owner"]}
                bad = await client.post(
                    prefix + "/bases",
                    cookies=cookies,
                    headers={"Origin": "https://evil.invalid", "Sec-Fetch-Site": "cross-site"},
                    json={"slug": "bad-origin", "name": "Denied"},
                )
                assert bad.status_code == 403 and "evil.invalid" not in bad.text
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.document_versions"
                    ).fetchone() == (2,)
                    assert c.execute("SELECT count(*) FROM runtime.jobs").fetchone() == (2,)
            await store.aclose()
            await engine.dispose()

    asyncio.run(scenario())


def test_object_ack_loss_sql_rollback_receipt_and_safe_reconciliation(environment):
    env = environment

    async def scenario():
        with connections(env) as (_repo, objects, store, engine):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture"
            ) as client:
                base = await create(client, env)
                prefix = f"/v1/workspaces/{env['w']}/knowledge"
                bp = prefix + f"/bases/{base['id']}"
                original_put = objects.put

                async def lost_ack(key, data, content_type):
                    await original_put(key, data, content_type)
                    raise RunDataStorageUnavailableError("Injected ACK loss")

                with patch.object(objects, "put", lost_ack):
                    failed = await send(client, env, bp + "/documents")
                assert failed.status_code == 503, failed.text
                receipt = (
                    await client.get(
                        bp + "/upload-receipt",
                        headers={**headers(env), "Idempotency-Key": "fixture-key-00000001"},
                    )
                ).json()
                assert receipt["receipt_phase"] == "unknown" and receipt["ingestion_job_id"] is None
                assert (await send(client, env, bp + "/documents")).status_code == 409
                # Deterministically advance only this owned reservation before installing its guarded next transition.
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    c.execute(
                        "ALTER TABLE knowledge.document_versions DISABLE TRIGGER intake_receipt_guard"
                    )
                    c.execute(
                        "UPDATE knowledge.document_versions SET reservation_until=clock_timestamp()-interval '1 second' WHERE id=%s",
                        (UUID(receipt["document_version_id"]),),
                    )
                    c.execute("SET CONSTRAINTS ALL IMMEDIATE")
                    c.execute(
                        "ALTER TABLE knowledge.document_versions ENABLE TRIGGER intake_receipt_guard"
                    )
                reconciled = await send(client, env, bp + "/documents")
                assert reconciled.status_code == 202, reconciled.text
                assert reconciled.json()["document_version_id"] == receipt["document_version_id"]
                # Fail the acceptance transaction after object writes, using real DB trigger, no fake repository.
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    c.execute("""CREATE FUNCTION governance.reject_fixture_intake() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
                        IF NEW.action='knowledge.upload.accepted' THEN RAISE EXCEPTION 'fixture audit fault'; END IF; RETURN NEW; END $$""")
                    c.execute(
                        "CREATE TRIGGER fixture_audit_fault BEFORE INSERT ON governance.audit_events FOR EACH ROW EXECUTE FUNCTION governance.reject_fixture_intake()"
                    )
                broken = await send(client, env, bp + "/documents", key="fixture-sql-failure-01")
                assert broken.status_code == 503, broken.text
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    assert c.execute("SELECT count(*) FROM runtime.jobs").fetchone() == (1,)
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.ingestion_jobs"
                    ).fetchone() == (1,)
                    assert c.execute(
                        "SELECT count(*) FROM integration.outbox_events"
                    ).fetchone() == (1,)
                    c.execute("DROP TRIGGER fixture_audit_fault ON governance.audit_events")
                    c.execute(
                        "ALTER TABLE knowledge.document_versions DISABLE TRIGGER intake_receipt_guard"
                    )
                    c.execute(
                        "UPDATE knowledge.document_versions SET reservation_until=clock_timestamp()-interval '1 second' WHERE upload_key='fixture-sql-failure-01'"
                    )
                    c.execute("SET CONSTRAINTS ALL IMMEDIATE")
                    c.execute(
                        "ALTER TABLE knowledge.document_versions ENABLE TRIGGER intake_receipt_guard"
                    )
                retried = await send(client, env, bp + "/documents", key="fixture-sql-failure-01")
                assert retried.status_code == 202, retried.text
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    assert c.execute("SELECT count(*) FROM runtime.jobs").fetchone() == (2,)
                    assert c.execute(
                        "SELECT count(*) FROM integration.outbox_events"
                    ).fetchone() == (2,)
            await store.aclose()
            await engine.dispose()

    asyncio.run(scenario())


def test_receipt_fence_rls_null_fk_and_live_revocation(environment):
    env = environment

    async def scenario():
        with connections(env) as (repo, objects, store, engine):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture"
            ) as client:
                base = await create(client, env)
                base_id = UUID(base["id"])
                a = Actor(env["t"], env["w"], env["users"]["owner"])
                m = metadata()
                plan = metadata_plan(m)
                profile = hashlib.sha256(canonical(plan)).hexdigest()
                first = await repo.reserve(
                    a, base_id, None, "fixture-fence-key-001", "0" * 64, m, plan, profile
                )
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    c.execute(
                        "ALTER TABLE knowledge.document_versions DISABLE TRIGGER intake_receipt_guard"
                    )
                    c.execute(
                        "UPDATE knowledge.document_versions SET reservation_until=clock_timestamp()-interval '1 second' WHERE id=%s",
                        (first.version_id,),
                    )
                    c.execute("SET CONSTRAINTS ALL IMMEDIATE")
                    c.execute(
                        "ALTER TABLE knowledge.document_versions ENABLE TRIGGER intake_receipt_guard"
                    )
                second = await repo.reserve(
                    a, base_id, None, "fixture-fence-key-001", "0" * 64, m, plan, profile
                )
                assert second.token != first.token and second.reconcile
                with pytest.raises(KnowledgeError, match="lease_lost"):
                    await repo.finalize(a, first, "text/plain", "unused", "1" * 64, 1, "unused")
                # Real non-bypass application role, direct DB negative controls, all rolled back.
                with psycopg.connect(env["db"]["app_url"]) as c:
                    assert c.execute(
                        "SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user"
                    ).fetchone() == (False, False)
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.document_versions"
                    ).fetchone() == (0,)
                    c.rollback()
                    for updates, error in [
                        (
                            "receipt_phase='unknown',receipt_error_code=NULL",
                            psycopg.errors.CheckViolation,
                        ),
                        ("receipt_phase='accepted'", psycopg.errors.CheckViolation),
                        ("upload_key='changed-key-0000001'", psycopg.errors.CheckViolation),
                    ]:
                        c.execute(
                            "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                            (str(env["t"]), str(env["w"])),
                        )
                        with pytest.raises(error):
                            # Static test allowlist only, no request-controlled SQL.
                            c.execute(
                                "UPDATE knowledge.document_versions SET "
                                + updates
                                + " WHERE id=%s",
                                (first.version_id,),
                            )
                        c.rollback()
                    c.execute(
                        "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                        (str(env["t"]), str(env["other_w"])),
                    )
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.document_versions"
                    ).fetchone() == (0,)
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        c.execute(
                            "INSERT INTO knowledge.bases(tenant_id,workspace_id,slug,name) VALUES(%s,%s,'cross-scope','Denied')",
                            (env["t"], env["w"]),
                        )
                    c.rollback()
                    c.execute(
                        "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                        (str(env["t"]), str(env["w"])),
                    )
                    with pytest.raises(psycopg.errors.ForeignKeyViolation):
                        c.execute(
                            "INSERT INTO knowledge.ingestion_jobs(tenant_id,workspace_id,document_version_id,runtime_job_id) VALUES(%s,%s,%s,%s)",
                            (env["t"], env["w"], first.version_id, uuid4()),
                        )
                    c.rollback()
                original_put = objects.put

                async def revoke_after_object(key, data, content_type):
                    await original_put(key, data, content_type)
                    if "/original/" in key:
                        with psycopg.connect(env["db"]["owner_url"]) as c:
                            c.execute(
                                "DELETE FROM knowledge.base_grants WHERE base_id=%s AND permission='write' AND principal_key=%s",
                                (base_id, str(a.user_id)),
                            )

                prefix = f"/v1/workspaces/{env['w']}/knowledge/bases/{base_id}"
                with patch.object(objects, "put", revoke_after_object):
                    denied = await send(
                        client, env, prefix + "/documents", key="fixture-revoke-key-01"
                    )
                assert denied.status_code == 403, denied.text
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    assert c.execute("SELECT count(*) FROM runtime.jobs").fetchone() == (0,)
                    assert c.execute(
                        "SELECT count(*) FROM integration.outbox_events"
                    ).fetchone() == (0,)
                    assert c.execute(
                        "SELECT count(*) FROM knowledge.document_versions WHERE receipt_phase='accepted'"
                    ).fetchone() == (0,)
            await store.aclose()
            await engine.dispose()

    asyncio.run(scenario())


def test_lost_commit_ack_reads_durable_acceptance_and_grant_cas_last_manager(environment):
    env = environment

    async def scenario():
        with connections(env) as (repo, _objects, store, engine):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture"
            ) as client:
                base = await create(client, env)
                prefix = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}"
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    c.execute(
                        "CREATE FUNCTION knowledge.reject_fixture_reserve() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'fixture reserve fault'; END $$"
                    )
                    c.execute(
                        "CREATE TRIGGER fixture_reserve_fault BEFORE INSERT ON knowledge.document_versions FOR EACH ROW EXECUTE FUNCTION knowledge.reject_fixture_reserve()"
                    )
                unavailable = await send(
                    client, env, prefix + "/documents", key="fixture-reserve-fail-1"
                )
                assert (
                    unavailable.status_code == 503
                    and unavailable.json()["detail"]["code"] == "backend_unavailable"
                )
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    assert c.execute("SELECT count(*) FROM knowledge.documents").fetchone() == (0,)
                    c.execute("DROP TRIGGER fixture_reserve_fault ON knowledge.document_versions")
                original = repo._finalize

                async def lost_commit(*args, **kwargs):
                    await original(*args, **kwargs)
                    raise OperationalError(None, None, RuntimeError("Injected lost commit ACK"))

                with patch.object(repo, "_finalize", lost_commit):
                    response = await send(client, env, prefix + "/documents")
                assert (
                    response.status_code == 202 and response.json()["receipt_phase"] == "accepted"
                ), response.text
                with psycopg.connect(env["db"]["app_url"]) as c:
                    for mutation in (
                        "receipt_phase=NULL",
                        "reservation_token=gen_random_uuid()",
                        "initial_ingestion_job_id=NULL",
                    ):
                        c.execute(
                            "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                            (str(env["t"]), str(env["w"])),
                        )
                        with pytest.raises(psycopg.errors.CheckViolation):
                            c.execute(
                                "UPDATE knowledge.document_versions SET "
                                + mutation
                                + " WHERE id=%s",
                                (UUID(response.json()["document_version_id"]),),
                            )
                        c.rollback()
                    c.execute(
                        "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                        (str(env["t"]), str(env["w"])),
                    )
                    with pytest.raises(psycopg.errors.CheckViolation, match="tombstone retained"):
                        c.execute(
                            "DELETE FROM knowledge.document_versions WHERE id=%s",
                            (UUID(response.json()["document_version_id"]),),
                        )
                    c.rollback()
                    c.execute(
                        "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                        (str(env["t"]), str(env["w"])),
                    )
                    with pytest.raises(psycopg.errors.UniqueViolation):
                        c.execute(
                            """INSERT INTO knowledge.document_versions
                            (tenant_id,workspace_id,id,document_id,base_id,version,object_key,checksum_sha256,
                            upload_key,request_sha256,uploader_id,upload_metadata,admission_plan,profile_sha256,
                            format_profile_id,file_size_bytes,receipt_phase,reservation_token,reservation_until)
                            SELECT tenant_id,workspace_id,gen_random_uuid(),document_id,base_id,99,'fixture-key-collision',checksum_sha256,
                            upload_key,request_sha256,uploader_id,upload_metadata,admission_plan,profile_sha256,
                            format_profile_id,file_size_bytes,'reserved',gen_random_uuid(),now()+interval '15 minutes'
                            FROM knowledge.document_versions WHERE id=%s""",
                            (UUID(response.json()["document_version_id"]),),
                        )
                    c.rollback()
                grants = await client.get(prefix + "/grants", headers=headers(env))
                assert grants.headers["etag"] == '"r1"'
                manager = next(g for g in grants.json()["items"] if g["permission"] == "manage")
                assert (
                    await client.delete(
                        prefix + "/grants/" + manager["id"],
                        headers={**headers(env), "If-Match": '"r1"'},
                    )
                ).status_code == 403
                assert (
                    await client.patch(
                        prefix,
                        headers=headers(env),
                        json={"name": "New", "visibility": "restricted"},
                    )
                ).status_code == 428
                assert (
                    await client.patch(
                        prefix,
                        headers={**headers(env), "If-Match": '"r9"'},
                        json={"name": "New", "visibility": "restricted"},
                    )
                ).status_code == 412
                grant = {
                    "principal_kind": "user",
                    "principal_key": str(env["users"]["reader"]),
                    "permission": "read",
                }
                added = await client.put(
                    prefix + "/grants", headers={**headers(env), "If-Match": '"r1"'}, json=grant
                )
                assert added.status_code == 201
                replay = await client.put(
                    prefix + "/grants", headers={**headers(env), "If-Match": '"r2"'}, json=grant
                )
                assert (
                    replay.status_code == 200
                    and replay.json() == added.json()
                    and replay.headers["etag"] == '"r2"'
                )
                changed = await client.patch(
                    prefix,
                    headers={**headers(env), "If-Match": '"r2"'},
                    json={"name": "New", "visibility": "workspace"},
                )
                assert changed.status_code == 200 and changed.headers["etag"] == '"r3"'
                visible = await client.get(prefix, headers=headers(env, "outsider"))
                assert visible.json()["effective_actions"] == ["read"]
                with psycopg.connect(env["db"]["owner_url"]) as c:
                    assert c.execute("SELECT count(*) FROM runtime.jobs").fetchone() == (1,)
                    assert c.execute(
                        "SELECT count(*) FROM integration.outbox_events"
                    ).fetchone() == (1,)
            await store.aclose()
            await engine.dispose()

    asyncio.run(scenario())


def test_all_admitted_formats_are_queued_and_storage_outage_is_unknown(environment):
    env = environment

    async def scenario():
        with connections(env) as (_repo, objects, store, engine):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture"
            ) as client:
                base = await create(client, env)
                bp = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}"
                from control_api.modules.knowledge.dto.validation import MIMES

                for index, ext in enumerate((".txt", ".md", ".pdf", ".docx", ".pptx")):
                    data = (
                        b"Unicode fixture: \xe1\xbb\x87\n"
                        if ext in (".txt", ".md")
                        else b"%PDF-1.7\n%%EOF\n"
                    )
                    if ext in (".docx", ".pptx"):
                        buffer = io.BytesIO()
                        with zipfile.ZipFile(buffer, "w") as z:
                            for name in (
                                "[Content_Types].xml",
                                "_rels/.rels",
                                "word/document.xml" if ext == ".docx" else "ppt/presentation.xml",
                            ):
                                z.writestr(name, b"<fixture/>")
                        data = buffer.getvalue()
                    response = await send(
                        client,
                        env,
                        bp + "/documents",
                        data,
                        key=f"fixture-format-key-{index}",
                        meta=metadata(data, "file" + ext, MIMES[ext][0]),
                    )
                    assert response.status_code == 202, response.text
                    job = await client.get(
                        f"/v1/workspaces/{env['w']}/knowledge/ingestion-jobs/"
                        + response.json()["ingestion_job_id"],
                        headers=headers(env),
                    )
                    assert job.json()["status"] == "queued" and job.json()["attempt"] == 0
                    with psycopg.connect(env["db"]["owner_url"]) as c:
                        key = c.execute(
                            "SELECT object_key FROM knowledge.document_versions WHERE id=%s",
                            (UUID(response.json()["document_version_id"]),),
                        ).fetchone()[0]
                    assert (
                        await objects.get(key, hashlib.sha256(data).hexdigest(), len(data)) == data
                    )
                # A real owned service outage, with recovery in finally even on assertion failure.
                resource = env["minio"][0]
                docker("stop", resource["container_id"])
                try:
                    outage = await send(client, env, bp + "/documents", key="fixture-outage-key-01")
                    assert outage.status_code == 503, outage.text
                    lookup = await client.get(
                        bp + "/upload-receipt",
                        headers={**headers(env), "Idempotency-Key": "fixture-outage-key-01"},
                    )
                    assert (
                        lookup.json()["receipt_phase"] == "unknown"
                        and lookup.json()["ingestion_job_id"] is None
                    )
                    with psycopg.connect(env["db"]["owner_url"]) as c:
                        assert c.execute("SELECT count(*) FROM runtime.jobs").fetchone() == (5,)
                        assert c.execute(
                            "SELECT count(*) FROM integration.outbox_events"
                        ).fetchone() == (5,)
                finally:
                    docker("start", resource["container_id"])
                    endpoint(resource, "/minio/health/ready")
            await store.aclose()
            await engine.dispose()

    asyncio.run(scenario())
