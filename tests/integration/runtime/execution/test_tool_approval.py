"""10-B approval lifecycle on owned Docker PostgreSQL, Redis and S3 fixtures."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
import redis
from agent_contracts.tool_identity import invocation_identity
from agent_runtime.application.execution.grant import ExecutionGrant, encrypt_execution_grant
from agent_runtime.application.execution.tool_approval import (
    park_tool_approval,
    sweep_approval_waits,
)
from agent_runtime.persistence.checkpoint_crypto import CheckpointKeyring
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver
from agent_runtime.persistence.execution_repository import ExecutionRepository
from agent_runtime.persistence.run_lifecycle_repository import RunLifecycleRepository
from control_api.modules.approvals import lifecycle, router
from control_api.modules.approvals.permissions import can_review_approval
from control_api.modules.identity.repositories.session_repository import RedisRevocationStore
from control_api.modules.identity.services.session_service import session_manager
from fastapi import FastAPI, Request
from jsonschema import Draft202012Validator
from platform_common.approval_intent import PURPOSE, ApprovalIntent, ApprovalIntentReader
from platform_common.approval_lifecycle import required_approver
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.execution import LeaseIdentity
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.principal import AuthenticatedPrincipal
from platform_common.rls import set_rls_context
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from psycopg import sql
from psycopg.types.json import Jsonb
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_postgres_fixture import docker

from tests.contract.agents.test_tool_contract import VECTORS
from tests.integration.runtime.execution.test_admission import (
    RUNTIME_JWT_ISSUER,
    TEST_BUCKET,
    _seed_admission_fixture,
    _to_async_pg_url_obj,
    owned_minio_cluster,
    owned_redis_cluster,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="module")
def approval_backends():
    with owned_minio_cluster() as storage, owned_redis_cluster() as sessions:
        docker("exec", storage["container_id"], "mc", "version", "enable", f"fixture/{TEST_BUCKET}")
        yield storage, sessions


def _seed(owner, redis_url, *, elapsed_seconds=1, execution_key=None, queued=False):
    fx = _seed_admission_fixture(owner, redis_url)
    tenant, workspace, initiator = (UUID(fx[k]) for k in ("t_a", "w_a1", "dev_a"))
    run, job, lease, tool, version, connection, grant_id, agent, session = (uuid4() for _ in range(9))
    spec = {**VECTORS["toolSpec"], "executionConfig": {
        **VECTORS["toolSpec"]["executionConfig"], "connectionId": str(connection),
    }}
    target = {**VECTORS["target"], "connectionId": str(connection), "environment": "test"}
    arguments = {"itemCode": "DEMO-01", "quantity": 2}
    hashes = invocation_identity(spec, target, {
        "tenantId": str(tenant), "workspaceId": str(workspace), "userId": str(initiator),
        "grantId": str(grant_id), "runId": str(run), "stepKey": "tool", "agentVersionId": str(agent),
        "toolVersionId": str(version), "risk": "write", "usageMode": "allowed",
        "policyRevision": 1, "arguments": arguments,
    }, "operator")
    now = datetime.now(UTC)
    started = now - timedelta(seconds=elapsed_seconds)
    grant = ExecutionGrant(
        issuer="https://issuer.invalid", subject="fixture-creator", user_id=str(initiator),
        tenant_id=str(tenant), workspace_id=str(workspace), run_id=str(run),
        parent_session_id=str(session), parent_rotation_version=1,
        original_scopes=("run:start", "tool:invoke") + (("run:read",) if execution_key is not None else ()),
        granted_at=now.isoformat(),
        authority_expires_at=(now + timedelta(hours=2)).isoformat(),
        tool_pins=((str(version), str(grant_id), "developer", hashes["toolDigest"]),),
    )
    ciphertext, key_id, expires = encrypt_execution_grant(grant, execution_key or os.urandom(32))
    with psycopg.connect(owner) as db:
        db.execute("""
            INSERT INTO integration.connections (tenant_id,workspace_id,id,name,kind,config)
            VALUES (%s,%s,%s,'approval-synthetic','http',%s)
        """, (tenant, workspace, connection, Jsonb({
            k: v for k, v in target.items() if k not in ("connectionId", "method", "path")
        })))
        db.execute("""
            INSERT INTO catalog.tools (tenant_id,workspace_id,id,tool_key,display_name,kind)
            VALUES (%s,%s,%s,'create_test_draft','Fixture draft','http')
        """, (tenant, workspace, tool))
        db.execute("""
            INSERT INTO catalog.tool_versions (
                tenant_id,workspace_id,id,tool_id,version,input_schema,output_schema,execution_config,risk,sha256)
            VALUES (%s,%s,%s,%s,1,%s,%s,%s,'write',%s)
        """, (tenant, workspace, version, tool, Jsonb(spec["inputSchema"]), Jsonb(spec["outputSchema"]),
              Jsonb({"schemaVersion": "2.0", "executionConfig": spec["executionConfig"], "target": target,
                     "targetDigest": hashes["targetDigest"]}), hashes["toolDigest"]))
        db.execute("""
            INSERT INTO catalog.tool_grants (
                tenant_id,workspace_id,id,tool_id,principal_kind,principal_key,allowed_operation)
            VALUES (%s,%s,%s,%s,'role','developer','invoke')
        """, (tenant, workspace, grant_id, tool))
        db.execute("""
            INSERT INTO catalog.agent_versions (
                tenant_id,workspace_id,id,agent_id,version,schema_version,frozen_spec,
                bundle_sha256,bundle_manifest,model_config_id,published_by)
            SELECT tenant_id,workspace_id,%s,agent_id,31,schema_version,frozen_spec,bundle_sha256,
                   bundle_manifest,model_config_id,published_by
            FROM catalog.agent_versions WHERE id=%s
        """, (agent, fx["av_ok"]))
        db.execute("""
            INSERT INTO catalog.agent_tool_bindings (
                tenant_id,workspace_id,agent_version_id,tool_version_id,usage_mode)
            VALUES (%s,%s,%s,%s,'allowed')
        """, (tenant, workspace, agent, version))
        db.execute("UPDATE catalog.agent_versions SET bindings_sealed_at=now() WHERE id=%s", (agent,))
        db.execute("""
            UPDATE iam.memberships SET role='operator'
            WHERE workspace_id=%s AND user_id IN (%s,%s)
        """, (workspace, fx["other_dev_a"], fx["viewer_a"]))
        db.execute("""
            INSERT INTO runtime.runs (
                tenant_id,workspace_id,id,agent_version_id,initiated_by,status,started_at,
                execution_deadline_at,execution_authority_ciphertext,execution_authority_key_id,
                authority_expires_at,tool_profile_revision,active_budget_seconds)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (tenant, workspace, run, agent, initiator, "queued" if queued else "running",
              None if queued else started, None if queued else started + timedelta(seconds=3780),
              ciphertext, key_id, expires, None if queued else "tool_action_v1", None if queued else 180))
        db.execute("""
            INSERT INTO runtime.jobs(tenant_id,workspace_id,id,run_id,job_type,status,leased_until,
                leased_by,lease_token,attempt,max_attempts)
            VALUES (%s,%s,%s,%s,'run',%s,CASE WHEN %s THEN NULL ELSE clock_timestamp()+interval '90 sec' END,
                    %s,%s,%s,3)
        """, (tenant, workspace, job, run, "queued" if queued else "leased", queued,
              None if queued else "fixture", None if queued else lease, 2 if queued else 3))
    with redis.Redis.from_url(redis_url) as client:
        epoch = int(now.timestamp())
        client.set(f"auth:session:{session}", json.dumps({
            "session_id": str(session), "user_id": str(initiator), "rotation_version": 1,
            "issuer": grant.issuer, "subject": grant.subject, "created_at": epoch - 1800,
            "idle_expires_at": epoch + 1800, "absolute_expires_at": epoch + 7200,
        }), ex=7200)
    intent = ApprovalIntent(
        initiator_id=initiator, initiator_role="developer", grant_id=grant_id, tool_version_id=version,
        tool_digest=hashes["toolDigest"], target_digest=hashes["targetDigest"],
        target_alias="synthetic-draft-v1", risk="write", required_role="operator", usage_mode="allowed",
        policy_revision=1, arguments=arguments, request_hash=hashes["requestHash"],
        action_hash=hashes["actionHash"], parent_session_id=session, parent_rotation_version=1,
        issuer=grant.issuer, subject=grant.subject,
    )
    return fx, lease, run, job, grant, intent


