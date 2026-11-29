"""Contract and regression tests for scripts/validate_database_schema.py."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest


def _load_validator_module() -> ModuleType:
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "validate_database_schema.py"
    spec = importlib.util.spec_from_file_location("validate_database_schema", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _copy_migrations(tmp_path: Path) -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    src_dir = repo_root / "database" / "migrations"
    dst_dir = tmp_path / "migrations"
    shutil.copytree(src_dir, dst_dir)
    return dst_dir


def test_canonical_migrations_pass_module_and_cli() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    validator = _load_validator_module()
    errors = validator.validate_database_schema(repo_root / "database" / "migrations")
    assert errors == []

    result = subprocess.run(
        [sys.executable, "-B", str(repo_root / "scripts" / "validate_database_schema.py")],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "PASS static checks:" in result.stdout
    assert "reviewed 0002 content fingerprint" in result.stdout
    assert "reviewed 0003 content fingerprint" in result.stdout
    assert "reviewed 0004 content fingerprint" in result.stdout
    assert "reviewed 0006 content fingerprint" in result.stdout
    assert "reviewed 0007 content fingerprint" in result.stdout
    assert (
        "0003_restore_workspaces_rls.sql restores iam.workspaces tenant_isolation policy"
        in result.stdout
    )
    assert (
        "0004_identity_discovery_projection.sql defines narrow SECURITY DEFINER identity projections"
        in result.stdout
    )
    assert "0005_workspace_invitations.sql adds iam.workspace_invitations" in result.stdout
    assert (
        "0006_invitation_acceptance_projection.sql defines narrow SECURITY DEFINER invitation acceptance scope projection"
        in result.stdout
    )
    assert (
        "0007_agent_publish_receipts_and_binding_seals.sql adds catalog.agent_publish_receipts"
        in result.stdout
    )
    assert "0008_model_budget_ledger.sql adds durable workspace budget" in result.stdout
    assert "0010_run_queue_deadline_and_job_closure.sql adds run queue deadline" in result.stdout
    assert (
        "0011_run_execution_authority_and_fences.sql adds run execution authority" in result.stdout
    )
    assert "fail-closed RLS policy." not in result.stdout


def test_missing_migration_file_fails(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    (migrations_dir / "0002_fail_closed_rls.sql").unlink()

    errors = validator.validate_database_schema(migrations_dir)
    assert any(
        "Missing required canonical migration file: 0002_fail_closed_rls.sql" in e for e in errors
    )
    assert validator.main(["--migrations-dir", str(migrations_dir)]) == 1


def test_non_sequential_or_duplicate_migration_filename_fails(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    gap_name = f"{len(validator.EXPECTED_MIGRATIONS) + 2:04d}_unapproved.sql"
    (migrations_dir / gap_name).write_text("BEGIN;\nCOMMIT;\n", encoding="utf-8")

    errors = validator.validate_database_schema(migrations_dir)
    assert any("Non-sequential migration numbering" in e for e in errors)
    assert any("Unexpected unapproved migration files" in e for e in errors)


def test_run_receipt_guard_delta_cannot_be_silently_weakened(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    path = migrations_dir / "0009_run_admission_receipt_columns.sql"
    path.write_text(
        path.read_text(encoding="utf-8").replace("interval '30 days'", "interval '90 days'"),
        encoding="utf-8",
    )
    assert any(
        "reviewed receipt column guards" in e
        for e in validator.validate_database_schema(migrations_dir)
    )


def test_queue_deadline_guard_delta_cannot_be_silently_weakened(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    path = migrations_dir / "0010_run_queue_deadline_and_job_closure.sql"
    path.write_text(
        path.read_text(encoding="utf-8").replace("interval '24 hours'", "interval '48 hours'"),
        encoding="utf-8",
    )
    assert any(
        "reviewed queue deadline and job closure guards" in e
        for e in validator.validate_database_schema(migrations_dir)
    )


def test_execution_authority_guard_delta_cannot_be_silently_weakened(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    path = migrations_dir / "0011_run_execution_authority_and_fences.sql"
    path.write_text(
        path.read_text(encoding="utf-8").replace("interval '30 days'", "interval '60 days'"),
        encoding="utf-8",
    )
    assert any(
        "reviewed execution authority and fence guards" in e
        for e in validator.validate_database_schema(migrations_dir)
    )


def test_fenced_graph_checkpoints_guard_delta_cannot_be_silently_weakened(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    path = migrations_dir / "0012_fenced_graph_checkpoints.sql"
    path.write_text(
        path.read_text(encoding="utf-8").replace("16777216", "33554432"),
        encoding="utf-8",
    )
    assert any(
        "reviewed checkpoint store guards" in e
        for e in validator.validate_database_schema(migrations_dir)
    )


def test_missing_domain_table_fails(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    baseline_path = migrations_dir / "0001_baseline.sql"
    sql = baseline_path.read_text(encoding="utf-8")

    # Rename ops.eval_results to a non-canonical table name.
    corrupted = sql.replace("ops.eval_results", "ops.non_canonical_results")
    baseline_path.write_text(corrupted, encoding="utf-8")

    errors = validator.validate_database_schema(migrations_dir)
    assert any("Missing canonical tables" in e and "ops.eval_results" in e for e in errors)
    assert any(
        "Unexpected non-canonical tables" in e and "ops.non_canonical_results" in e for e in errors
    )


def test_forward_foreign_key_reference_fails(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    baseline_path = migrations_dir / "0001_baseline.sql"
    sql = baseline_path.read_text(encoding="utf-8")

    # Inject a forward reference from iam.tenants to ops.eval_runs (defined much later).
    target = "CREATE TABLE iam.tenants (\n    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),"
    replacement = (
        "CREATE TABLE iam.tenants (\n"
        "    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),\n"
        "    latest_eval_run_id uuid REFERENCES ops.eval_runs(id),"
    )
    assert target in sql
    baseline_path.write_text(sql.replace(target, replacement, 1), encoding="utf-8")

    errors = validator.validate_database_schema(migrations_dir)
    assert any("iam.tenants: forward reference to ops.eval_runs" in e for e in errors)


def test_missing_composite_unique_target_or_scope_column_fails(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    baseline_path = migrations_dir / "0001_baseline.sql"
    sql = baseline_path.read_text(encoding="utf-8")

    # Remove UNIQUE (tenant_id, id) from iam.workspaces, breaking composite FKs.
    target = "    UNIQUE (tenant_id, id),\n    UNIQUE (tenant_id, slug)"
    replacement = "    UNIQUE (tenant_id, slug)"
    assert target in sql
    baseline_path.write_text(sql.replace(target, replacement, 1), encoding="utf-8")

    errors = validator.validate_database_schema(migrations_dir)
    assert any("iam.workspaces: missing required UNIQUE (tenant_id, id)" in e for e in errors)
    assert any("target iam.workspaces missing UNIQUE/PK ['tenant_id', 'id']" in e for e in errors)


@pytest.mark.parametrize(
    ("needle", "expected_error_substring"),
    [
        (
            "ALTER TABLE ops.eval_results FORCE ROW LEVEL SECURITY;",
            "FORCE ROW LEVEL SECURITY mismatch",
        ),
        (
            (
                "CREATE TRIGGER immutable_row BEFORE UPDATE OR DELETE ON governance.audit_events "
                "FOR EACH ROW EXECUTE FUNCTION governance.reject_immutable_mutation();"
            ),
            "Immutable trigger mismatch",
        ),
        (
            (
                "CREATE TRIGGER guard_document_version_before_update BEFORE UPDATE ON knowledge.document_versions "
                "FOR EACH ROW EXECUTE FUNCTION governance.guard_document_version();"
            ),
            "Missing or duplicate guard_document_version_before_update trigger",
        ),
    ],
)
def test_missing_rls_or_immutability_trigger_fails(
    tmp_path: Path, needle: str, expected_error_substring: str
) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    baseline_path = migrations_dir / "0001_baseline.sql"
    sql = baseline_path.read_text(encoding="utf-8")
    assert needle in sql
    baseline_path.write_text(sql.replace(needle, "", 1), encoding="utf-8")

    errors = validator.validate_database_schema(migrations_dir)
    assert any(expected_error_substring in e for e in errors)


def test_corrupted_fail_closed_rls_migration_fails(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    rls_path = migrations_dir / "0002_fail_closed_rls.sql"
    sql = rls_path.read_text(encoding="utf-8")

    corrupted = sql.replace(
        "COMMIT;",
        "-- reintroduce permissive IS NULL fallback\nCREATE TABLE ops.extra_bad (id uuid);\nCOMMIT;",
    )
    rls_path.write_text(corrupted, encoding="utf-8")

    errors = validator.validate_database_schema(migrations_dir)
    assert any("0002_fail_closed_rls.sql must not contain CREATE TABLE" in e for e in errors)
    assert any("differs from the reviewed authored SQL fingerprint" in e for e in errors)


def test_corrupted_restore_workspaces_rls_migration_fails(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    restore_path = migrations_dir / "0003_restore_workspaces_rls.sql"
    sql = restore_path.read_text(encoding="utf-8")

    corrupted = sql.replace(
        "COMMIT;",
        "CREATE TABLE ops.tampered_table (id uuid);\nCOMMIT;",
    )
    restore_path.write_text(corrupted, encoding="utf-8")

    errors = validator.validate_database_schema(migrations_dir)
    assert any("0003_restore_workspaces_rls.sql must not contain CREATE TABLE" in e for e in errors)
    assert any("differs from the reviewed authored SQL fingerprint" in e for e in errors)


def test_corrupted_identity_projection_migration_fails(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations_dir = _copy_migrations(tmp_path)
    projection_path = migrations_dir / "0004_identity_discovery_projection.sql"
    sql = projection_path.read_text(encoding="utf-8")

    corrupted = sql.replace(
        "REVOKE ALL ON FUNCTION iam.get_user_workspaces(uuid) FROM PUBLIC;",
        "CREATE TABLE iam.extra_session_table (id uuid);",
    )
    projection_path.write_text(corrupted, encoding="utf-8")

    errors = validator.validate_database_schema(migrations_dir)
    assert any(
        "0004_identity_discovery_projection.sql must not contain CREATE TABLE" in e for e in errors
    )
    assert any("differs from the reviewed authored SQL fingerprint" in e for e in errors)
    assert any("REVOKE ALL ON FUNCTION iam.get_user_workspaces FROM PUBLIC" in e for e in errors)


@pytest.mark.parametrize("wrapper", ["comment", "block", "string", "dollar"])
@pytest.mark.parametrize("kind", ["policy", "trigger"])
def test_inactive_security_declaration_does_not_count(
    tmp_path: Path, wrapper: str, kind: str
) -> None:
    validator = _load_validator_module()
    migrations = _copy_migrations(tmp_path)
    path = migrations / "0001_baseline.sql"
    sql = path.read_text(encoding="utf-8")
    if kind == "policy":
        needle = next(
            line
            for line in sql.splitlines()
            if line.startswith("CREATE POLICY tenant_isolation ON iam.workspaces ")
        )
        expected = "CREATE POLICY tenant_isolation mismatch"
    else:
        needle = (
            "CREATE TRIGGER immutable_row BEFORE UPDATE OR DELETE ON governance.audit_events "
            "FOR EACH ROW EXECUTE FUNCTION governance.reject_immutable_mutation();"
        )
        expected = "Immutable trigger mismatch"
    wrappers = {
        "comment": "-- " + needle,
        "block": "/* outer /* nested comment */ " + needle + " */",
        "string": "SELECT '" + needle.replace("'", "''") + "';",
        "dollar": "SELECT $hidden$" + needle + "$hidden$;",
    }
    assert needle in sql
    path.write_text(sql.replace(needle, wrappers[wrapper], 1), encoding="utf-8")
    assert any(expected in error for error in validator.validate_database_schema(migrations))


def test_changed_dynamic_policy_predicate_requires_review(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations = _copy_migrations(tmp_path)
    path = migrations / "0002_fail_closed_rls.sql"
    sql = path.read_text(encoding="utf-8")
    assert "AND workspace_id =" in sql
    path.write_text(sql.replace("AND workspace_id =", "OR workspace_id ="), encoding="utf-8")
    assert any(
        "differs from the reviewed authored SQL fingerprint" in error
        for error in validator.validate_database_schema(migrations)
    )
    assert validator.main(["--migrations-dir", str(migrations)]) == 1


def test_harmless_comments_and_quoted_ddl_are_not_executed(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations = _copy_migrations(tmp_path)
    for path in migrations.glob("*.sql"):
        sql = path.read_text(encoding="utf-8")
        sql = "-- CREATE TABLE ignored; IS NULL; SUPERUSER; BYPASSRLS\n" + sql
        path.write_text(sql, encoding="utf-8")
    baseline = migrations / "0001_baseline.sql"
    sql = baseline.read_text(encoding="utf-8")
    baseline.write_text(
        sql + "\nSELECT 'a''b -- /*';\nSELECT $text$CREATE TABLE ops.ignored(id uuid);$text$;\n",
        encoding="utf-8",
    )
    assert validator.validate_database_schema(migrations) == []


@pytest.mark.parametrize("suffix", ["/* open", "SELECT 'open;", 'SELECT "open;', "DO $x$ open"])
def test_unterminated_sql_span_is_rejected(tmp_path: Path, suffix: str) -> None:
    validator = _load_validator_module()
    migrations = _copy_migrations(tmp_path)
    path = migrations / "0001_baseline.sql"
    path.write_text(path.read_text(encoding="utf-8") + suffix, encoding="utf-8")
    assert any("Unterminated" in error for error in validator.validate_database_schema(migrations))


def test_transaction_marker_in_comment_does_not_count(tmp_path: Path) -> None:
    validator = _load_validator_module()
    migrations = _copy_migrations(tmp_path)
    path = migrations / "0001_baseline.sql"
    sql = path.read_text(encoding="utf-8")
    assert "COMMIT;" in sql
    path.write_text(sql.replace("COMMIT;", "-- COMMIT;"), encoding="utf-8")
    assert any(
        "explicit BEGIN; / COMMIT;" in e for e in validator.validate_database_schema(migrations)
    )


@pytest.mark.parametrize("clause", ["SUPERUSER", "BYPASSRLS", "PASSWORD 'fixture-only'"])
def test_direct_privileged_or_password_clause_is_rejected(tmp_path: Path, clause: str) -> None:
    validator = _load_validator_module()
    migrations = _copy_migrations(tmp_path)
    path = migrations / "0001_baseline.sql"
    sql = path.read_text(encoding="utf-8")
    path.write_text(sql + f"\nCREATE ROLE fixture_user LOGIN {clause};\n", encoding="utf-8")
    assert any("forbidden direct" in e for e in validator.validate_database_schema(migrations))


def test_workspace_invitations_migration_rejects_unapproved_table_or_missing_force_rls(
    tmp_path: Path,
) -> None:
    validator = _load_validator_module()
    migrations = _copy_migrations(tmp_path)
    inv_path = migrations / "0005_workspace_invitations.sql"
    original = inv_path.read_text(encoding="utf-8")

    inv_path.write_text(
        original.replace("COMMIT;", "CREATE TABLE iam.extra_inv (id uuid PRIMARY KEY);\nCOMMIT;"),
        encoding="utf-8",
    )
    assert any(
        "approved ADR-019 table" in e for e in validator.validate_database_schema(migrations)
    )

    inv_path.write_text(
        original.replace("ALTER TABLE iam.workspace_invitations FORCE ROW LEVEL SECURITY;", ""),
        encoding="utf-8",
    )
    assert any(
        "FORCE ROW LEVEL SECURITY" in e for e in validator.validate_database_schema(migrations)
    )


def test_model_budget_migration_rejects_permissive_rls_or_missing_attempt_invariant(
    tmp_path: Path,
) -> None:
    validator = _load_validator_module()
    migrations = _copy_migrations(tmp_path)
    path = migrations / "0008_model_budget_ledger.sql"
    original = path.read_text(encoding="utf-8")

    path.write_text(
        original.replace(
            "workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid",
            "workspace_id = NULLIF(current_setting('app.workspace_id', true), '')::uuid OR NULLIF(current_setting('app.workspace_id', true), '') IS NULL",
            1,
        ),
        encoding="utf-8",
    )
    assert any(
        "must fail closed" in error for error in validator.validate_database_schema(migrations)
    )

    path.write_text(
        original.replace("UNIQUE (tenant_id, workspace_id, reservation_id, attempt_number)", ""),
        encoding="utf-8",
    )
    assert any(
        "required accounting invariant" in error
        for error in validator.validate_database_schema(migrations)
    )


def test_invitation_acceptance_projection_rejects_table_creation_or_fingerprint_drift(
    tmp_path: Path,
) -> None:
    validator = _load_validator_module()
    migrations = _copy_migrations(tmp_path)
    proj_path = migrations / "0006_invitation_acceptance_projection.sql"
    original = proj_path.read_text(encoding="utf-8")

    proj_path.write_text(
        original.replace(
            "COMMIT;", "CREATE TABLE iam.extra_accept (id uuid PRIMARY KEY);\nCOMMIT;"
        ),
        encoding="utf-8",
    )
    errors = validator.validate_database_schema(migrations)
    assert any("must not contain CREATE TABLE" in e for e in errors)
    assert any("differs from the reviewed authored SQL fingerprint" in e for e in errors)

    proj_path.write_text(
        original.replace(
            "DROP FUNCTION IF EXISTS iam.resolve_invitation_accept_scope(uuid);",
            "-- removed drop",
        ),
        encoding="utf-8",
    )
    errors_missing_drop = validator.validate_database_schema(migrations)
    assert any("must DROP FUNCTION IF EXISTS" in e for e in errors_missing_drop)
