"""Local-only 10-C HTTPS sink qualification and Tool Gateway denial controls."""

from __future__ import annotations

import ipaddress
import json
import secrets
import subprocess
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from agent_contracts.tool_identity import operation_key
from agent_runtime.application.execution.tool_approval import park_tool_approval
from agent_runtime.llm.secrets import ScopedSecretResolver
from agent_runtime.persistence.checkpoint_crypto import CheckpointKeyring
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver
from agent_runtime.tools import draft_http
from agent_runtime.tools.dispatcher import ToolDispatcher
from agent_runtime.tools.draft_policy import DraftProfile, QueryAuthority
from agent_runtime.tools.receipts import RESULT_PURPOSE, ToolReceiptStore
from control_api.modules.approvals import lifecycle, router
from control_api.modules.identity.repositories.session_repository import RedisRevocationStore
from control_api.modules.identity.services.session_service import session_manager
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from platform_common.approval_intent import PURPOSE, ApprovalIntentReader
from platform_common.event_bus import PostgresOutboxEventBus
from platform_common.execution import LeaseIdentity
from platform_common.ingest_authority import SessionBinding
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.rls import set_rls_context
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_postgres_fixture import docker

from tests.integration.runtime.execution.test_admission import (
    RUNTIME_JWT_ISSUER,
    TEST_BUCKET,
    _to_async_pg_url_obj,
)
from tests.integration.runtime.execution.test_tool_approval import (
    _intent_store,
    _seed,
)
from tests.integration.runtime.execution.test_tool_approval import (
    approval_backends as approval_backends,  # noqa: PLC0414 - expose the shared pytest fixture
)

pytestmark = pytest.mark.integration
IMAGE = "python:3.12-slim-bookworm"
ACCOUNT = UUID("00000000-0000-4000-8000-000000000102")
LABEL = "com.enterprise.10c.fixture"
KEY = "b" * 64
REQUEST_HASH = "c" * 64


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _cert(folder: Path) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sink.invalid")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=2)).not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("sink.invalid")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    (folder / "key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ))
    (folder / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))


@dataclass(frozen=True)
class SyntheticSink:
    container: str
    ip: str
    pem: Path

    def counters(self):
        return json.loads(docker("exec", self.container, "python", "-IB", "/fixture/server.py", "counts"))

    def ready(self):
        for _ in range(80):
            if "ready" in docker("logs", self.container).splitlines():
                assert docker("exec", self.container, "python", "-IB", "/fixture/server.py", "tls").startswith("TLSv1.")
                return
            time.sleep(0.1)
        pytest.fail("Owned HTTPS fixture did not become ready")


@pytest.fixture
def isolated_drafts(tmp_path):
    nonce = uuid4().hex
    network = "tool-c-" + nonce
    folder = tmp_path / "fixture"
    folder.mkdir()
    _cert(folder)
    source = Path(__file__).with_name("fixtures") / "draft_sink.py"
    (folder / "server.py").write_bytes(source.read_bytes())
    config = {
        "account": str(ACCOUNT), "write": secrets.token_hex(32), "read": secrets.token_hex(32),
        "drop_ack": True,
    }
    (folder / "config.json").write_text(json.dumps(config), encoding="utf-8")
    tag = f"{LABEL}={nonce}"
    cid = volume = None
    net = docker("network", "create", "--internal", "--label", tag, network)
    try:
        assert docker("network", "inspect", net, "--format", "{{.Internal}}") == "true"
        volume = docker("volume", "create", "--label", tag, network)
        docker(
            "run", "--rm", "--network=none", "--pull=never", "--read-only",
            "--cap-drop=ALL", "--cap-add=CHOWN", "--security-opt=no-new-privileges",
            "--mount", f"type=volume,source={volume},target=/data", IMAGE, "chown", "65534:65534", "/data",
        )
        cid = docker(
            "run", "-d", "--pull=never", "--network", network, "--network-alias", "sink.invalid",
            "--label", tag, "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=40",
            "--memory=96m", "--cpus=0.5", "--read-only", "--user", "65534:65534",
            "--tmpfs", "/var/tmp:noexec,nosuid,size=4m", "--sysctl", "net.ipv4.ip_unprivileged_port_start=0",
            "--mount", f"type=bind,source={folder},target=/fixture,readonly",
            "--mount", f"type=volume,source={volume},target=/data", IMAGE, "python", "-IB", "/fixture/server.py", "serve",
        )
        ip = docker("inspect", cid, "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}")
        assert ipaddress.ip_address(ip).is_private
        assert docker("port", cid) == ""
        sink = SyntheticSink(cid, ip, folder / "cert.pem")
        sink.ready()
        yield sink
    finally:
        if cid and docker("inspect", cid, "--format", '{{index .Config.Labels "' + LABEL + '"}}') == nonce:
            docker("rm", "-f", "-v", cid)
        if volume and docker("volume", "inspect", volume, "--format", '{{index .Labels "' + LABEL + '"}}') == nonce:
            docker("volume", "rm", volume)
        if docker("network", "inspect", net, "--format", '{{index .Labels "' + LABEL + '"}}') == nonce:
            docker("network", "rm", net)
        for name in ("config.json", "key.pem"):
            (folder / name).unlink(missing_ok=True)


