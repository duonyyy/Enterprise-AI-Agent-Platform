"""07-D regression: exercise both legacy 0011 hard stops in owned PostgreSQL."""

from contextlib import closing
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from run_migrations import MigrationExecutionError, run_migrations

from tests.integration.runtime.cancellation.result_support import record_owned

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("legacy", ["duplicate", "undrained"])
def test_0011_preflight_rejects_legacy_jobs_without_deleting_data(
    isolated_database, tmp_path, legacy
):
    record_owned(
        "postgres_fixture",
        "started",
        container_id=isolated_database["container_id"],
        marker=isolated_database["run_id"],
    )
    canonical = Path(__file__).resolve().parents[3] / "database/migrations"
    earlier = tmp_path / "migrations"
    earlier.mkdir()
    for source in canonical.glob("*.sql"):
        if source.name[:4] <= "0010":
            (earlier / source.name).write_bytes(source.read_bytes())
    run_migrations(isolated_database["owner_url"], earlier)
    tenant, workspace, user, agent, version, run = (uuid4() for _ in range(6))
    with closing(psycopg.connect(isolated_database["owner_url"])) as conn, conn:
        conn.execute(
            "INSERT INTO iam.tenants(id,slug,name) VALUES(%s,%s,'owned-preflight')",
            (tenant, "owned-" + tenant.hex[:16]),
        )
        conn.execute(
            "INSERT INTO iam.workspaces(tenant_id,id,slug,name) VALUES(%s,%s,'owned','owned')",
            (tenant, workspace),
        )
        conn.execute(
            "INSERT INTO iam.users(id,issuer,subject) VALUES(%s,'owned-preflight',%s)",
            (user, str(user)),
        )
        conn.execute(
            "INSERT INTO catalog.agents(tenant_id,workspace_id,id,slug,display_name) VALUES(%s,%s,%s,'owned','owned')",
            (tenant, workspace, agent),
        )
        conn.execute(
            "INSERT INTO catalog.agent_versions(tenant_id,workspace_id,id,agent_id,version,schema_version,frozen_spec,bundle_manifest,bundle_sha256,published_by) VALUES(%s,%s,%s,%s,1,'1.0','{}','{}',%s,%s)",
            (tenant, workspace, version, agent, "a" * 64, user),
        )
        conn.execute(
            "UPDATE catalog.agent_versions SET bindings_sealed_at=clock_timestamp() WHERE id=%s",
            (version,),
        )
        conn.execute(
            "INSERT INTO runtime.runs(tenant_id,workspace_id,id,agent_version_id,initiated_by) VALUES(%s,%s,%s,%s,%s)",
            (tenant, workspace, run, version, user),
        )
        for _ in range(2 if legacy == "duplicate" else 1):
            conn.execute(
                "INSERT INTO runtime.jobs(tenant_id,workspace_id,run_id,job_type,status,leased_by,leased_until) VALUES(%s,%s,%s,'run',%s,'owned-preflight',clock_timestamp()+interval '1 minute')",
                (tenant, workspace, run, "queued" if legacy == "duplicate" else "leased"),
            )
        before = conn.execute("SELECT id,status,run_id FROM runtime.jobs ORDER BY id").fetchall()
    with pytest.raises(MigrationExecutionError) as failure:
        run_migrations(isolated_database["owner_url"], canonical)
    assert getattr(failure.value.__cause__, "sqlstate", None) == (
        "23505" if legacy == "duplicate" else "23514"
    )
    with psycopg.connect(isolated_database["owner_url"]) as conn:
        assert (
            conn.execute("SELECT id,status,run_id FROM runtime.jobs ORDER BY id").fetchall()
            == before
        )
        assert conn.execute(
            "SELECT count(*) FROM public.schema_migrations WHERE version>='0011'"
        ).fetchone() == (0,)
        assert conn.execute(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema='runtime' AND table_name='jobs' AND column_name='lease_token'"
        ).fetchone() == (0,)
