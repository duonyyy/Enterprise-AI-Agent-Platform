"""07-C actual-worker crash/restore campaign, CONTROLLED_HTTP_FIXTURE only."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from agent_contracts.manifest import build_agent_manifest, compute_bundle_sha256
from agent_runtime.application.execution.grant import ExecutionGrant, encrypt_execution_grant
from agent_runtime.application.run_data_service import RunDataService
from agent_runtime.auth import RuntimePrincipal
from agent_runtime.persistence.checkpoint_crypto import CheckpointKeyring
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver, build_thread_id
from agent_runtime.persistence.object_store import S3SigV4ObjectStore
from platform_common.execution import LeaseIdentity
from platform_common.rls import set_rls_context
from run_migrations import discover_migration_files
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from scripts.test_postgres_fixture import (
    backup_database,
    database_url,
    restore_database,
    temporary_database,
)
from tests.integration.model_gateway.test_crash_recovery import Child, Provider
from tests.integration.model_gateway.test_database_outage import OwnedRelay
from tests.integration.runtime.execution.test_admission import (
    TEST_BUCKET,
    _register_redis_session,
    _seed_admission_fixture,
    _to_async_pg_url,
    _to_psycopg_url,
    owned_minio_cluster,
    owned_redis_cluster,
)

ROOT = Path(__file__).resolve().parents[4]
pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def worker_services():
    with owned_redis_cluster() as redis_fixture, owned_minio_cluster() as objects:
        yield redis_fixture, objects


class WorkerChild(Child):
    def __init__(
        self, packet, database, *, stop="", recover=False, script="recovering_worker_fixture.py"
    ):
        env = {
            **os.environ,
            "FIXTURE_ASYNC_DATABASE": _to_async_pg_url(database["app_url"]),
            "FIXTURE_SYNC_DATABASE": _to_psycopg_url(database["app_url"]),
            "PYTHONPATH": os.pathsep.join(
                str(ROOT / p)
                for p in (
                    Path("."),
                    Path("apps/agent-runtime/src"),
                    Path("apps/jobs-worker/src"),
                    Path("libs/python/agent-contracts/src"),
                    Path("libs/python/platform-common/src"),
                )
            ),
        }
        command = [
            sys.executable,
            "-u",
            str(Path(__file__).with_name(script)),
            "--packet",
            str(packet),
            "--stop",
            stop,
        ]
        if recover:
            command.append("--recover")
        self.proc = subprocess.Popen(
            command,
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.lines = queue.Queue()
        self.diagnostics = []

        def read():
            for line in self.proc.stdout:
                self.diagnostics.append(line.strip())
                self.lines.put(line.strip())
            self.lines.put(None)

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()

    def wait(self, prefix):
        try:
            # Full worker startup + bounded recovery backoff + auth/checkpoint
            # round trips need a larger bound than the Gateway-only child.
            import time

            end = time.monotonic() + 60
            while True:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise AssertionError("Owned worker stage timed out")
                line = self.lines.get(timeout=remaining)
                if line is None:
                    raise AssertionError("Owned worker exited")
                if line.startswith(prefix):
                    return line[len(prefix) :]
        except (AssertionError, queue.Empty):
            # Synthetic fixture only; redact SQL params/DSNs by keeping exception
            # class/last traceback location, never application payloads.
            tail = [
                x
                for x in self.diagnostics
                if x.startswith(
                    ("  File ", "AssertionError", "ValueError", "RuntimeError", "PROGRESS:")
                )
            ]
            raise AssertionError(
                "Owned worker exited/barrier timeout: " + repr(tail[-5:])
            ) from None


def seed_worker(database, services, tmp_path, provider, *, spec_patch=None):
    redis_fixture, minio = services
    fx = _seed_admission_fixture(database["owner_url"], redis_fixture["url"])
    tenant, workspace, user = fx["t_a"], fx["w_a1"], fx["dev_a"]
    run, version, job, sid = (str(uuid4()) for _ in range(4))
    _register_redis_session(redis_fixture["url"], session_id=sid, user_id=user)
    spec = {
        "schemaVersion": "1.0",
        "kind": "Agent",
        "metadata": {"name": "owned-07c"},
        "mode": "fixed_plan",
        "modelRef": "gpt-4o-mini",
        "persona": {"instructions": "Controlled recovery fixture."},
        "limits": {"maxSteps": 1, "maxTotalTokens": 16000},
    }
    if spec_patch:
        spec.update(spec_patch)
    with psycopg.connect(database["owner_url"]) as conn:
        agent, model = conn.execute(
            "SELECT agent_id,model_config_id FROM catalog.agent_versions WHERE id=%s",
            (fx["av_no_grants"],),
        ).fetchone()
        manifest = build_agent_manifest(
            agent_id=agent,
            slug="agent-ok",
            spec=spec,
            model={
                "modelConfigId": str(model),
                "provider": "openai",
                "providerModelId": "gpt-4o-mini",
                "effectiveSettings": {"max_output_tokens": 64},
            },
        )
        conn.execute(
            """INSERT INTO catalog.agent_versions (tenant_id,workspace_id,id,agent_id,version,
            schema_version,frozen_spec,bundle_sha256,bundle_manifest,model_config_id,published_by)
            VALUES (%s,%s,%s,%s,77,'1.0',%s::jsonb,%s,%s::jsonb,%s,%s)""",
            (
                tenant,
                workspace,
                version,
                agent,
                json.dumps(spec),
                compute_bundle_sha256(manifest),
                json.dumps(manifest),
                model,
                user,
            ),
        )
        conn.execute(
            "UPDATE catalog.agent_versions SET bindings_sealed_at=now() WHERE id=%s", (version,)
        )
        conn.execute("UPDATE catalog.model_configs SET secret_ref=NULL WHERE id=%s", (model,))
        conn.execute(
            "INSERT INTO ops.workspace_budgets (tenant_id,workspace_id,budget_limit_usd,period_start,period_end) VALUES (%s,%s,1,now()-interval '1 minute',now()+interval '1 day')",
            (tenant, workspace),
        )
    objects = {
        "endpoint": minio["url"],
        "access_key": minio["app_user"],
        "secret_key": minio["app_secret"],
        "bucket": TEST_BUCKET,
    }
    principal = RuntimePrincipal(
        subject="dev-" + user[:8],
        user_id=user,
        tenant_id=tenant,
        workspace_id=workspace,
        roles=("developer",),
        scopes=frozenset({"run:start", "run:read"}),
        token_scopes=frozenset({"run:start", "run:read"}),
        session_id=sid,
    )

    async def stage():
        store = S3SigV4ObjectStore(**objects)
        try:
            return await RunDataService(object_store=store, bucket=TEST_BUCKET).stage_run_input(
                principal=principal,
                run_id=run,
                agent_version_id=version,
                inputs={"prompt": "Owned crash fixture"},
                conversation_id=fx["conv_dev"],
            )
        finally:
            await store.aclose()

    staged = asyncio.run(stage())
    key = os.urandom(32)
    key_path = tmp_path / "runtime-key.bin"
    key_path.write_bytes(key)
    now = datetime.now(UTC)
    grant = ExecutionGrant(
        issuer="https://auth.enterprise.test",
        subject=principal.subject,
        user_id=user,
        tenant_id=tenant,
        workspace_id=workspace,
        run_id=run,
        parent_session_id=sid,
        parent_rotation_version=1,
        original_scopes=("run:start", "run:read"),
        granted_at=now.isoformat(),
        authority_expires_at=(now + timedelta(hours=24)).isoformat(),
    )
    encrypted, key_id, expiry = encrypt_execution_grant(grant, key)
    with psycopg.connect(database["owner_url"]) as conn:
        conn.execute(
            """INSERT INTO runtime.runs (tenant_id,workspace_id,id,agent_version_id,conversation_id,
            initiated_by,external_request_key,request_sha256,input_ref,input_sha256,input_size_bytes,queue_expires_at,
            execution_authority_ciphertext,execution_authority_key_id,authority_expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+interval '24 hours',%s,%s,%s)""",
            (
                tenant,
                workspace,
                run,
                version,
                fx["conv_dev"],
                user,
                str(uuid4()),
                "a" * 64,
                staged.receipt.ref,
                staged.receipt.sha256,
                staged.receipt.size_bytes,
                encrypted,
                key_id,
                expiry,
            ),
        )
        conn.execute(
            "INSERT INTO runtime.jobs (tenant_id,workspace_id,id,run_id,job_type,payload_ref) VALUES (%s,%s,%s,%s,'run',%s)",
            (tenant, workspace, job, run, staged.receipt.ref),
        )
    routes = tmp_path / "routes.json"
    routes.write_text(
        json.dumps(
            {
                "routes": [
                    {
                        "model_config_id": str(model),
                        "adapter": "openai-chat",
                        "endpoint_url": provider.endpoint,
                        "utf8_bound_verified": True,
                        "billing_policy": "completion_tokens",
                        "profile": {
                            "provider": "openai",
                            "modelId": "gpt-4o-mini",
                            "capabilities": {
                                "supportsTools": False,
                                "supportsJsonSchema": False,
                                "supportsStream": False,
                                "supportsEmbeddings": False,
                            },
                            "contextLimits": {"contextWindow": 16384, "maxOutputTokens": 64},
                            "pricing": {
                                "pricingVersion": "fixture-v1",
                                "costPerPromptTokenUsd": "0.00001",
                                "costPerCompletionTokenUsd": "0.00002",
                            },
                        },
                    }
                ]
            }
        )
    )
    data = {
        "tenant": tenant,
        "workspace": workspace,
        "user": user,
        "run": run,
        "job": job,
        "objects": objects,
        "redis": redis_fixture["url"],
        "key": str(key_path),
        "routes": str(routes),
    }
    packet = tmp_path / "worker.json"
    packet.write_text(json.dumps(data))
    return packet, data


def test_configured_consumer_leaves_legacy_run_without_grant_unclaimed(
    migrated_database, worker_services, tmp_path
):
    from jobs_worker.worker import JobWorker

    class NeverExecute:
        async def execute(self, command):
            raise AssertionError("Claim-only fixture must not execute")

    provider = Provider()
    worker = None
    try:
        _, data = seed_worker(migrated_database, worker_services, tmp_path, provider)
        legacy, legacy_job = str(uuid4()), str(uuid4())
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            conn.execute(
                """INSERT INTO runtime.runs (tenant_id,workspace_id,id,agent_version_id,initiated_by)
                SELECT tenant_id,workspace_id,%s,agent_version_id,initiated_by FROM runtime.runs WHERE id=%s""",
                (legacy, data["run"]),
            )
            conn.execute(
                "INSERT INTO runtime.jobs (tenant_id,workspace_id,id,run_id,job_type) VALUES (%s,%s,%s,%s,'run')",
                (data["tenant"], data["workspace"], legacy_job, legacy),
            )
        worker = JobWorker(
            database_url=_to_psycopg_url(migrated_database["app_url"]),
            tenant_id=data["tenant"],
            workspace_id=data["workspace"],
            async_run_executor=NeverExecute(),
            require_execution_authority=True,
        )
        claimed = worker.lease_next_job()
        assert claimed.id == data["job"]
        assert worker.lease_next_job() is None
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            assert conn.execute(
                "SELECT status,attempt FROM runtime.jobs WHERE id=%s", (legacy_job,)
            ).fetchone() == ("queued", 0)
        assert provider.calls == []
    finally:
        if worker:
            worker._engine.dispose()
        provider.close()


@pytest.mark.parametrize(
    "stage",
    [
        "before_reserve",
        "reserved",
        "dispatched",
        "response",
        "object",
        "pointer_tx",
        "settled",
        "pending",
        "checkpoint",
        "end",
        "terminal",
    ],
)
def test_actual_worker_kill_reclaim_receipt_checkpoint_terminal(
    migrated_database, worker_services, tmp_path, stage
):
    provider = Provider()
    first = second = None
    try:
        packet, data = seed_worker(migrated_database, worker_services, tmp_path, provider)
        first = WorkerChild(packet, migrated_database, stop=stage)
        first.wait("BARRIER:" + stage)
        first.kill()
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            before = conn.execute(
                "SELECT started_at,execution_deadline_at FROM runtime.runs WHERE id=%s",
                (data["run"],),
            ).fetchone()
            if stage != "terminal":
                conn.execute(
                    "UPDATE runtime.jobs SET leased_until=clock_timestamp()-interval '1 second' WHERE id=%s",
                    (data["job"],),
                )
        second = WorkerChild(packet, migrated_database, recover=True)
        result = second.wait("RESULT:")
        ambiguous = stage in {"dispatched", "response", "object", "pointer_tx"}
        assert result == (
            "failed" if ambiguous else "succeeded" if stage == "terminal" else "completed"
        )
        assert len(provider.calls) == (0 if stage == "dispatched" else 1)
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            row = conn.execute(
                "SELECT r.status,r.error_code,j.status,j.closed_reason,r.started_at,r.execution_deadline_at FROM runtime.runs r JOIN runtime.jobs j ON j.run_id=r.id WHERE r.id=%s",
                (data["run"],),
            ).fetchone()
            assert row[:4] == (
                ("failed", "model_outcome_unknown", "dead", "outcome_unknown")
                if ambiguous
                else ("succeeded", None, "done", None)
            )
            assert row[4:] == before
            assert conn.execute(
                "SELECT count(*) FROM ops.model_usage WHERE run_id=%s", (data["run"],)
            ).fetchone()[0] == (0 if ambiguous else 1)
            assert (
                conn.execute(
                    "SELECT count(*) FROM runtime.run_events WHERE run_id=%s AND event_type IN ('run.failed','run.completed')",
                    (data["run"],),
                ).fetchone()[0]
                == 1
            )
            assert (
                conn.execute(
                    "SELECT count(*) FROM runtime.messages WHERE run_id=%s AND role='assistant'",
                    (data["run"],),
                ).fetchone()[0]
                <= 1
            )
    finally:
        if first:
            first.close()
        if second:
            second.close()
        provider.close()


def test_actual_worker_takeover_retains_unknown_before_response(
    migrated_database, worker_services, tmp_path
):
    provider = Provider(hold=True)
    first = second = None
    try:
        packet, data = seed_worker(migrated_database, worker_services, tmp_path, provider)
        first = WorkerChild(packet, migrated_database)
        assert provider.received.wait(30)
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            head = conn.execute(
                "SELECT checkpoint_revision FROM runtime.runs WHERE id=%s", (data["run"],)
            ).fetchone()[0]
            conn.execute(
                "UPDATE runtime.jobs SET leased_until=clock_timestamp()-interval '1 second' WHERE id=%s",
                (data["job"],),
            )
        second = WorkerChild(packet, migrated_database, recover=True)
        assert second.wait("RESULT:") == "failed"
        # Supervision cancels the old HTTP operation on lease loss. Wait for
        # that cancellation before releasing the controlled response; otherwise
        # the test races two distinct accounting windows. 07-D's response
        # barrier separately proves that an already received response settles
        # exactly once, even after cancellation.
        assert first.wait("RESULT:") == "not_completed"
        provider.release.set()
        assert len(provider.calls) == 1
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            assert conn.execute(
                "SELECT status,error_code,checkpoint_revision,output_ref FROM runtime.runs WHERE id=%s",
                (data["run"],),
            ).fetchone() == ("failed", "model_outcome_unknown", head, None)
            assert (
                conn.execute(
                    "SELECT count(*) FROM ops.model_usage WHERE run_id=%s", (data["run"],)
                ).fetchone()[0]
                == 0
            )
            assert conn.execute(
                "SELECT r.status,a.status,a.response_ref IS NULL,r.reserved_cost_usd>0 "
                "FROM ops.model_reservations r JOIN ops.model_attempts a "
                "ON a.reservation_id=r.id WHERE r.run_id=%s",
                (data["run"],),
            ).fetchone() == ("unknown", "unknown", True, True)
            assert (
                conn.execute(
                    "SELECT count(*) FROM runtime.run_events WHERE run_id=%s AND event_type='run.failed'",
                    (data["run"],),
                ).fetchone()[0]
                == 1
            )
    finally:
        provider.release.set()
        if first:
            first.close()
        if second:
            second.close()
        provider.close()


@pytest.mark.parametrize("dependency", ["postgres", "redis", "s3"])
def test_actual_worker_outage_never_reports_success_and_recovers_from_journal(
    migrated_database, worker_services, tmp_path, dependency
):
    from urllib.parse import urlparse

    provider = Provider(hold=True)
    first = second = relay = None
    try:
        packet, data = seed_worker(migrated_database, worker_services, tmp_path, provider)
        proxied = migrated_database
        if dependency == "postgres":
            parts = psycopg.conninfo.conninfo_to_dict(migrated_database["app_url"])
            relay = OwnedRelay(parts["host"], int(parts["port"]))
            proxied = {
                **migrated_database,
                "app_url": psycopg.conninfo.make_conninfo(
                    migrated_database["app_url"], host="127.0.0.1", port=relay.port
                ),
            }
        else:
            parsed = urlparse(
                data["redis"] if dependency == "redis" else data["objects"]["endpoint"]
            )
            relay = OwnedRelay(parsed.hostname, parsed.port)
            if dependency == "redis":
                data["redis"] = "redis://127.0.0.1:" + str(relay.port) + "/0"
            else:
                data["objects"]["endpoint"] = "http://127.0.0.1:" + str(relay.port)
            packet.write_text(json.dumps(data))
        first = WorkerChild(packet, proxied)
        assert provider.received.wait(30)
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            head = conn.execute(
                "SELECT checkpoint_revision FROM runtime.runs WHERE id=%s", (data["run"],)
            ).fetchone()[0]
        relay.cut()
        provider.release.set()
        assert first.wait("RESULT:") == "not_completed"
        first.close()
        first = None
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            status, revision = conn.execute(
                "SELECT status,checkpoint_revision FROM runtime.runs WHERE id=%s", (data["run"],)
            ).fetchone()
            if dependency == "s3":
                assert status == "failed"
            else:
                assert status == "running" and revision == head
            usage = conn.execute(
                "SELECT count(*) FROM ops.model_usage WHERE run_id=%s", (data["run"],)
            ).fetchone()[0]
            assert usage == (1 if dependency == "redis" else 0)
            if status == "running":
                conn.execute(
                    "UPDATE runtime.jobs SET leased_until=clock_timestamp()-interval '1 second' WHERE id=%s",
                    (data["job"],),
                )
        data["redis"] = worker_services[0]["url"]
        data["objects"]["endpoint"] = worker_services[1]["url"]
        packet.write_text(json.dumps(data))
        second = WorkerChild(packet, migrated_database, recover=True)
        assert second.wait("RESULT:") == ("completed" if dependency == "redis" else "failed")
        assert len(provider.calls) == 1
    finally:
        provider.release.set()
        if first:
            first.close()
        if second:
            second.close()
        if relay:
            relay.close()
        provider.close()


async def checkpoint_and_objects(database, data):
    engine = create_async_engine(_to_async_pg_url(database["app_url"]), poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def scoped(t, w, u):
        async with sessions() as session, session.begin():
            await set_rls_context(session, tenant_id=t, workspace_id=w, user_id=u)
            yield session

    objects = S3SigV4ObjectStore(**data["objects"])
    try:
        with psycopg.connect(database["owner_url"]) as conn:
            job = conn.execute(
                "SELECT leased_by,attempt,lease_token FROM runtime.jobs WHERE id=%s", (data["job"],)
            ).fetchone()
            input_object = conn.execute(
                "SELECT input_ref,input_sha256,input_size_bytes FROM runtime.runs WHERE id=%s",
                (data["run"],),
            ).fetchone()
            receipt = conn.execute(
                "SELECT a.response_ref,a.response_sha256,a.response_size_bytes FROM ops.model_attempts a JOIN ops.model_reservations r ON r.id=a.reservation_id WHERE r.run_id=%s",
                (data["run"],),
            ).fetchone()
        lease = LeaseIdentity(
            data["tenant"], data["workspace"], data["job"], data["run"], job[0], job[1], str(job[2])
        )
        saver = PostgresCheckpointSaver(
            session_factory=scoped,
            lease_identity=lease,
            keyring=CheckpointKeyring.from_primary(Path(data["key"]).read_bytes()),
        )
        head = await saver.aget_tuple(
            {
                "configurable": {
                    "thread_id": build_thread_id(
                        tenant_id=data["tenant"], workspace_id=data["workspace"], run_id=data["run"]
                    )
                }
            }
        )
        refs = [input_object, receipt]
        intent = head.checkpoint["channel_values"].get("finalization_intent")
        if intent:
            refs.append(
                (intent["output_ref"], intent["output_sha256"], intent["output_size_bytes"])
            )
        backed_up = []
        for ref, digest, size in refs:
            key = ref.removeprefix("s3://" + TEST_BUCKET + "/")
            payload = await objects.get_verified_object(
                bucket=TEST_BUCKET,
                key=key,
                expected_sha256=digest,
                expected_size_bytes=size,
                max_bytes=4194304,
            )
            assert hashlib.sha256(payload).hexdigest() == digest
            backed_up.append((key, digest, payload))
        return head.checkpoint["id"], len(head.pending_writes), backed_up
    finally:
        await objects.aclose()
        await engine.dispose()


@pytest.mark.parametrize(
    "stage,missing",
    [("pending", None), ("end", None), ("end", "input"), ("end", "receipt"), ("end", "key")],
)
def test_worker_restores_dump_objects_keyring_and_pending_writes(
    migrated_database, postgres_cluster, worker_services, tmp_path, stage, missing
):
    provider = Provider()
    first = restored_child = None
    try:
        packet, data = seed_worker(migrated_database, worker_services, tmp_path, provider)
        first = WorkerChild(packet, migrated_database, stop=stage)
        first.wait("BARRIER:" + stage)
        first.kill()
        checkpoint, pending, objects = asyncio.run(checkpoint_and_objects(migrated_database, data))
        assert pending > 0 if stage == "pending" else True
        object_backup = tmp_path / "object-backup"
        object_backup.mkdir()
        for index, (_, digest, payload) in enumerate(objects):
            saved = object_backup / (str(index) + ".bin")
            saved.write_bytes(payload)
            assert hashlib.sha256(saved.read_bytes()).hexdigest() == digest
        key_backup = tmp_path / "keyring.backup"
        key_backup.write_bytes(Path(data["key"]).read_bytes())
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            original = conn.execute(
                "SELECT started_at,execution_deadline_at FROM runtime.runs WHERE id=%s",
                (data["run"],),
            ).fetchone()
            conn.execute(
                "UPDATE runtime.jobs SET leased_until=clock_timestamp()-interval '1 second' WHERE id=%s",
                (data["job"],),
            )
        dump = tmp_path / "worker.dump"
        backup_database(postgres_cluster, dump)
        with (
            temporary_database(postgres_cluster, "workerrestore") as target,
            owned_minio_cluster() as restored_store,
        ):
            restore_database(postgres_cluster, dump, target)
            restored = {
                **migrated_database,
                "owner_url": database_url(postgres_cluster, target),
                "app_url": database_url(postgres_cluster, target, app=True),
            }
            data["objects"].update(
                endpoint=restored_store["url"],
                access_key=restored_store["app_user"],
                secret_key=restored_store["app_secret"],
            )
            data["key"] = str(key_backup)
            if missing == "key":
                bad_key = tmp_path / "unavailable-keyring.bin"
                bad_key.write_bytes(os.urandom(32))
                data["key"] = str(bad_key)
            else:
                data.update(expected_checkpoint=checkpoint, expected_pending=pending)

            async def import_objects():
                store = S3SigV4ObjectStore(**data["objects"])
                try:
                    for index, (key, digest, payload) in enumerate(objects):
                        if (missing == "input" and index == 0) or (
                            missing == "receipt" and index == 1
                        ):
                            continue
                        restored_bytes = (object_backup / (str(index) + ".bin")).read_bytes()
                        assert hashlib.sha256(restored_bytes).hexdigest() == digest
                        await store.put_immutable_object(
                            bucket=TEST_BUCKET,
                            key=key,
                            data=restored_bytes,
                            expected_sha256=digest,
                            content_type="application/octet-stream",
                        )
                finally:
                    await store.aclose()

            asyncio.run(import_objects())
            packet.write_text(json.dumps(data))
            restored_child = WorkerChild(packet, restored, recover=True)
            assert restored_child.wait("RESULT:") == (
                "completed" if missing is None else "not_completed"
            )
            assert len(provider.calls) == 1
            with psycopg.connect(restored["owner_url"]) as conn:
                row = conn.execute(
                    "SELECT status,started_at,execution_deadline_at FROM runtime.runs WHERE id=%s",
                    (data["run"],),
                ).fetchone()
                assert row[0] == "succeeded" if missing is None else row[0] != "succeeded"
                assert row[1:] == original
                versions = conn.execute(
                    "SELECT version,checksum FROM public.schema_migrations ORDER BY version"
                ).fetchall()
                assert versions == [
                    (m.version, m.checksum)
                    for m in discover_migration_files(ROOT / "database/migrations")
                ]
                assert (
                    conn.execute(
                        "SELECT count(*) FROM ops.model_usage WHERE run_id=%s", (data["run"],)
                    ).fetchone()[0]
                    == 1
                )
            with psycopg.connect(restored["app_url"]) as conn:
                assert (
                    conn.execute("SELECT count(*) FROM runtime.graph_checkpoints").fetchone()[0]
                    == 0
                )
                conn.execute(
                    "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                    (data["tenant"], data["workspace"]),
                )
                conn.execute("SET LOCAL TIME ZONE 'Pacific/Honolulu'")
                assert (
                    conn.execute(
                        "SELECT started_at,execution_deadline_at FROM runtime.runs WHERE id=%s",
                        (data["run"],),
                    ).fetchone()
                    == original
                )
    finally:
        if first:
            first.close()
        if restored_child:
            restored_child.close()
        provider.close()