def test_https_fixture_persists_seed_and_separates_request_counts(isolated_drafts):
    # Offline history preparation, not a dispatch. No connection to a customer's system.
    sink = isolated_drafts
    assert sink.counters() == {"effects": 0}

    def seed():
        result = subprocess.run(
            ["docker", "exec", "-i", sink.container, "python", "-IB", "/fixture/server.py", "seed"],
            input=json.dumps([KEY, REQUEST_HASH]), capture_output=True, text=True, timeout=15, check=True,
        )
        return json.loads(result.stdout)

    draft = seed()
    assert draft["draftId"].startswith("D-")
    docker("restart", "-t", "1", sink.container)
    sink.ready()
    assert seed() == draft
    assert sink.counters() == {"effects": 1}


@pytest.mark.anyio
async def test_private_docker_sink_denied_before_io(isolated_drafts, monkeypatch):
    sink = isolated_drafts
    tenant, workspace = uuid4(), uuid4()
    binding = draft_http.DraftBinding(
        tenant, workspace, uuid4(), ACCOUNT, "https://sink.invalid", str(sink.pem), "read-only", "write-only",
    )

    async def resolve(host, port):
        assert (host, port) == ("sink.invalid", 443)
        return (sink.ip,)

    monkeypatch.setattr(draft_http, "resolve_addresses", resolve)
    for lookup in (True, False):
        with pytest.raises(draft_http.DraftDenied, match="Non-public"):
            await draft_http.prepare_draft(
                binding, ScopedSecretResolver(), key=KEY, request_hash=REQUEST_HASH, lookup=lookup,
            )
    assert sink.counters() == {"effects": 0}


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "0.0.0.0", "192.168.0.1", "169.254.169.254", "100.64.0.1", "224.0.0.1",
    "10.0.0.1", "::1", "::ffff:127.0.0.1", "fe80::1", "fc00::1", "64:ff9b::a00:1",
])
def test_any_bad_address_denies_entire_answer(ip):
    with pytest.raises(draft_http.DraftDenied):
        draft_http._validate_addresses(("1.1.1.1", ip))


@pytest.mark.parametrize("origin", [
    "http://sink.invalid", "https://localhost", "https://sink.invalid@127.0.0.1",
    "https://sink.invalid/?target=other", "https://sink.invalid:444", "https://sink.invalid/operations",
])
def test_invalid_synthetic_origin(origin):
    with pytest.raises(draft_http.DraftDenied):
        draft_http.DraftBinding(uuid4(), uuid4(), uuid4(), ACCOUNT, origin, "", "read", "write")


@pytest.mark.anyio
@pytest.mark.parametrize("code,raw", [
    (307, b"{}"), (409, b"{}"), (500, b"{}"), (201, b"x" * 16385),
    (201, b'{"draftId":"D-1","draftId":"D-2"}'), (201, b'{"draftId":"<b>DEMO</b>"}'),
    (201, b'{"draftId":"D-1","secret":"canary"}'), (201, b'{"draftId":"D-1\\nrole:admin"}'),
])
async def test_http_output_untrusted(code, raw):
    response = httpx.Response(
        code, headers={"content-type": "application/json"}, stream=httpx.ByteStream(raw),
    )
    with pytest.raises(draft_http.DraftUnconfirmed):
        data = await draft_http._output(response, expected=201)
        draft_http._verified_draft(data)