def _intent_store(storage, tmp_path, tenant, workspace, run, intent):
    policy = tmp_path / "read-approval.json"
    policy.write_text(json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow", "Action": ["s3:GetObjectVersion"],
            "Resource": [
                f"arn:aws:s3:::{TEST_BUCKET}/approval-intents/v1/{tenant}/{workspace}/{run}/{intent.request_hash}"
            ],
        }],
    }), encoding="utf-8")
    cid = storage["container_id"]
    name, secret = "read" + uuid4().hex[:18], secrets.token_hex(24)
    remote_policy = f"/tmp/{name}.json"
    docker("cp", str(policy), f"{cid}:{remote_policy}")
    docker("exec", cid, "mc", "admin", "user", "add", "fixture", name, secret)
    docker("exec", cid, "mc", "admin", "policy", "create", "fixture", name, remote_policy)
    docker("exec", cid, "mc", "admin", "policy", "attach", "fixture", name, "--user", name)
    return S3SigV4ObjectStore(
        endpoint=storage["url"], access_key=name, secret_key=secret, bucket=TEST_BUCKET
    ), name, secret


@pytest.mark.parametrize("risk,usage,role", [
    ("read", "allowed", None), ("read", "requires_approval", "operator"),
    ("write", "allowed", "operator"), ("high_impact", "allowed", "owner"),
])
def test_b01_policy(risk, usage, role):
    assert required_approver(risk, usage) == role


