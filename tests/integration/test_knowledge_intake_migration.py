"""0013 -> 0014 compatibility and duplicate preflight; fresh owned databases only."""

import shutil
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from run_migrations import MigrationExecutionError, run_migrations


@pytest.mark.integration
@pytest.mark.parametrize("duplicates", [False, True])
def test_upgrade_preserves_legacy_provenance_and_blocks_ambiguous_jobs(
    isolated_database, tmp_path, duplicates
):
    root = Path(__file__).resolve().parents[2]
    old = tmp_path / "migrations"
    old.mkdir()
    for source in sorted((root / "database/migrations").glob("*.sql")):
        if source.name < "0014":
            shutil.copyfile(source, old / source.name)
    url = isolated_database["owner_url"]
    run_migrations(url, old)
    tenant, workspace, base, document = [uuid4() for _ in range(4)]
    versions = [uuid4() for _ in range(3)]
    with psycopg.connect(url) as c:
        c.execute(
            "INSERT INTO iam.tenants(id,slug,name) VALUES(%s,'legacy-tenant','Fixture')", (tenant,)
        )
        c.execute(
            "INSERT INTO iam.workspaces(tenant_id,id,slug,name) VALUES(%s,%s,'legacy-ws','Fixture')",
            (tenant, workspace),
        )
        c.execute(
            "INSERT INTO knowledge.bases(tenant_id,workspace_id,id,slug,name) VALUES(%s,%s,%s,'legacy-base','Fixture')",
            (tenant, workspace, base),
        )
        c.execute(
            "INSERT INTO knowledge.documents(tenant_id,workspace_id,id,base_id,title) VALUES(%s,%s,%s,%s,'Fixture')",
            (tenant, workspace, document, base),
        )
        for ordinal, (version, status) in enumerate(
            zip(versions, ("draft", "published", "superseded"), strict=True), 1
        ):
            c.execute(
                """INSERT INTO knowledge.document_versions(tenant_id,workspace_id,id,document_id,version,object_key,checksum_sha256,status,published_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s='published' THEN now() ELSE NULL END)""",
                (
                    tenant,
                    workspace,
                    version,
                    document,
                    ordinal,
                    f"legacy/{version}",
                    "a" * 64,
                    status,
                    status,
                ),
            )
        if duplicates:
            for _ in range(2):
                c.execute(
                    "INSERT INTO knowledge.ingestion_jobs(tenant_id,workspace_id,document_version_id) VALUES(%s,%s,%s)",
                    (tenant, workspace, versions[0]),
                )
    if duplicates:
        with pytest.raises(MigrationExecutionError, match="Ambiguous legacy active ingestion jobs"):
            run_migrations(url, root / "database/migrations")
        with psycopg.connect(url) as c:
            assert c.execute(
                "SELECT count(*) FROM information_schema.columns WHERE table_schema='knowledge' AND table_name='document_versions' AND column_name='upload_key'"
            ).fetchone() == (0,)
            assert c.execute(
                "SELECT count(*) FROM public.schema_migrations WHERE version='0014'"
            ).fetchone() == (0,)
            assert c.execute("SELECT count(*) FROM knowledge.ingestion_jobs").fetchone() == (2,)
    else:
        for source in sorted((root / "database/migrations").glob("*.sql")):
            if "0014" <= source.name < "0018":
                shutil.copyfile(source, old / source.name)
        assert run_migrations(url, old) == ["0014", "0015", "0016", "0017"]
        assert run_migrations(url, root / "database/migrations") == [
            "0018",
            "0019",
            "0020",
            "0021",
            "0022",
            "0023",
            "0024",
        ]
        with psycopg.connect(url) as c:
            rows = c.execute(
                "SELECT status,base_id,upload_key,uploader_id,profile_sha256,receipt_phase FROM knowledge.document_versions ORDER BY version"
            ).fetchall()
            assert rows == [
                (status, base, None, None, None, None)
                for status in ("draft", "published", "superseded")
            ]
            assert c.execute(
                "SELECT revision,deletion_epoch,publication_suspended,purge_claim_id FROM knowledge.documents"
            ).fetchone() == (1, 0, False, None)
            assert c.execute(
                "SELECT count(*) FROM knowledge.document_versions WHERE active_ingestion_job_id IS NOT NULL"
            ).fetchone() == (0,)
            assert c.execute(
                "SELECT count(*) FROM governance.retention_policies WHERE data_class='knowledge_content'"
            ).fetchone() == (0,)
            with pytest.raises(
                psycopg.errors.CheckViolation, match="New intake must reserve first"
            ):
                c.execute(
                    """INSERT INTO knowledge.document_versions(tenant_id,workspace_id,document_id,base_id,version,object_key,checksum_sha256)
                    VALUES(%s,%s,%s,%s,4,'legacy-insert-not-allowed',%s)""",
                    (tenant, workspace, document, base, "b" * 64),
                )
