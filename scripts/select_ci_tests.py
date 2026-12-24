"""Select bounded PR integration suites; full acceptance stays an explicit workflow.

Every integration module must be classified. Unknown source paths broaden the
PR suite; invalid Git ranges fail instead of silently selecting zero tests.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = "tests/integration/"
PR_SUITES: dict[str, tuple[str, ...]] = {
    "database": (
        "test_migration_runner.py",
        "test_rls_requires_context.py",
        "test_immutability.py",
        "test_knowledge_intake_migration.py",
        "test_step07c_migration.py",
        "test_step07d_migration_preflight.py",
    ),
    "auth": (
        "test_oidc_e2e_real_postgres.py",
        "test_redis_revocation.py",
        "test_invitation_acceptance_real_postgres_redis.py",
        "test_invitation_handoff_cleanup_redis.py",
        "test_workspace_bootstrap_real_postgres.py",
        "test_workspace_invitations_real_postgres_smtp.py",
        "test_workspace_rbac_real_postgres_redis.py",
    ),
    "agents": (
        "test_agent_draft_crud_real_postgres.py",
        "test_agent_publish_real_postgres.py",
        "test_agent_repository_fixes_real_postgres.py",
    ),
    "models": (
        "test_model_budget_ledger_real_postgres.py",
        "test_model_gateway_pipeline.py",
        "test_model_gateway_security_isolation.py",
    ),
    "runs": (
        "test_run_admission_real_postgres.py",
        "test_run_cancel_recovery_real_postgres.py",
        "test_run_data_real_postgres_minio.py",
        "test_run_events_lifecycle_regressions.py",
        "test_run_events_sse_real_tcp.py",
        "test_run_retention_regressions.py",
    ),
    "worker": (
        "test_worker_lease_and_authority_real_postgres.py",
        "test_step08c1_worker_boundary.py",
        "test_langgraph_checkpoints_real_postgres.py",
        "test_langgraph_execution_data_real.py",
    ),
    "knowledge": (
        "test_knowledge_intake.py",
        "test_knowledge_intake_security.py",
        "test_step08c1_admission_boundary.py",
    ),
}

# Explicit inventory: a new test cannot silently enter this manual-only category.
MANUAL_TESTS = frozenset(
    {
        "test_knowledge_index_publish_real.py",
        "test_knowledge_publication_kafka_real.py",
        "test_knowledge_reliability_real.py",
        "test_agent_receipt_restore_real_postgres.py",
        "test_e5_embedding.py",
        "test_e5_real_adapter.py",
        "test_invitation_acceptance_browser_e2e.py",
        "test_workspace_rbac_browser_e2e.py",
        "test_studio_run_browser_e2e.py",
        "test_model_gateway_crash_recovery.py",
        "test_model_gateway_database_outage.py",
        "test_model_gateway_live_provider.py",
        "test_object_vector_durability.py",
        "test_storage_durability_and_recovery.py",
        "test_step07c_fenced_failure.py",
        "test_step07c_gateway_recovery.py",
        "test_step07c_ledger_receipt.py",
        "test_step07c_process_recovery.py",
        "test_step07c_receipt_minio.py",
        "test_step07c_worker_recovery.py",
        "test_step07d_result_cancel.py",
        "test_workspace_invitations_concurrency_postgres.py",
        "test_step08c2_authority_persistence.py",
        "test_step08c2_processing_guards.py",
        "test_step08c2_text_sandbox.py",
        "test_step08c2_text_worker.py",
        "test_step08c2_tokenizer.py",
        "test_step08c3_office_sandbox.py",
        "test_step08c3_office_worker.py",
        "test_step08c4_native_pdf.py",
        "test_step08c4_pdf_tokenizer.py",
        "test_step08c4_worker_sql.py",
        "test_step08c5_best_assets.py",
        "test_step08c5_local_assets.py",
        "test_step08c5_ocr_sandbox.py",
        "test_step08c5_ocr_tokenizer.py",
        "test_step08c6_admission.py",
        "test_step08c6_barriers.py",
        "test_step08c6_fixture_cleanup.py",
        "test_step08c6_ocr_worker.py",
        "test_step08c6_outage.py",
        "test_step08c6_pdf_ocr.py",
    }
)

WEB_ROOTS = ("apps/studio-web/", "packages/")
WEB_FILES = {"package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "turbo.json"}
DOC_FILES = {
    "README.md",
    "README.vi.md",
    "CONTRIBUTING.md",
    "ARCHITECTURE.md",
    "AGENTS.md",
    "AGENT_CODING_RULES.md",
    "LICENSE",
    ".github/pull_request_template.md",
}


@dataclass(frozen=True)
class Selection:
    areas: tuple[str, ...]
    integration_tests: tuple[str, ...]
    web: bool
    docker: bool
    broad: bool
    full_required: bool
    reasons: tuple[str, ...]


def validate_inventory(root: Path = ROOT) -> None:
    pr = [name for suite in PR_SUITES.values() for name in suite]
    if len(pr) != len(set(pr)) or set(pr) & MANUAL_TESTS:
        raise ValueError("Integration test classification overlaps")
    directory = root / INTEGRATION
    discovered = {p.relative_to(directory).as_posix() for p in directory.rglob("test_*.py")}
    classified = set(pr) | MANUAL_TESTS
    if discovered != classified:
        raise ValueError(
            f"Update CI test classification: unclassified={sorted(discovered - classified)}, "
            f"missing={sorted(classified - discovered)}"
        )


def select_tests(paths: Sequence[str], *, initial: bool = False) -> Selection:
    areas: set[str] = set()
    reasons: set[str] = set()
    web = docker = broad = full = initial
    if initial:
        reasons.add("initial_push")
    for raw in paths:
        path = raw.replace("\\", "/")
        relative = PurePosixPath(path)
        if relative.is_absolute() or ".." in relative.parts or ":" in path or not path:
            raise ValueError("Invalid changed path")
        if path in DOC_FILES or path.startswith(("docs/", ".github/ISSUE_TEMPLATE/")):
            continue
        if path.startswith(WEB_ROOTS) or path in WEB_FILES:
            web = True
            docker |= path in WEB_FILES or path.endswith("Dockerfile")
            if "/agents/" in path:
                areas.add("agents")
            elif "/workspaces/" in path or "/auth/" in path:
                areas.add("auth")
            continue
        if path.startswith("tests/integration/test_"):
            name = relative.name
            owners = {area for area, suite in PR_SUITES.items() if name in suite}
            if owners:
                areas.update(owners)
                continue
            # Manual tests still demand PR regressions, but their heavy execution
            # belongs to ci-full. Inventory validation catches unclassified tests.
        elif path.startswith(("tests/contract/", "tests/unit/")):
            if (
                relative.name.startswith("test_")
                and path != "tests/contract/test_ci_test_selection.py"
            ):
                continue  # These suites always run on every PR.
        elif path.startswith("apps/control-api/src/control_api/modules/"):
            module = path.split("/")[5]
            mapped = {
                "agents": {"agents", "worker"},
                "models": {"models", "agents", "worker"},
                "knowledge": {"knowledge", "worker"},
                "identity": {"auth", "agents", "models", "runs", "worker", "knowledge"},
                "workspaces": {"auth", "agents", "models", "runs", "worker", "knowledge"},
            }
            if module in mapped:
                areas.update(mapped[module])
                full = True
                continue
        elif path.startswith("apps/jobs-worker/src/jobs_worker/"):
            areas.update(("worker", "runs", "knowledge"))
            if relative.name in {"invitation_consumer.py", "smtp_adapter.py", "main.py"}:
                areas.add("auth")
            full = True
            continue
        elif path.startswith("apps/agent-runtime/src/agent_runtime/"):
            section = path.split("/")[4]
            if section == "llm":
                areas.update(("models", "worker"))
            elif section == "knowledge":
                areas.update(("knowledge", "models", "worker"))
            else:
                # Runtime auth, persistence, execution and facades share trust
                # and transaction boundaries across the integration groups.
                broad = True
            full = True
            continue
        elif path.startswith("apps/") and "/tests/" in path:
            if path.startswith("apps/jobs-worker/"):
                areas.update(("worker", "knowledge", "auth"))
            elif path.startswith("apps/agent-runtime/"):
                areas.update(("runs", "worker", "models"))
            else:
                areas.update(("auth", "agents", "models", "knowledge"))
            continue
        # Shared code, migrations, dependencies, fixture helpers, CI and unknown
        # paths use every PR integration group rather than guessing a narrow set.
        broad = full = True
        web |= path.startswith(("contracts/", ".github/workflows/"))
        docker |= (
            path.startswith(("infra/", "database/", ".github/workflows/"))
            or relative.name in {"Dockerfile", "pyproject.toml", "uv.lock", ".dockerignore"}
            or path
            in {
                "scripts/run_migrations.py",
                "scripts/validate_database_schema.py",
            }
        )
        reasons.add("shared_or_unmapped:" + path)
    if broad:
        areas.update(PR_SUITES)
    tests = tuple(sorted(INTEGRATION + name for area in areas for name in PR_SUITES[area]))
    return Selection(tuple(sorted(areas)), tests, web, docker, broad, full, tuple(sorted(reasons)))


def changed_paths(base: str, head: str, event: str, root: Path = ROOT) -> tuple[str, ...]:
    for revision in (base, head):
        if not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("A full 40-character Git commit SHA is required")
        subprocess.run(
            ["git", "cat-file", "-e", revision + "^{commit}"],
            cwd=root,
            check=True,
            capture_output=True,
        )
    if event == "pull_request":
        base = subprocess.check_output(
            ["git", "merge-base", base, head],
            cwd=root,
            text=True,
        ).strip()
    elif event != "push":
        raise ValueError("Unsupported GitHub event")
    result = subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"],
        cwd=root,
    )
    return tuple(p.decode("utf-8") for p in result.split(b"\0") if p)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--event", required=True, choices=("push", "pull_request"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    validate_inventory()
    initial = args.event == "push" and args.base == "0" * 40
    # Even an initial push must name an actual commit, not an invalid ref.
    files = changed_paths(args.head if initial else args.base, args.head, args.event)
    selection = select_tests(files, initial=initial)
    report = {
        "base_sha": args.base,
        "head_sha": args.head,
        "event": args.event,
        "changed_paths": files,
        **asdict(selection),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.github_output:
        values = {
            "web": str(selection.web).lower(),
            "docker": str(selection.docker).lower(),
            "integration": str(bool(selection.integration_tests)).lower(),
            "full_required": str(selection.full_required).lower(),
            "integration_tests": json.dumps(selection.integration_tests),
        }
        with args.github_output.open("a", encoding="utf-8") as stream:
            stream.writelines(f"{key}={value}\n" for key, value in values.items())
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