CRASH_PHASES = ("before_checkpoint", "after_checkpoint", "before_wait_commit", "after_wait_commit")
FAULTS = {
    "request": ("runtime", "approval_requests", "UPDATE"),
    "decision": ("runtime", "approval_decisions", "INSERT"),
    "audit": ("governance", "audit_events", "INSERT"),
    "event": ("runtime", "run_events", "INSERT"),
    "outbox": ("integration", "outbox_events", "INSERT"),
    "job": ("runtime", "jobs", "UPDATE"),
    "commit": ("runtime", "jobs", "UPDATE"),
}


@contextmanager
def _decision_fault(owner, tenant, stage):
    schema, table, verb = FAULTS[stage]
    fixture_name = "fixture_approval_fault_" + uuid4().hex[:12]
    name = sql.Identifier(fixture_name)
    target = sql.Identifier(schema, table)
    function = sql.Identifier("public", fixture_name)
    with psycopg.connect(owner) as db:
        db.execute(sql.SQL("""
            CREATE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql AS $body$
            BEGIN
                IF NEW.tenant_id = {}::uuid THEN
                    RAISE EXCEPTION 'fixture decision write failure';
                END IF;
                RETURN NEW;
            END;
            $body$
        """).format(function, sql.Literal(str(tenant))))
        db.execute(sql.SQL(
            "CREATE {}TRIGGER {} AFTER {} ON {} {} FOR EACH ROW EXECUTE FUNCTION {}()"
        ).format(
            sql.SQL("CONSTRAINT " if stage == "commit" else ""), name, sql.SQL(verb), target,
            sql.SQL("DEFERRABLE INITIALLY DEFERRED" if stage == "commit" else ""), function,
        ))
    try:
        yield
    finally:
        with psycopg.connect(owner) as db:
            db.execute(sql.SQL("DROP TRIGGER {} ON {}").format(name, target))
            db.execute(sql.SQL("DROP FUNCTION {}()").format(function))


def _run_state(owner, run):
    with psycopg.connect(owner) as db:
        return db.execute("""
            SELECT r.status,j.status,j.attempt,j.approval_attempt_base,j.lease_token,
                   a.checkpoint_head_id=r.active_checkpoint_id,
                   (SELECT count(*) FROM runtime.approval_decisions d WHERE d.approval_request_id=a.id),
                   (SELECT count(*) FROM runtime.run_events e WHERE e.run_id=r.id),
                   (SELECT count(*) FROM integration.outbox_events o WHERE o.aggregate_id=r.id)
            FROM runtime.runs r JOIN runtime.jobs j ON j.run_id=r.id
            LEFT JOIN runtime.approval_requests a ON a.run_id=r.id WHERE r.id=%s
        """, (run,)).fetchone()


@pytest.mark.parametrize("risk,role,actor,same,allowed", [
    ("write", "operator", "operator", False, True), ("write", "operator", "owner", False, False),
    ("write", "operator", "admin", False, False), ("write", "operator", "operator", True, False),
    ("high_impact", "owner", "owner", False, True), ("high_impact", "owner", "operator", False, False),
    ("high_impact", "owner", "admin", False, False), ("high_impact", "owner", "owner", True, False),
])
def test_b04_exact_role(risk, role, actor, same, allowed):
    principal = AuthenticatedPrincipal(
        user_id="actor", workspace_id="fixture", tenant_id="fixture", roles=[actor],
        permissions=["approval:*"],
    )
    assert can_review_approval(principal, initiator_id="actor" if same else "creator",
                               risk=risk, required_role=role, permission="approval:decide") is allowed
    assert not can_review_approval(principal.model_copy(update={"is_service_account": True}),
                                  initiator_id="creator", risk=risk, required_role=role,
                                  permission="approval:decide")


