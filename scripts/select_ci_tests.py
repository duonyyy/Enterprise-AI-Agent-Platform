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
        "database/test_migration_runner.py",
        "database/test_rls_requires_context.py",
        "database/test_immutability.py",
        "knowledge/intake/test_migration.py",
        "runtime/recovery/test_receipt_migration.py",
        "database/test_execution_grant_migration_preflight.py",
    ),
    "auth": (
        "identity/test_oidc_session.py",
        "identity/test_redis_revocation.py",
        "workspaces/test_invitation_acceptance.py",
        "workspaces/test_invitation_handoff_cleanup.py",
        "workspaces/test_bootstrap.py",
        "workspaces/test_invitation_delivery.py",
        "workspaces/test_rbac.py",
    ),
    "agents": (
        "agents/test_draft_crud.py",
        "agents/test_publish.py",
        "agents/test_tool_registry.py",
        "agents/test_publication_repository.py",
        "agents/test_publication_authority.py",
    ),
    "models": (
        "model_gateway/test_budget_ledger.py",
        "model_gateway/test_pipeline.py",
        "model_gateway/test_scope_isolation.py",
    ),
    "runs": (
        "runtime/execution/test_admission.py",
        "runtime/execution/test_tool_approval.py",
        "runtime/execution/test_tool_dispatcher.py",
        "runtime/execution/test_tool_draft_sink.py",
        "runtime/cancellation/test_recovery.py",
        "runtime/execution/test_run_data.py",
        "runtime/events/test_authority_and_delivery.py",
        "runtime/events/test_streaming.py",
        "runtime/execution/test_retention.py",
    ),
    "worker": (
        "runtime/execution/test_worker_lease_and_authority.py",
        "knowledge/processing/test_queue_fencing.py",
        "runtime/checkpoints/test_langgraph_persistence.py",
        "runtime/execution/test_langgraph_data.py",
        "knowledge/compaction/test_activation.py",
        "knowledge/compaction/test_artifact_store.py",
        "knowledge/compaction/test_fenced_store.py",
        "knowledge/compaction/test_runtime_boundary.py",
        "knowledge/compaction/test_checkpoint_recovery.py",
    ),
    "knowledge": (
        "knowledge/intake/test_uploads.py",
        "knowledge/intake/test_authority.py",
        "knowledge/retrieval/test_agent_binding_authority.py",
        "knowledge/intake/test_processing_admission.py",
    ),
}

# Explicit inventory: a new test cannot silently enter this manual-only category.
MANUAL_TESTS = frozenset(
    {
        "runtime/recovery/test_compaction_after_restart.py",
        "knowledge/compaction/test_local_qwen_context.py",
        "knowledge/indexing/test_index_publication.py",
        "knowledge/indexing/test_publication_events.py",
        "knowledge/indexing/test_backlog_and_fault_recovery.py",
        "agents/test_publish_receipt_restore.py",
        "knowledge/indexing/test_e5_embedding.py",
        "knowledge/indexing/test_e5_adapter.py",
        "workspaces/test_invitation_browser.py",
        "workspaces/test_rbac_browser.py",
        "runtime/execution/test_studio_run_browser.py",
        "model_gateway/test_crash_recovery.py",
        "model_gateway/test_database_outage.py",
        "model_gateway/test_live_provider.py",
        "knowledge/indexing/test_object_vector_durability.py",
        "database/test_backup_restore.py",
        "runtime/recovery/test_fenced_failure.py",
        "runtime/recovery/test_gateway_receipt_replay.py",
        "model_gateway/test_ledger_receipt_atomicity.py",
        "runtime/recovery/test_receipt_process_recovery.py",
        "runtime/recovery/test_receipt_storage.py",
        "runtime/recovery/test_worker_recovery.py",
        "runtime/cancellation/test_result_cancellation.py",
        "workspaces/test_invitation_concurrency.py",
        "knowledge/processing/test_authority_and_persistence.py",
        "knowledge/processing/test_content_guards.py",
        "knowledge/processing/text/test_sandbox.py",
        "knowledge/processing/text/test_worker.py",
        "knowledge/processing/text/test_tokenizer.py",
        "knowledge/processing/office/test_sandbox.py",
        "knowledge/processing/office/test_worker.py",
        "knowledge/processing/pdf/test_native_parser.py",
        "knowledge/processing/pdf/test_tokenizer.py",
        "knowledge/processing/pdf/test_worker.py",
        "knowledge/processing/ocr/test_best_language_assets.py",
        "knowledge/processing/ocr/test_fast_language_assets.py",
        "knowledge/processing/ocr/test_sandbox.py",
        "knowledge/processing/ocr/test_tokenizer.py",
        "knowledge/processing/ocr/test_admission.py",
        "knowledge/processing/ocr/test_authority_barriers.py",
        "database/test_redis_fixture_cleanup.py",
        "knowledge/processing/ocr/test_worker.py",
        "knowledge/processing/ocr/test_storage_outage.py",
        "knowledge/processing/ocr/test_pdf_renderer.py",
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
        if path.startswith(INTEGRATION) and relative.name.startswith("test_"):
            name = relative.relative_to(INTEGRATION).as_posix()
            owners = {area for area, suite in PR_SUITES.items() if name in suite}
            if owners:
                areas.update(owners)
                continue
            # Manual tests still demand PR regressions, but their heavy execution
            # belongs to ci-full. Inventory validation catches unclassified tests.
        elif path.startswith(("tests/contract/", "tests/unit/")):
            if (
                relative.name.startswith("test_")
                and path != "tests/contract/platform/test_ci_test_selection.py"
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
