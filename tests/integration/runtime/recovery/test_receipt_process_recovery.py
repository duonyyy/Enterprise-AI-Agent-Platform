"""Owned process kills across receipt boundaries; real TCP, PostgreSQL, Redis and MinIO."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
import redis
from agent_runtime.engines.langgraph.state import build_model_request_id
from agent_runtime.persistence.object_store import S3SigV4ObjectStore
from run_migrations import discover_migration_files

from scripts.test_postgres_fixture import (
    backup_database,
    database_url,
    restore_database,
    temporary_database,
)
from tests.integration.model_gateway import pipeline_fixture as model_fixture
from tests.integration.model_gateway.test_crash_recovery import Child, Provider, packet, row
from tests.integration.runtime.execution.test_admission import (
    TEST_BUCKET,
    owned_minio_cluster,
    owned_redis_cluster,
)
from tests.integration.runtime.recovery.receipt_commit_relay import CommitAckRelay


def receipt_packet(migrated_database, redis_client, tmp_path, provider, minio):
    path, scope, _ = packet(migrated_database, redis_client, tmp_path, provider)
    job, token = uuid4(), uuid4()
    lease = {
        "tenant_id": str(scope["tenant_id"]),
        "workspace_id": str(scope["workspace_id"]),
        "run_id": str(scope["run_id"]),
        "job_id": str(job),
        "leased_by": "receipt-worker",
        "lease_token": str(token),
        "attempt": 1,
    }
    with psycopg.connect(migrated_database["owner_url"]) as conn:
        conn.execute(
            "UPDATE runtime.runs SET status='running',started_at=now(),execution_deadline_at=now()+interval '10 minutes' WHERE id=%s",
            (scope["run_id"],),
        )
        conn.execute(
            "INSERT INTO runtime.jobs (tenant_id,workspace_id,id,run_id,job_type,status,leased_by,lease_token,leased_until,attempt) VALUES (%s,%s,%s,%s,'run','leased','receipt-worker',%s,now()+interval '5 minutes',1)",
            (scope["tenant_id"], scope["workspace_id"], job, scope["run_id"], token),
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    request_id = str(build_model_request_id(str(scope["run_id"])))
    data["request_id"] = request_id
    key_path = tmp_path / "receipt-key.bin"
    key_path.write_bytes(bytes(range(32)))
    data["receipt"] = {
        "key_path": str(key_path),
        "lease": lease,
        "objects": {
            "endpoint": minio["url"],
            "access_key": minio["app_user"],
            "secret_key": minio["app_secret"],
            "bucket": TEST_BUCKET,
        },
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path, scope, request_id, data, job, lease, key_path


@pytest.mark.integration
@pytest.mark.parametrize(
    "stage",
    [
        "before_reserve",
        "reserved",
        "dispatched",
        "before_object",
        "object",
        "pointer_tx",
        "settled",
        "commit_ack",
    ],
)
def test_receipt_recovery_after_owned_process_kill(
    migrated_database, postgres_cluster, tmp_path, monkeypatch, stage
):
    with owned_redis_cluster() as redis_fixture, owned_minio_cluster() as minio:
        monkeypatch.setattr(model_fixture, "_REDIS_URL", redis_fixture["url"])
        redis_client = redis.Redis.from_url(redis_fixture["url"])
        provider = Provider()
        child = None
        replacement = None
        try:
            path, scope, request_id, data, job, lease, key_path = receipt_packet(
                migrated_database, redis_client, tmp_path, provider, minio
            )
            child = Child(path, migrated_database, redis_client, stop=stage)
            if stage == "commit_ack":
                assert json.loads(child.wait("RESULT:"))["outcome"] == "generated"
            else:
                child.wait("BARRIER:" + stage)
            if stage in {"before_object", "object"}:
                # Readback/network barriers hold no run/job/accounting row locks.
                with psycopg.connect(migrated_database["owner_url"]) as conn:
                    conn.execute(
                        "SELECT id FROM runtime.runs WHERE id=%s FOR UPDATE NOWAIT",
                        (scope["run_id"],),
                    )
                    conn.execute(
                        "SELECT id FROM runtime.jobs WHERE id=%s FOR UPDATE NOWAIT", (job,)
                    )
                    conn.execute(
                        "SELECT id FROM ops.model_reservations WHERE operation_key=%s FOR UPDATE NOWAIT",
                        (request_id,),
                    )
            child.kill()
            calls_before = len(provider.calls)
            assert calls_before == (
                0 if stage in {"before_reserve", "reserved", "dispatched"} else 1
            )
            # Take over with a genuinely different worker/token/claim attempt.
            lease.update(leased_by="receipt-replacement", lease_token=str(uuid4()), attempt=2)
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                before = conn.execute(
                    "SELECT started_at,execution_deadline_at FROM runtime.runs WHERE id=%s",
                    (scope["run_id"],),
                ).fetchone()
                conn.execute(
                    "UPDATE runtime.jobs SET leased_by=%s,lease_token=%s,attempt=2 WHERE id=%s",
                    (lease["leased_by"], lease["lease_token"], job),
                )
            data["receipt"]["lease"] = lease
            path.write_text(json.dumps(data), encoding="utf-8")
            replacement = Child(path, migrated_database, redis_client)
            outcome = json.loads(replacement.wait("RESULT:"))["outcome"]
            expected = (
                "generated"
                if stage in {"before_reserve", "reserved", "settled", "commit_ack"}
                else "unknown"
            )
            assert outcome == expected
            assert len(provider.calls) == (1 if stage != "dispatched" else 0)
            state = row(migrated_database, request_id)
            assert state[1] == ("settled" if expected == "generated" else "unknown")
            assert state[8] == (1 if expected == "generated" else 0)
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                pointer = conn.execute(
                    "SELECT response_ref FROM ops.model_attempts WHERE id=%s", (state[4],)
                ).fetchone()[0]
                assert bool(pointer) == (expected == "generated")
                assert (
                    conn.execute(
                        "SELECT started_at,execution_deadline_at FROM runtime.runs WHERE id=%s",
                        (scope["run_id"],),
                    ).fetchone()
                    == before
                )
                if expected == "unknown":
                    assert conn.execute(
                        "SELECT r.status,r.error_code,j.status,j.closed_reason FROM runtime.runs r JOIN runtime.jobs j ON j.run_id=r.id WHERE r.id=%s",
                        (scope["run_id"],),
                    ).fetchone() == ("failed", "model_outcome_unknown", "dead", "outcome_unknown")
                else:
                    steps = conn.execute(
                        "SELECT DISTINCT model_request_id,model_reservation_id,model_attempt_id FROM runtime.run_steps WHERE run_id=%s",
                        (scope["run_id"],),
                    ).fetchall()
                    assert len(steps) == 1
                    assert str(steps[0][0]) == request_id
                    assert steps[0][1:] == (state[0], state[4])
            if stage == "settled":
                # Dump the owned database; back up only the exact authoritative object.
                backup = tmp_path / "receipt.dump"
                backup_database(postgres_cluster, backup)
                with psycopg.connect(migrated_database["owner_url"]) as conn:
                    metadata = conn.execute(
                        "SELECT response_ref,response_sha256,response_size_bytes FROM ops.model_attempts WHERE id=%s",
                        (state[4],),
                    ).fetchone()
                key = metadata[0].removeprefix(f"s3://{TEST_BUCKET}/")

                async def export_object():
                    store = S3SigV4ObjectStore(**data["receipt"]["objects"])
                    try:
                        return await store.get_verified_object(
                            bucket=TEST_BUCKET,
                            key=key,
                            expected_sha256=metadata[1],
                            expected_size_bytes=metadata[2],
                            max_bytes=1048576,
                        )
                    finally:
                        await store.aclose()

                object_backup = tmp_path / "response.enc"
                object_backup.write_bytes(asyncio.run(export_object()))
                key_backup = tmp_path / "restored-key.bin"
                key_backup.write_bytes(key_path.read_bytes())
                with (
                    temporary_database(postgres_cluster, "receiptrestore") as target,
                    owned_minio_cluster() as restored_objects,
                ):
                    restore_database(postgres_cluster, backup, target)
                    restored = {
                        **migrated_database,
                        "owner_url": database_url(postgres_cluster, target),
                        "app_url": database_url(postgres_cluster, target, app=True),
                    }
                    data["receipt"]["objects"].update(
                        endpoint=restored_objects["url"],
                        access_key=restored_objects["app_user"],
                        secret_key=restored_objects["app_secret"],
                    )
                    data["receipt"]["key_path"] = str(key_backup)
                    # Before restoring the authoritative object, a fresh process
                    # fails closed; it must not reissue HTTP or scan old buckets.
                    path.write_text(json.dumps(data), encoding="utf-8")
                    missing_object = Child(path, restored, redis_client)
                    try:
                        assert (
                            json.loads(missing_object.wait("RESULT:"))["outcome"] == "unavailable"
                        )
                        assert len(provider.calls) == 1
                    finally:
                        missing_object.close()

                    async def import_object():
                        store = S3SigV4ObjectStore(**data["receipt"]["objects"])
                        try:
                            await store.put_immutable_object(
                                bucket=TEST_BUCKET,
                                key=key,
                                data=object_backup.read_bytes(),
                                expected_sha256=metadata[1],
                                content_type="application/octet-stream",
                            )
                        finally:
                            await store.aclose()

                    asyncio.run(import_object())
                    data["receipt"]["omit_key"] = True
                    path.write_text(json.dumps(data), encoding="utf-8")
                    missing_key = Child(path, restored, redis_client)
                    try:
                        assert json.loads(missing_key.wait("RESULT:"))["outcome"] == "unavailable"
                        assert len(provider.calls) == 1
                    finally:
                        missing_key.close()
                    del data["receipt"]["omit_key"]
                    path.write_text(json.dumps(data), encoding="utf-8")
                    restored_child = Child(path, restored, redis_client)
                    try:
                        assert json.loads(restored_child.wait("RESULT:"))["outcome"] == "generated"
                        assert row(restored, request_id) == state
                        assert len(provider.calls) == 1
                        with psycopg.connect(restored["owner_url"]) as conn:
                            versions = conn.execute(
                                "SELECT version,checksum FROM public.schema_migrations ORDER BY version"
                            ).fetchall()
                        expected_migrations = discover_migration_files(
                            Path(__file__).resolve().parents[4] / "database/migrations"
                        )
                        assert versions == [(m.version, m.checksum) for m in expected_migrations]
                        # FORCE RLS still hides restored ledger rows without both
                        # scope keys. A different timezone cannot extend a pin.
                        with psycopg.connect(restored["app_url"]) as conn:
                            assert (
                                conn.execute("SELECT count(*) FROM ops.model_attempts").fetchone()[
                                    0
                                ]
                                == 0
                            )
                            conn.execute(
                                "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                                (str(scope["tenant_id"]), str(scope["workspace_id"])),
                            )
                            conn.execute("SET LOCAL TIME ZONE 'Pacific/Honolulu'")
                            assert (
                                conn.execute(
                                    "SELECT started_at,execution_deadline_at FROM runtime.runs WHERE id=%s",
                                    (scope["run_id"],),
                                ).fetchone()
                                == before
                            )
                    finally:
                        restored_child.close()
        finally:
            if child:
                child.close()
            if replacement:
                replacement.close()
            provider.close()
            redis_client.close()


@pytest.mark.integration
def test_real_commit_ack_drop_resolves_receipt_on_new_connection(
    migrated_database, tmp_path, monkeypatch
):
    with owned_redis_cluster() as redis_fixture, owned_minio_cluster() as minio:
        monkeypatch.setattr(model_fixture, "_REDIS_URL", redis_fixture["url"])
        redis_client = redis.Redis.from_url(redis_fixture["url"])
        provider = Provider(hold=True)
        parts = psycopg.conninfo.conninfo_to_dict(migrated_database["app_url"])
        relay = CommitAckRelay(parts["host"], int(parts["port"]))
        child = None
        try:
            path, _scope, request_id, _, _, _, _ = receipt_packet(
                migrated_database, redis_client, tmp_path, provider, minio
            )
            proxied = {
                **migrated_database,
                "app_url": psycopg.conninfo.make_conninfo(
                    migrated_database["app_url"],
                    host="127.0.0.1",
                    port=relay.port,
                    sslmode="disable",
                ),
            }
            child = Child(path, proxied, redis_client)
            assert provider.received.wait(10)
            relay.armed.set()
            provider.release.set()
            assert json.loads(child.wait("RESULT:"))["outcome"] == "generated"
            assert relay.dropped.is_set(), "Positive control: actual COMMIT ACK must be dropped"
            assert len(provider.calls) == 1
            state = row(migrated_database, request_id)
            assert state[1] == "settled" and state[8] == 1
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                assert conn.execute(
                    "SELECT response_ref IS NOT NULL FROM ops.model_attempts WHERE id=%s",
                    (state[4],),
                ).fetchone()[0]
        finally:
            if child:
                child.close()
            provider.close()
            relay.close()
            redis_client.close()


@pytest.mark.integration
@pytest.mark.parametrize("change", ["takeover", "logout", "storage_outage"])
def test_late_response_cannot_release_but_preserves_actual_accounting(
    migrated_database, tmp_path, monkeypatch, change
):
    with owned_redis_cluster() as redis_fixture, owned_minio_cluster() as minio:
        monkeypatch.setattr(model_fixture, "_REDIS_URL", redis_fixture["url"])
        redis_client = redis.Redis.from_url(redis_fixture["url"])
        provider = Provider(hold=True)
        old = replacement = None
        try:
            path, scope, request_id, data, job, lease, _ = receipt_packet(
                migrated_database, redis_client, tmp_path, provider, minio
            )
            if change == "storage_outage":
                # Only this process uses the invalid scoped credential; no shared
                # service, bucket, keyring or production credential is mutated.
                data["receipt"]["objects"]["secret_key"] = "owned-fixture-invalid-signature"
                path.write_text(json.dumps(data), encoding="utf-8")
            old = Child(path, migrated_database, redis_client)
            assert provider.received.wait(10), "Positive control: provider must receive HTTP first"
            if change == "takeover":
                lease.update(leased_by="new-worker", lease_token=str(uuid4()), attempt=2)
                with psycopg.connect(migrated_database["owner_url"]) as conn:
                    conn.execute(
                        "UPDATE runtime.jobs SET leased_by=%s,lease_token=%s,attempt=2 WHERE id=%s",
                        (lease["leased_by"], lease["lease_token"], job),
                    )
                data["receipt"]["lease"] = lease
                path.write_text(json.dumps(data), encoding="utf-8")
                replacement = Child(path, migrated_database, redis_client)
                assert json.loads(replacement.wait("RESULT:"))["outcome"] == "unknown"
            elif change == "logout":
                assert redis_client.delete(f"auth:session:{data['principal']['session_id']}") == 1
            provider.release.set()
            outcome = json.loads(old.wait("RESULT:"))["outcome"]
            assert outcome == ("unknown" if change == "storage_outage" else "denied")
            assert len(provider.calls) == 1
            state = row(migrated_database, request_id)
            assert state[1] == ("unknown" if change == "storage_outage" else "settled")
            assert state[8] == (0 if change == "storage_outage" else 1)
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                run_state = conn.execute(
                    "SELECT r.status,r.output_ref,j.status,j.closed_reason FROM runtime.runs r JOIN runtime.jobs j ON j.run_id=r.id WHERE r.id=%s",
                    (scope["run_id"],),
                ).fetchone()
                if change != "logout":
                    assert run_state == ("failed", None, "dead", "outcome_unknown")
                    assert (
                        conn.execute(
                            "SELECT count(*) FROM runtime.run_events WHERE run_id=%s AND event_type='run.failed'",
                            (scope["run_id"],),
                        ).fetchone()[0]
                        == 1
                    )
                    assert (
                        conn.execute(
                            "SELECT count(*) FROM governance.audit_events WHERE resource_id=%s AND action='run.failed'",
                            (str(scope["run_id"]),),
                        ).fetchone()[0]
                        == 1
                    )
                    assert (
                        conn.execute(
                            "SELECT count(*) FROM integration.outbox_events WHERE aggregate_id=%s",
                            (str(scope["run_id"]),),
                        ).fetchone()[0]
                        == 1
                    )
                else:
                    assert run_state[0:2] == ("running", None)
                assert (
                    conn.execute(
                        "SELECT count(*) FROM runtime.graph_checkpoints WHERE run_id=%s",
                        (scope["run_id"],),
                    ).fetchone()[0]
                    == 0
                )
        finally:
            provider.release.set()
            if old:
                old.close()
            if replacement:
                replacement.close()
            provider.close()
            redis_client.close()