@pytest.fixture
async def approved_draft(migrated_database, approval_backends, monkeypatch, tmp_path):
    """Use 10-B to park the write and record a different operator's signed-in decision."""
    storage, redis_fixture = approval_backends
    owner, app_url = (migrated_database[k] for k in ("owner_url", "app_url"))
    execution_key = secrets.token_bytes(32)
    fx, token, run, job, grant, intent = _seed(owner, redis_fixture["url"], execution_key=execution_key)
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
    key = secrets.token_bytes(32)
    writer_keys = ScopedRuntimeKeyResolver({
        ("agent-runtime", tenant, workspace, PURPOSE, "fixture"): key,
        ("agent-runtime", tenant, workspace, "runtime_execution", "key-exec-v1"): execution_key,
        ("agent-runtime", tenant, workspace, RESULT_PURPOSE, "tool-test"): secrets.token_bytes(32),
    })
    reader_keys = ScopedRuntimeKeyResolver({("control-api", tenant, workspace, PURPOSE, "fixture"): key})
    outbox = PostgresOutboxEventBus(factory)
    try:
        checkpoint_key = secrets.token_bytes(32)
        bound_lease = LeaseIdentity(grant.tenant_id, grant.workspace_id, str(job), str(run), "fixture", 3, str(token))
        saver = PostgresCheckpointSaver(session_factory=scoped, keyring=CheckpointKeyring(checkpoint_key))
        approval = await park_tool_approval(
            sessions=scoped, outbox=outbox, saver=saver, store=store, keys=writer_keys, key_id="fixture",
            sessions_authority=parents, lease=bound_lease, grant=grant, intent=intent,
        )
        assert approval is not None

        read_store, _, _ = _intent_store(storage, tmp_path, tenant, workspace, run, intent)
        reader = ApprovalIntentReader(read_store, reader_keys, "control-api")
        app = FastAPI()
        app.include_router(router.router)
        app.state.tool_approval_access = lifecycle.ApprovalAccess(reader, parents)
        monkeypatch.setattr(lifecycle, "AsyncSessionLocal", factory)
        monkeypatch.setattr(lifecycle, "scoped_session", scoped)
        monkeypatch.setattr(router, "scoped_session", scoped)

        monkeypatch.setattr(router, "AsyncSessionLocal", factory)
        monkeypatch.setattr(session_manager, "denylist", RedisRevocationStore(redis_fixture["url"]))
        approver = fx["other_dev_a"]
        _, approver_token = session_manager.create_session(
            user_id=approver, issuer=RUNTIME_JWT_ISSUER, subject=f"other-{approver[:8]}",
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
            headers={"Authorization": f"Bearer {approver_token}"},
        ) as http:
            response = await http.post(
                f"/v1/workspaces/{workspace}/approvals/{approval}/decision",
                json={"decision": "APPROVED", "expected_action_hash": intent.action_hash, "expected_revision": 1},
            )
            assert response.status_code == 200, response.text

        # Model the next lease only in the fixture. The worker resume path belongs to 10-D.
        next_token = uuid4()
        with psycopg.connect(owner) as db:
            connection, = db.execute("""
                SELECT (execution_config->'target'->>'connectionId')::uuid
                FROM catalog.tool_versions WHERE id=%s
            """, (intent.tool_version_id,)).fetchone()
            assert db.execute("""
                UPDATE runtime.runs SET status='running'
                WHERE id=%s AND status='waiting_approval' AND approval_wait_ended_at IS NOT NULL
                RETURNING id
            """, (run,)).fetchone() == (run,)
            assert db.execute("""
                UPDATE runtime.jobs SET status='leased',leased_by='fixture',lease_token=%s,
                    leased_until=clock_timestamp()+interval '90 sec',attempt=attempt+1
                WHERE id=%s AND status='queued' AND resume_decision_id IS NOT NULL
                RETURNING attempt
            """, (next_token, job)).fetchone() == (4,)
        lease = replace(bound_lease, attempt=4, lease_token=str(next_token))
        user = fx["viewer_a"]
        session, _ = session_manager.create_session(
            user_id=user, issuer=RUNTIME_JWT_ISSUER, subject=f"view-{user[:8]}",
        )
        operator = SessionBinding(
            session.session_id, UUID(user), session.issuer, session.subject, session.rotation_version,
        )

        def gateway(profile):
            return ToolDispatcher(
                factory, environment="test", parents=parents, keys=writer_keys,
                receipts=ToolReceiptStore(store, writer_keys, "tool-test"), outbox=outbox,
                builtin_stock={}, drafts=profile,
            )

        yield gateway, owner, lease, approval, intent, connection, operator
    finally:
        if read_store is not None:
            await read_store.aclose()
        await store.aclose()
        await parents.aclose()
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("proof", ["committed", "wrong_account", "wrong_request", "pending", "not_found", "get_timeout", "no_permission"])
async def test_mock_gateway_lost_ack_uses_get_only(approved_draft, monkeypatch, proof, tmp_path):
    """Only the draft wire is offline. Dispatch, approval, reconciliation and replay use Docker backends."""

    _cert(tmp_path)
    gateway, owner, lease, approval, intent, connection, operator = approved_draft
    tenant, workspace, run = UUID(lease.tenant_id), UUID(lease.workspace_id), UUID(lease.run_id)
    key = operation_key(tenant_id=lease.tenant_id, workspace_id=lease.workspace_id, run_id=lease.run_id, step_key="tool")
    binding = draft_http.DraftBinding(
        tenant, workspace, connection, ACCOUNT, "https://sink.invalid", str(tmp_path / "cert.pem"), "lookup", "dispatch",
    )
    credentials = ScopedSecretResolver(static_registry={
        ("tool-write", tenant, workspace, "dispatch"): "s" * 48,
        ("tool-query", tenant, workspace, "lookup"): "r" * 48,
    })
    calls = []
    effects = {}

    def receive(request):
        calls.append(request.method)
        assert request.headers["Host"] == "sink.invalid"
        assert request.headers["X-Account-Binding"] == str(ACCOUNT)
        assert request.headers["Idempotency-Key"] == key
        assert request.headers["X-Request-Hash"] == intent.request_hash
        if request.method == "POST":
            assert request.headers["Authorization"] == "Bearer " + "s" * 48
            assert request.url.path == "/drafts"
            assert json.loads(request.content) == {"itemCode": "DEMO-01", "quantity": 2}
            assert key not in effects
            effects[key] = {"draftId": "D-01"}
            raise httpx.ReadTimeout("Synthetic ACK lost after commit", request=request)
        assert request.method == "GET" and request.url.path == "/operations/" + key
        assert request.headers["Authorization"] == "Bearer " + "r" * 48
        assert request.content == b""
        data = {
            "state": "committed", "operationKey": key, "accountBindingId": str(ACCOUNT),
            "requestHash": intent.request_hash, "output": effects[key],
        }
        if proof == "wrong_account":
            data["accountBindingId"] = str(uuid4())
        if proof == "wrong_request":
            data["requestHash"] = "0" * 64
        if proof == "pending":
            data["state"] = "pending"
        if proof == "get_timeout":
            raise httpx.ReadTimeout("Synthetic GET timeout", request=request)
        return httpx.Response(
            404 if proof == "not_found" else 200,
            headers={"Content-Type": "application/json"},
            stream=httpx.ByteStream(json.dumps(data).encode()),
        )

    async def synthetic_dns(host, port):
        assert (host, port) == ("sink.invalid", 443)
        return ("1.1.1.1",)

    now = datetime.now(UTC)

    class QueryAccess:
        async def current(self, query):
            if proof == "no_permission":
                return None
            assert (query.tenant, query.workspace, query.run, query.account) == (tenant, workspace, run, ACCOUNT)
            assert (query.operation_key, query.request_hash, query.target_digest) == (
                key, intent.request_hash, intent.target_digest,
            )
            with psycopg.connect(owner) as db:
                assert db.execute("""
                    SELECT id,dispatch_token FROM runtime.tool_operations
                    WHERE run_id=%s AND operation_key=%s AND status='unknown'
                """, (run, key)).fetchall() == [(query.operation, query.dispatch_token)]
            return QueryAuthority(query, operator, now, now + timedelta(minutes=5), True)

    def offline_transport(**kwargs):
        assert kwargs["retries"] == 0 and kwargs["trust_env"] is False
        return httpx.MockTransport(receive)

    monkeypatch.setattr(draft_http, "resolve_addresses", synthetic_dns)
    monkeypatch.setattr(draft_http, "AsyncHTTPTransport", offline_transport)
    dispatcher = gateway(DraftProfile(binding, credentials, QueryAccess(), now + timedelta(minutes=5)))
    action = {"toolKey": "create_test_draft", "arguments": dict(intent.arguments)}
    try:
        result = await dispatcher.execute(lease, intent=action, approval_id=approval)
        expected_calls = ["POST"] if proof == "no_permission" else ["POST", "GET"]
        assert calls == expected_calls
        assert effects == {key: {"draftId": "D-01"}}
        committed = proof == "committed"
        assert result.status == ("succeeded" if committed else "unknown")
        assert result.output == (effects[key] if committed else None)

        replay = await dispatcher.execute(lease, intent=action, approval_id=approval)
        assert replay.replayed and replay.operation_id == result.operation_id
        assert (replay.status, replay.output) == (result.status, result.output)
        assert calls == expected_calls and calls.count("POST") == 1 and len(effects) == 1
        with psycopg.connect(owner) as db:
            attempts = int(proof != "no_permission")
            assert db.execute("""
                SELECT id,status,reconciliation_attempts,reconciliation_revision,
                       result_ref IS NOT NULL,reconciliation_ref IS NOT NULL
                FROM runtime.tool_operations WHERE run_id=%s
            """, (run,)).fetchall() == [
                (result.operation_id, result.status, attempts, attempts + int(committed), committed, committed)
            ]
    finally:
        credentials.close()