@pytest.mark.anyio
@pytest.mark.parametrize("action", [
    "APPROVED", "REJECTED", "parent_idle", "stale_grant", "stale_target", "stale_role",
    "lost_ack", "expiry_exact", "expiry_after_lock", "near_deadline", "approved_unclaimed",
    "approved_parent_idle", "approver_revoked", "pre_park_budget",
    "denial_audit", "approved_leased", "parent_page_two",
    "approve_cancel", "reject_cancel", *CRASH_PHASES, *(f"fault_{stage}" for stage in FAULTS),
])
async def test_park_preview_decide_or_expire(migrated_database, approval_backends, monkeypatch, tmp_path, action):
    storage, redis_fixture = approval_backends
    owner, app_url = (migrated_database[k] for k in ("owner_url", "app_url"))
    fx, token, run, job, grant, intent = _seed(
        owner, redis_fixture["url"], elapsed_seconds=181 if action == "pre_park_budget" else 1,
    )
    tenant, workspace = UUID(grant.tenant_id), UUID(grant.workspace_id)
    engine = create_async_engine(_to_async_pg_url_obj(app_url))
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def scoped(t, w, u=None):
        async with factory() as session, session.begin():
            await set_rls_context(session, tenant_id=t, workspace_id=w, user_id=u)
            yield session

    store = S3SigV4ObjectStore(endpoint=storage["url"], access_key=storage["app_user"],
                              secret_key=storage["app_secret"], bucket=TEST_BUCKET)
    read_store = None
    parents = RedisIngestSessionAuthority(redis_fixture["url"])
    key = os.urandom(32)
    writer_keys = ScopedRuntimeKeyResolver({("agent-runtime", tenant, workspace, PURPOSE, "fixture"): key})
    reader_keys = ScopedRuntimeKeyResolver({("control-api", tenant, workspace, PURPOSE, "fixture"): key})
    outbox = PostgresOutboxEventBus(factory)
    try:
        if action == "pre_park_budget":
            with psycopg.connect(owner) as db:
                db.execute("""
                    UPDATE runtime.jobs SET status='queued',lease_token=NULL,leased_by=NULL,leased_until=NULL
                    WHERE id=%s
                """, (job,))
            async with scoped(str(tenant), str(workspace)) as db:
                assert await ExecutionRepository().claim_next_job(
                    db, tenant_id=str(tenant), workspace_id=str(workspace), worker_id="after-budget",
                    lease_token=str(uuid4()),
                ) is None
            return
        checkpoint_key = os.urandom(32)
        bound_lease = LeaseIdentity(grant.tenant_id, grant.workspace_id, str(job), str(run), "fixture", 3, str(token))
        if action in CRASH_PHASES:
            process_file = tmp_path / "approval-process.json"
            process_file.write_text(json.dumps({
                "grant": grant.to_dict(), "intent": intent.model_dump(mode="json"), "lease": asdict(bound_lease),
                "async_database_url": _to_async_pg_url_obj(app_url).render_as_string(hide_password=False),
                "redis_url": redis_fixture["url"], "s3_url": storage["url"], "s3_bucket": TEST_BUCKET,
                "s3_user": storage["app_user"], "s3_key": storage["app_secret"],
                "intent_key": key.hex(), "checkpoint_key": checkpoint_key.hex(),
            }), encoding="utf-8")
            root = Path(__file__).resolve().parents[4]
            env = {**os.environ, "PYTHONPATH": os.pathsep.join(str(root / folder) for folder in (
                ".", "apps/agent-runtime/src", "libs/python/agent-contracts/src", "libs/python/platform-common/src",
            ))}
            helper = Path(__file__).with_name("tool_approval_process.py")
            try:
                crashed = await asyncio.to_thread(
                    subprocess.run, [sys.executable, "-B", str(helper), str(process_file), action],
                    cwd=root, env=env, capture_output=True, text=True, timeout=45,
                )
                assert crashed.returncode == 23, crashed.stderr
                state = _run_state(owner, run)
                if action == "after_wait_commit":
                    assert state[:6] == ("waiting_approval", "queued", 3, 3, None, True)
                else:
                    assert state[:6] == ("running", "leased", 3, None, token, None)
                    with psycopg.connect(owner) as db:
                        assert db.execute("SELECT active_checkpoint_id IS NOT NULL FROM runtime.runs WHERE id=%s", (run,)).fetchone() == (
                            action != "before_checkpoint",
                        )
                    restarted = await asyncio.to_thread(
                        subprocess.run, [sys.executable, "-B", str(helper), str(process_file), "restart"],
                        cwd=root, env=env, capture_output=True, text=True, timeout=45,
                    )
                    assert restarted.returncode == 0, restarted.stderr
                with psycopg.connect(owner) as db:
                    assert len(db.execute("SELECT id FROM runtime.approval_requests WHERE run_id=%s", (run,)).fetchall()) == 1
                assert _run_state(owner, run)[:6] == ("waiting_approval", "queued", 3, 3, None, True)
                return
            finally:
                process_file.unlink(missing_ok=True)

        saver = PostgresCheckpointSaver(session_factory=scoped, keyring=CheckpointKeyring(checkpoint_key))
        approval = await park_tool_approval(
            sessions=scoped, outbox=outbox, saver=saver, store=store, keys=writer_keys, key_id="fixture",
            sessions_authority=parents, lease=bound_lease, grant=grant, intent=intent,
        )
        assert _run_state(owner, run) == ("waiting_approval", "queued", 3, 3, None, True, 0, 1, 1)

        read_store, name, secret = _intent_store(storage, tmp_path, tenant, workspace, run, intent)
        reader = ApprovalIntentReader(read_store, reader_keys, "control-api")
        app = FastAPI()
        app.include_router(router.router)
        app.state.tool_approval_access = lifecycle.ApprovalAccess(reader, parents)
        monkeypatch.setattr(lifecycle, "AsyncSessionLocal", factory)
        monkeypatch.setattr(lifecycle, "scoped_session", scoped)
        monkeypatch.setattr(router, "scoped_session", scoped)

        async def fixture_actor(request: Request):
            # This harness supplies current identity. DB RBAC is still rechecked by the decision.
            selector = request.headers.get("x-test-actor", "other_dev_a")
            foreign = selector == "user_b"
            return AuthenticatedPrincipal(
                user_id=fx[selector], workspace_id=fx["w_b1"] if foreign else str(workspace),
                tenant_id=fx["t_b"] if foreign else str(tenant),
                roles=["developer" if selector == "dev_a" else "operator"],
                permissions=["approval:read"] if request.headers.get("x-test-read-only") else
                            ["approval:read", "approval:decide"],
            )

        headers = {}
        if action == "approver_revoked":
            monkeypatch.setattr(router, "AsyncSessionLocal", factory)
            monkeypatch.setattr(session_manager, "denylist", RedisRevocationStore(redis_fixture["url"]))
            approver = fx["other_dev_a"]
            approver_session, approver_token = session_manager.create_session(
                user_id=approver, issuer=RUNTIME_JWT_ISSUER, subject=f"other-{approver[:8]}",
            )
            headers["Authorization"] = f"Bearer {approver_token}"
        else:
            app.dependency_overrides[router._actor] = fixture_actor

            def fixture_recheck():
                async def recheck():
                    return None
                return recheck

            app.dependency_overrides[router._decision_recheck] = fixture_recheck
        path = f"/v1/workspaces/{workspace}/approvals/{approval}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture", headers=headers,
        ) as http:
            preview = await http.get(path)
            assert preview.status_code == 200, preview.text
            assert preview.json()["arguments"] == intent.arguments
            assert preview.json()["target_alias"] == "synthetic-draft-v1"
            if action != "approver_revoked":
                assert (await http.get(path, headers={"x-test-actor": "dev_a"})).status_code == 404
                assert (await http.get(
                    f"/v1/workspaces/{fx['w_b1']}/approvals/{approval}", headers={"x-test-actor": "user_b"},
                )).status_code == 404
            decision = {"decision": "APPROVED", "expected_action_hash": intent.action_hash, "expected_revision": 1}
            endpoint = path + "/decision"

            async def denial_rows():
                async with scoped(str(tenant), str(workspace), fx["other_dev_a"]) as db:
                    return (await db.execute(text("""
                        SELECT actor_subject, outcome, details_redacted, reason_code
                        FROM governance.audit_events WHERE tenant_id=:t AND workspace_id=:w
                          AND action='approval.decision_denied' AND resource_type='approval_request'
                          AND resource_id=:approval
                    """), {"t": tenant, "w": workspace, "approval": str(approval)})).all()

            if action == "denial_audit":
                for headers, expected in [({"x-test-actor": "dev_a"}, 404), ({"x-test-read-only": "1"}, 403)]:
                    response = await http.post(endpoint, json=decision, headers=headers)
                    assert response.status_code == expected and intent.action_hash not in response.text
                rows = await denial_rows()
                assert sorted(row[0] for row in rows) == sorted([fx["dev_a"], fx["other_dev_a"]])
                assert all(tuple(row[1:]) == ("denied", {}, None) for row in rows)
                assert _run_state(owner, run)[6:] == (0, 1, 1)
                return
            if action == "parent_page_two":
                # 50 earlier rows have unreadable intents. Their verifier outage
                # must neither close them nor hide the revoked real parent on page two.
                with psycopg.connect(owner) as db:
                    db.execute("""
                        WITH copies AS (
                            INSERT INTO runtime.runs (
                                tenant_id,workspace_id,id,agent_version_id,initiated_by,status,started_at,
                                execution_deadline_at,tool_profile_revision,active_budget_seconds,approval_wait_started_at)
                            SELECT tenant_id,workspace_id,gen_random_uuid(),agent_version_id,initiated_by,status,
                                   started_at,execution_deadline_at,tool_profile_revision,active_budget_seconds,
                                   approval_wait_started_at
                            FROM runtime.runs CROSS JOIN generate_series(1,50) WHERE id=%s
                            RETURNING id,tenant_id,workspace_id
                        ), jobs AS (
                            INSERT INTO runtime.jobs (
                                tenant_id,workspace_id,run_id,job_type,status,attempt,max_attempts,approval_attempt_base)
                            SELECT tenant_id,workspace_id,id,'run','queued',1,3,1 FROM copies
                        ), steps AS (
                            INSERT INTO runtime.run_steps (tenant_id,workspace_id,run_id,step_key,attempt,status,started_at)
                            SELECT tenant_id,workspace_id,id,'tool',1,'waiting',now() FROM copies
                        )
                        INSERT INTO runtime.approval_requests (
                            tenant_id,workspace_id,id,run_id,step_key,action_hash,approver_role,expires_at,created_at,
                            tool_version_id,request_hash,intent_ref,intent_sha256,checkpoint_head_id,
                            checkpoint_revision,policy_revision)
                        SELECT a.tenant_id,a.workspace_id,lpad(to_hex(row_number() OVER ()),32,'0')::uuid,
                               copies.id,a.step_key,a.action_hash,a.approver_role,a.expires_at-interval '1 second',
                               a.created_at,a.tool_version_id,a.request_hash,a.intent_ref,a.intent_sha256,
                               a.checkpoint_head_id,a.checkpoint_revision,a.policy_revision
                        FROM runtime.approval_requests a CROSS JOIN copies WHERE a.id=%s
                    """, (run, approval))
                with redis.Redis.from_url(redis_fixture["url"]) as client:
                    client.delete(f"auth:session:{intent.parent_session_id}")
                visited = []
                real_read = reader.read

                async def gated_read(t, w, candidate, *args):
                    visited.append(candidate)
                    if candidate != run:
                        raise LookupError("Fixture intent unavailable")
                    return await real_read(t, w, candidate, *args)

                monkeypatch.setattr(reader, "read", gated_read)
                assert await sweep_approval_waits(scoped, outbox, tenant, workspace, reader=reader, parents=parents) == 1
                assert len(set(visited)) == len(visited) == 51 and visited[-1] == run
                async with scoped(str(tenant), str(workspace)) as db:
                    assert (await db.execute(text("""
                        SELECT count(*) FROM runtime.approval_requests
                        WHERE tenant_id=:t AND workspace_id=:w AND status='pending'
                    """), {"t": tenant, "w": workspace})).scalar_one() == 50
                assert _run_state(owner, run)[:2] == ("failed", "dead")
                return
            if action == "approver_revoked":
                load_intent = lifecycle.load_intent
                revoked_during_decision = False

                async def revoke_after_read(*args):
                    nonlocal revoked_during_decision
                    verified = await load_intent(*args)
                    session_manager.revoke_session(approver_session)
                    revoked_during_decision = True
                    return verified

                monkeypatch.setattr(lifecycle, "load_intent", revoke_after_read)
                rejected = await http.post(endpoint, json=decision)
                assert revoked_during_decision
                assert rejected.status_code == 401, rejected.text
                assert [tuple(row) for row in await denial_rows()] == [(approver, "denied", {}, None)]
                assert _run_state(owner, run)[6:] == (0, 1, 1)
                return
            if action == "parent_idle":
                with redis.Redis.from_url(redis_fixture["url"]) as client:
                    key_name = f"auth:session:{intent.parent_session_id}"
                    state = json.loads(client.get(key_name))
                    state["idle_expires_at"] = int(datetime.now(UTC).timestamp()) - 1
                    client.set(key_name, json.dumps(state), ex=5000)
                from agent_runtime import execution_api
                from agent_runtime.settings import RuntimeSettings
                from platform_common.approval_test_reader import ApprovalTestReaderSettings

                monkeypatch.setattr(execution_api, "get_settings", lambda: RuntimeSettings(
                    environment="test", redis_url=redis_fixture["url"],
                    tool_approval_test_reader=ApprovalTestReaderSettings(
                        tenant_id=tenant, workspace_id=workspace, key_id="fixture",
                        intent_key_hex=key.hex(), endpoint=storage["url"], bucket=TEST_BUCKET,
                        access_key=name, secret_key=secret,
                    ),
                ))
                assert await execution_api.reclaim_run_leases(
                    str(tenant), str(workspace), _to_async_pg_url_obj(app_url).render_as_string(hide_password=False)
                ) == 1
            elif action.startswith("fault_"):
                initial = _run_state(owner, run)
                with _decision_fault(owner, tenant, action.removeprefix("fault_")):
                    failed = await http.post(endpoint, json=decision)
                    assert failed.status_code == 503, failed.text
                    assert _run_state(owner, run) == initial
                    with psycopg.connect(owner) as db:
                        assert db.execute("SELECT status,revision FROM runtime.approval_requests WHERE id=%s", (approval,)).fetchone() == ("pending", 1)
                        assert db.execute("""
                            SELECT count(*) FROM governance.audit_events
                            WHERE resource_id=%s AND action='approval.decided'
                        """, (str(approval),)).fetchone() == (0,)
                recovered = await http.post(endpoint, json=decision)
                assert recovered.status_code == 200, recovered.text
            elif action.startswith("stale_"):
                denied = (fx["other_dev_a"], "denied", {}, None)
                assert (await http.post(endpoint, json={**decision, "expected_action_hash": "0" * 64})).status_code == 409
                assert [tuple(row) for row in await denial_rows()] == [denied]
                with psycopg.connect(owner) as db:
                    if action == "stale_grant":
                        row = db.execute("""
                            DELETE FROM catalog.tool_grants WHERE id=%s RETURNING tool_id
                        """, (intent.grant_id,)).fetchone()
                        db.execute("""
                            INSERT INTO catalog.tool_grants (tenant_id,workspace_id,tool_id,principal_kind,
                                principal_key,allowed_operation) VALUES (%s,%s,%s,'role','developer','invoke')
                        """, (tenant, workspace, row[0]))
                    elif action == "stale_target":
                        db.execute("UPDATE integration.connections SET status='disabled' WHERE tenant_id=%s AND workspace_id=%s",
                                   (tenant, workspace))
                    else:
                        db.execute("UPDATE iam.memberships SET role='developer' WHERE workspace_id=%s AND user_id=%s",
                                   (workspace, fx["other_dev_a"]))
                failed = await http.post(endpoint, json=decision)
                assert failed.status_code == (404 if action == "stale_role" else 409), failed.text
                assert [tuple(row) for row in await denial_rows()] == [denied, denied]
                assert _run_state(owner, run)[6:] == (0, 1, 1)
                return
            elif action in ("expiry_exact", "expiry_after_lock", "near_deadline", "approved_unclaimed", "approved_parent_idle", "approved_leased"):
                with psycopg.connect(owner) as db:
                    deadline = db.execute("SELECT expires_at FROM runtime.approval_requests WHERE id=%s", (approval,)).fetchone()[0]

                async def exact_deadline(session):
                    assert await lifecycle_db_clock(session) < deadline
                    return deadline

                lifecycle_db_clock = lifecycle.clock
                if action == "near_deadline":
                    with redis.Redis.from_url(redis_fixture["url"]) as client:
                        key_name = f"auth:session:{intent.parent_session_id}"
                        state = json.loads(client.get(key_name))
                        state["idle_expires_at"] = int(deadline.timestamp()) + 120
                        client.set(key_name, json.dumps(state), ex=7200)

                    async def before_deadline(session):
                        assert await lifecycle_db_clock(session) < deadline
                        return deadline - timedelta(microseconds=1)

                    monkeypatch.setattr(lifecycle, "clock", before_deadline)
                    approved = await http.post(endpoint, json=decision)
                    assert approved.status_code == 200, approved.text
                    assert _run_state(owner, run)[:2] == ("waiting_approval", "queued")
                elif action == "expiry_exact":
                    monkeypatch.setattr(lifecycle, "clock", exact_deadline)
                    decision_response = await http.post(endpoint, json=decision)
                    assert decision_response.status_code == 410, decision_response.text
                elif action == "expiry_after_lock":
                    reached = asyncio.Event()
                    original_lock = lifecycle.lock_approval

                    async def observed_lock(*args):
                        reached.set()
                        return await original_lock(*args)

                    async def later_deadline(session):
                        assert await lifecycle_db_clock(session) < deadline
                        return deadline + timedelta(microseconds=1)

                    monkeypatch.setattr(lifecycle, "lock_approval", observed_lock)
                    monkeypatch.setattr(lifecycle, "clock", later_deadline)
                    with psycopg.connect(owner) as blocker:
                        blocker.execute("SELECT id FROM runtime.approval_requests WHERE id=%s FOR UPDATE", (approval,))
                        pending = asyncio.create_task(http.post(endpoint, json=decision))
                        await asyncio.wait_for(reached.wait(), timeout=8)
                        await asyncio.sleep(0.1)
                        assert not pending.done()
                        blocker.commit()
                    decision_response = await asyncio.wait_for(pending, timeout=8)
                    assert decision_response.status_code == 410, decision_response.text
                else:
                    from agent_runtime.application.execution import tool_approval

                    approved = await http.post(endpoint, json=decision)
                    assert approved.status_code == 200, approved.text
                    if action == "approved_leased":
                        async with scoped(str(tenant), str(workspace)) as db:
                            claimed = await ExecutionRepository().claim_next_job(
                                db, tenant_id=str(tenant), workspace_id=str(workspace), worker_id="pre-cas",
                                lease_token=str(uuid4()), tool_resume_only=True,
                            )
                            assert claimed and claimed.attempt == 4
                    if action == "approved_parent_idle":
                        with redis.Redis.from_url(redis_fixture["url"]) as client:
                            key_name = f"auth:session:{intent.parent_session_id}"
                            state = json.loads(client.get(key_name))
                            state["idle_expires_at"] = int(datetime.now(UTC).timestamp()) - 1
                            client.set(key_name, json.dumps(state), ex=5000)
                    else:
                        async def active_cutoff(session):
                            assert await lifecycle_db_clock(session) < deadline
                            return deadline - timedelta(minutes=45)
                        monkeypatch.setattr(tool_approval, "clock", active_cutoff)
                    assert await sweep_approval_waits(
                        scoped, outbox, tenant, workspace, reader=reader, parents=parents,
                    ) == 1
                    with psycopg.connect(owner) as db:
                        assert db.execute("""
                            SELECT status FROM runtime.approval_requests WHERE id=%s
                        """, (approval,)).fetchone() == ("approved",)
                if action != "near_deadline":
                    assert _run_state(owner, run)[:2] == (
                        "failed" if action == "approved_parent_idle" else "timed_out", "dead",
                    )
            elif action == "lost_ack":
                class DropResponse(httpx.ASGITransport):
                    async def handle_async_request(self, request):
                        await super().handle_async_request(request)
                        raise httpx.ReadError("fixture lost response after commit", request=request)

                async with httpx.AsyncClient(transport=DropResponse(app=app), base_url="http://fixture") as connection:
                    with pytest.raises(httpx.ReadError):
                        await connection.post(endpoint, json=decision)
                assert _run_state(owner, run)[6:] == (1, 2, 2)
                replay = await http.post(endpoint, json=decision)
                assert replay.status_code == 200, replay.text
                assert _run_state(owner, run)[6:] == (1, 2, 2)
            elif action in ("approve_cancel", "reject_cancel"):
                async def cancel():
                    async with scoped(str(tenant), str(workspace), grant.user_id) as c:
                        return await RunLifecycleRepository(outbox_publisher=outbox).cancel_or_expire_run(
                            c, tenant_id=str(tenant), workspace_id=str(workspace), run_id=str(run),
                            actor_subject=grant.user_id, caller_role="developer", caller_user_id=grant.user_id,
                        )

                decision["decision"] = "APPROVED" if action == "approve_cancel" else "REJECTED"
                posted, cancelled = await asyncio.gather(http.post(endpoint, json=decision), cancel())
                assert posted.status_code in (200, 409), posted.text
                assert cancelled.status == "cancelled"
                assert _run_state(owner, run)[:2] == ("cancelled", "dead")
            else:
                decision["decision"] = action
                assert (await http.post(endpoint, json={**decision, "expected_revision": 3})).status_code == 409
                assert (await http.post(endpoint, json={"decision": action, "expected_action_hash": intent.action_hash})).status_code == 422
                assert (await http.post(endpoint, json={**decision, "decision_reason": "private note"})).status_code == 422
                other_decision = {**decision, "decision": "REJECTED" if action == "APPROVED" else "APPROVED"}
                results = await asyncio.gather(
                    http.post(endpoint, json=decision),
                    http.post(endpoint, json=other_decision, headers={"x-test-actor": "viewer_a"}),
                )
                assert sorted(response.status_code for response in results) == [200, 409], [r.text for r in results]
                winner = 0 if results[0].status_code == 200 else 1
                replay = await http.post(
                    endpoint, json=(decision, other_decision)[winner],
                    headers={"x-test-actor": ("other_dev_a", "viewer_a")[winner]},
                )
                assert replay.status_code == 200
                assert replay.json() == results[winner].json()

            async with scoped(str(tenant), str(workspace)) as db:
                assert await ExecutionRepository().claim_next_job(
                    db, tenant_id=str(tenant), workspace_id=str(workspace), worker_id="claim-deny",
                    lease_token=str(uuid4()),
                ) is None
        with psycopg.connect(owner) as db:
            assert db.execute("SELECT count(*) FROM runtime.tool_operations WHERE run_id=%s", (run,)).fetchone() == (0,)
            decisions = db.execute("SELECT count(*) FROM runtime.approval_decisions WHERE approval_request_id=%s", (approval,)).fetchone()
            if action in ("approve_cancel", "reject_cancel"):
                assert decisions == ((1,) if posted.status_code == 200 else (0,))
            else:
                assert decisions == ((0,) if action in ("parent_idle", "expiry_exact", "expiry_after_lock") else (1,))
            events = db.execute("""
                SELECT event_type,redacted_payload FROM runtime.run_events WHERE run_id=%s ORDER BY sequence
            """, (run,)).fetchall()
            assert [event for event, _ in events][:2] == ["run.approval_requested", "run.approval_resolved"]
            assert "DEMO-01" not in json.dumps(events)
            bodies = db.execute("""
                SELECT payload->'data' FROM integration.outbox_events
                WHERE tenant_id=%s AND workspace_id=%s AND aggregate_id=%s
                ORDER BY (payload->'data'->>'sequence')::bigint
            """, (tenant, workspace, run)).fetchall()
            root = Path(__file__).resolve().parents[4]
            validator = Draft202012Validator(json.loads(
                (root / "contracts/jsonschema/run-event.v1.3.schema.json").read_bytes()
            ))
            assert len(bodies) == len(events)
            for sequence, ((body,), (event, data)) in enumerate(zip(bodies, events, strict=True), 1):
                validator.validate(body)
                assert (body["sequence"], body["type"], body["data"]) == (sequence, event, data)
                assert not {"arguments", "intent_ref", "lease_token", "note", "request_hash"} & body["data"].keys()

    finally:
        if read_store is not None:
            await read_store.aclose()
        await store.aclose()
        await parents.aclose()
        await engine.dispose()
