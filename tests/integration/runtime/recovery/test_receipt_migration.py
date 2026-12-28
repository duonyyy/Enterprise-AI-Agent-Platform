"""Owned-Postgres checks for the 07-C migration foundation."""

from __future__ import annotations

from pathlib import Path

import psycopg
import pytest
from run_migrations import discover_migration_files, run_migrations


@pytest.mark.integration
def test_receipt_migration_upgrades_owned_database(isolated_database):
    """A real upgrade applies 0013 without adding a domain table or bypassing RLS."""
    url = isolated_database["owner_url"]
    applied = run_migrations(url)
    assert "0013" in applied
    assert applied == [
        migration.version
        for migration in discover_migration_files(
            Path(__file__).resolve().parents[4] / "database/migrations"
        )
    ]
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            """
            SELECT table_schema, count(*) FROM information_schema.tables
            WHERE table_schema IN ('iam','catalog','knowledge','runtime','integration','governance','ops')
              AND table_type='BASE TABLE' GROUP BY table_schema
            """
        ).fetchall()
        assert sum(count for _, count in rows) == 63
        policies = conn.execute(
            """
            SELECT relrowsecurity, relforcerowsecurity
            FROM pg_class WHERE oid='ops.model_attempts'::regclass
            """
        ).fetchone()
        assert policies == (True, True)
        constraints = conn.execute(
            """
            SELECT conname FROM pg_constraint
            WHERE conname IN ('chk_step_model_identity','fk_step_model_attempt',
                'chk_model_response_receipt','chk_run_output_shape',
                'fk_message_run','fk_run_output_message')
            """
        ).fetchall()
        assert len(constraints) == 6
        triggers = conn.execute(
            """
            SELECT tgname FROM pg_trigger
            WHERE NOT tgisinternal AND tgname IN
                ('trg_guard_model_response_receipt','trg_guard_run_output_immutable')
            """
        ).fetchall()
        assert len(triggers) == 2
    assert run_migrations(url) == []


@pytest.mark.integration
def test_0013_upgrade_preserves_legacy_active_and_terminal_runs(
    isolated_database, tmp_path, monkeypatch
):
    import shutil

    from tests.integration.model_gateway import pipeline_fixture as fixture
    from tests.integration.runtime.recovery.test_gateway_receipt_replay import NoRedis

    monkeypatch.setattr(fixture.redis.Redis, "from_url", lambda *_: NoRedis())
    old_chain = tmp_path / "through0012"
    old_chain.mkdir()
    for migration in (Path(__file__).resolve().parents[4] / "database/migrations").glob("*.sql"):
        if int(migration.name[:4]) <= 12:
            shutil.copyfile(migration, old_chain / migration.name)
    url = isolated_database["owner_url"]
    assert run_migrations(url, old_chain)[-1] == "0012"
    scope = fixture._seed_scope(url)
    with psycopg.connect(url) as conn:
        for status in ("running", "succeeded", "failed", "cancelled", "timed_out"):
            conn.execute(
                """INSERT INTO runtime.runs
                (tenant_id,workspace_id,agent_version_id,initiated_by,external_request_key,
                 status,started_at,finished_at,execution_deadline_at)
                SELECT tenant_id,workspace_id,agent_version_id,initiated_by,gen_random_uuid()::text,
                       %s,now(),CASE WHEN %s='running' THEN NULL ELSE now() END,
                       now()+interval '1 minute' FROM runtime.runs WHERE id=%s""",
                (status, status, scope["run_id"]),
            )
        before = conn.execute(
            "SELECT id,status,started_at,finished_at,execution_deadline_at FROM runtime.runs ORDER BY id"
        ).fetchall()
    expected = [
        migration.version
        for migration in discover_migration_files(
            Path(__file__).resolve().parents[4] / "database/migrations"
        )
        if migration.seq >= 13
    ]
    assert run_migrations(url) == expected
    with psycopg.connect(url) as conn:
        assert (
            conn.execute(
                "SELECT id,status,started_at,finished_at,execution_deadline_at FROM runtime.runs ORDER BY id"
            ).fetchall()
            == before
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM runtime.runs WHERE output_ref IS NOT NULL OR output_message_id IS NOT NULL"
            ).fetchone()[0]
            == 0
        )
