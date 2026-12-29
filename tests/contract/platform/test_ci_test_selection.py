"""CI must select relevant regressions without silently skipping changed areas."""

from __future__ import annotations

import ast
import json
import subprocess
import sys

import pytest
import yaml

from scripts.check_python_changes import changed_ranges
from scripts.select_ci_tests import (
    INTEGRATION,
    MANUAL_TESTS,
    PR_SUITES,
    ROOT,
    changed_paths,
    select_tests,
    validate_inventory,
)


@pytest.mark.parametrize(
    ("path", "required"),
    [
        (
            "apps/control-api/src/control_api/modules/agents/services/drafts.py",
            {"agents", "worker"},
        ),
        (
            "apps/control-api/src/control_api/modules/identity/services/session.py",
            {"auth", "runs", "agents"},
        ),
        (
            "apps/control-api/src/control_api/modules/workspaces/services/membership.py",
            {"auth", "knowledge", "worker"},
        ),
        (
            "apps/control-api/src/control_api/modules/models/services/budget.py",
            {"models", "agents"},
        ),
        (
            "apps/control-api/src/control_api/modules/knowledge/services/upload.py",
            {"knowledge", "worker"},
        ),
        ("apps/jobs-worker/src/jobs_worker/worker.py", {"worker", "runs", "knowledge"}),
        ("apps/jobs-worker/src/jobs_worker/invitation_consumer.py", {"auth", "worker"}),
        ("apps/agent-runtime/src/agent_runtime/llm/gateway.py", {"models", "worker"}),
        ("apps/agent-runtime/src/agent_runtime/knowledge/retrieval.py", {"knowledge", "models"}),
        ("apps/agent-runtime/src/agent_runtime/auth.py", {"auth", "runs", "worker"}),
    ],
)
def test_source_changes_select_owner_and_cross_module_regressions(path, required):
    plan = select_tests([path])
    assert required <= set(plan.areas)
    assert all(
        INTEGRATION + test in plan.integration_tests
        for area in required
        for test in PR_SUITES[area]
    )


@pytest.mark.parametrize(
    "path",
    [
        "libs/python/platform-common/src/platform_common/rls.py",
        "libs/python/agent-contracts/src/agent_contracts/agent_spec.py",
        "database/migrations/0099_reviewed.sql",
        "pyproject.toml",
        "uv.lock",
        "apps/jobs-worker/pyproject.toml",
        "contracts/openapi/control-plane.v2.yaml",
        "scripts/run_migrations.py",
        "scripts/select_ci_tests.py",
        "tests/integration/conftest.py",
        "tests/fixtures/docker_input_barrier.py",
        ".github/workflows/ci-python.yml",
        ".github/workflows/ci-full.yml",
        "new-unmapped-backend/component.py",
    ],
)
def test_shared_dependencies_unknown_paths_and_ci_changes_broaden_selection(path):
    plan = select_tests([path])
    assert plan.broad and plan.full_required
    assert set(plan.areas) == set(PR_SUITES)
    assert not {INTEGRATION + name for name in MANUAL_TESTS} & set(plan.integration_tests)


def test_docs_only_and_empty_changes_keep_integration_empty():
    for files in ([], ["README.md", "CONTRIBUTING.md", "docs/private-runbook.md"]):
        plan = select_tests(files)
        assert not plan.integration_tests and not plan.web and not plan.docker


def test_web_and_docker_changes_select_their_builds():
    assert select_tests(["apps/studio-web/src/app/page.tsx"]).web
    assert select_tests(["packages/ui/src/button.tsx"]).web
    assert select_tests(["pnpm-lock.yaml"]).web
    assert select_tests(["apps/jobs-worker/Dockerfile"]).docker
    assert select_tests(["infra/compose/docker-compose.dev.yml"]).docker
    assert select_tests(["scripts/run_migrations.py"]).docker
    assert select_tests(["scripts/validate_database_schema.py"]).docker
    assert {"agents"} <= set(select_tests(["apps/studio-web/src/app/agents/page.tsx"]).areas)


def test_initial_push_runs_broad_pr_suites_and_both_builds():
    plan = select_tests([], initial=True)
    assert plan.broad and plan.full_required and plan.web and plan.docker
    assert set(plan.areas) == set(PR_SUITES)


def test_multiple_areas_are_unioned_without_duplicate_test_invocations():
    plan = select_tests(
        [
            "apps/control-api/src/control_api/modules/agents/services/drafts.py",
            "apps/control-api/src/control_api/modules/models/services/budget.py",
        ]
    )
    assert {"agents", "worker", "models"} == set(plan.areas)
    assert len(plan.integration_tests) == len(set(plan.integration_tests))


def test_shared_test_helper_is_not_mistaken_for_an_always_run_test_module():
    plan = select_tests(["tests/unit/shared_fixtures.py"])
    assert plan.broad and plan.full_required


def test_changed_pr_integration_module_keeps_its_group():
    plan = select_tests([r"tests\integration\identity\test_redis_revocation.py"])
    assert plan.areas == ("auth",)
    assert INTEGRATION + "identity/test_oidc_session.py" in plan.integration_tests
    assert select_tests([INTEGRATION + "other/test_redis_revocation.py"]).broad


def test_changed_heavy_test_requires_full_acceptance_without_running_it_on_pr():
    path = INTEGRATION + "runtime/cancellation/test_result_cancellation.py"
    plan = select_tests([path])
    assert plan.broad and plan.full_required and "worker" in plan.areas
    assert path not in plan.integration_tests


def test_every_integration_module_is_explicitly_classified():
    validate_inventory()


@pytest.mark.parametrize(
    "new_module", ["test_new_unclassified.py", "nested/test_new_unclassified.py"]
)
def test_new_integration_module_cannot_be_silently_skipped(tmp_path, new_module):
    directory = tmp_path / INTEGRATION
    directory.mkdir(parents=True)
    for name in set(MANUAL_TESTS).union(*(set(s) for s in PR_SUITES.values())):
        module = directory / name
        module.parent.mkdir(parents=True, exist_ok=True)
        module.touch()
    unclassified = directory / new_module
    unclassified.parent.mkdir(exist_ok=True)
    unclassified.touch()
    with pytest.raises(ValueError, match="unclassified=.*test_new_unclassified"):
        validate_inventory(tmp_path)


@pytest.mark.parametrize("path", ["../outside.py", "/absolute.py", "C:/outside.py", ""])
def test_invalid_paths_are_not_treated_as_no_changes(path):
    with pytest.raises(ValueError, match="Invalid changed path"):
        select_tests([path])


def test_git_diff_uses_pr_merge_base_and_keeps_renames_and_deletions(tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    def commit():
        git("add", "--all")
        git("-c", "user.name=CI", "-c", "user.email=ci@example.invalid", "commit", "-qm", "fixture")
        return git("rev-parse", "HEAD")

    git("init", "-q", "--initial-branch=main")
    (tmp_path / "old-auth.py").write_text("auth\n")
    (tmp_path / "deleted-runtime.py").write_text("runtime\n")
    common = commit()
    (tmp_path / "README.md").write_text("base-only change\n")
    base = commit()
    git("checkout", "-qb", "feature", common)
    git("mv", "old-auth.py", "renamed-auth.py")
    (tmp_path / "deleted-runtime.py").unlink()
    head = commit()
    assert set(changed_paths(base, head, "pull_request", tmp_path)) == {
        "old-auth.py",
        "renamed-auth.py",
        "deleted-runtime.py",
    }
    assert "README.md" in changed_paths(base, head, "push", tmp_path)


def test_missing_commit_is_a_cli_error_not_an_empty_green_plan(tmp_path):
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    output = tmp_path / "selection.json"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/select_ci_tests.py"),
            "--base",
            "f" * 40,
            "--head",
            head,
            "--event",
            "pull_request",
            "--output",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert not output.exists()


def test_cli_writes_initial_push_commit_and_github_outputs(tmp_path):
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    output, github_output = tmp_path / "selection.json", tmp_path / "github-output"
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/select_ci_tests.py"),
            "--base",
            "0" * 40,
            "--head",
            head,
            "--event",
            "push",
            "--output",
            str(output),
            "--github-output",
            str(github_output),
        ],
        cwd=ROOT,
        capture_output=True,
        check=True,
    )
    plan = json.loads(output.read_text())
    values = dict(line.split("=", 1) for line in github_output.read_text().splitlines())
    assert plan["head_sha"] == head and plan["broad"]
    assert json.loads(values["integration_tests"]) == plan["integration_tests"]
    assert values["integration"] == values["full_required"] == "true"


def workflow(name):
    # BaseLoader preserves the YAML key 'on', which YAML 1.1 treats as a boolean.
    return yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)


def test_pr_always_runs_fast_suites_and_selected_integration_without_ocr_resources():
    config = workflow("ci-python.yml")
    assert config["env"]["HF_HUB_OFFLINE"] == "1"
    assert config["env"]["RUN_LIVE_MODEL_TESTS"] == "0"
    job = config["jobs"]["quick-tests"]
    assert job["if"] == "${{ !cancelled() }}"
    guard = job["steps"][0]
    assert "needs.changes.result" in guard["if"] and "exit 1" in guard["run"]
    steps = {s.get("name"): s for s in job["steps"] if "name" in s}
    fast = steps["Run Contract & Core Tests"]
    assert "if" not in fast
    for directory in (
        "tests/contract/",
        "tests/security/",
        "tests/unit/",
        "apps/jobs-worker/tests",
    ):
        assert directory in fast["run"]
    assert "tests/integration/" not in fast["run"]
    integration = config["jobs"]["integration-tests"]
    assert "quick-tests" not in integration["needs"]
    assert "integration-tests" not in job["needs"]
    selected = next(
        step
        for step in integration["steps"]
        if step.get("name") == "Run affected integration tests"
    )
    assert selected["env"]["SELECTED_INTEGRATION_TESTS"] == (
        "${{ needs.changes.outputs.integration_tests }}"
    )
    assert selected["if"] == "needs.changes.outputs.integration == 'true'"
    assert "check=True" in selected["run"] and "allowed" in selected["run"]
    assert "prepare_knowledge_ci.py" not in json.dumps(config)
    assert config["jobs"]["changes"]["steps"][0]["with"]["fetch-depth"] == "0"


@pytest.mark.parametrize("integration", ["true", "false"])
@pytest.mark.parametrize("docker", ["true", "false"])
def test_required_check_rejects_failed_or_unexpected_skips(integration, docker, monkeypatch):
    jobs = workflow("ci-python.yml")["jobs"]
    gate = jobs["contract-and-unit-tests"]
    assert gate["name"] == "Contract & Unit Test Suite"
    assert gate["if"] == "${{ !cancelled() }}"
    assert gate["steps"][0]["env"]["RESULTS"] == "${{ toJSON(needs) }}"
    script = gate["steps"][0]["run"].split("<<'PY'\n")[1].split("\nPY")[0]
    expected = {
        "changes": "success",
        "static-analysis": "success",
        "python-quality": "success",
        "source-security": "success",
        "quick-tests": "success",
        "integration-tests": "success" if integration == "true" else "skipped",
        "minio-image": "success" if "true" in (integration, docker) else "skipped",
    }
    assert set(gate["needs"]) == set(expected)
    results = {key: {"result": value} for key, value in expected.items()}
    results["changes"]["outputs"] = {"integration": integration, "docker": docker}

    def check():
        monkeypatch.setenv("RESULTS", json.dumps(results))
        subprocess.run([sys.executable, "-I", "-S", "-c", script], check=True, capture_output=True)

    check()
    for key, value in expected.items():
        for bad in {"failure", "cancelled", "skipped", "success"} - {value}:
            results[key]["result"] = bad
            with pytest.raises(subprocess.CalledProcessError):
                check()
        results[key]["result"] = value
    results["changes"]["outputs"].pop("integration")
    with pytest.raises(subprocess.CalledProcessError):
        check()


def test_minio_is_built_once_and_verified_by_both_consumers():
    action = yaml.load(
        (ROOT / ".github/actions/build-minio/action.yml").read_text(), Loader=yaml.BaseLoader
    )
    build = next(s for s in action["runs"]["steps"] if "cache-from" in s.get("with", {}))
    assert build["with"]["context"] == "infra/minio"
    assert build["with"]["cache-from"].startswith("type=gha,")
    assert "mode=max" in build["with"]["cache-to"]
    for name in ("ci-python.yml", "ci-full.yml"):
        config = workflow(name)
        assert json.dumps(config).count("./.github/actions/build-minio") == 1
        assert "build minio control-api" not in json.dumps(config)
    jobs = workflow("ci-python.yml")["jobs"]
    assert jobs["minio-image"]["if"] == (
        "needs.changes.outputs.integration == 'true' || needs.changes.outputs.docker == 'true'"
    )
    for key in ("integration-tests", "docker-compose-gate"):
        assert "minio-image" in jobs[key]["needs"]
        steps = jobs[key]["steps"]
        verify = next(s for s in steps if s.get("name") == "Verify shared MinIO image")
        assert "docker load" in verify["run"] and "docker image inspect" in verify["run"]
        assert verify["env"]["EXPECTED_ID"] == "${{ needs.minio-image.outputs.image_id }}"


def test_image_scan_runs_only_after_full_acceptance_build():
    pr_jobs = workflow("ci-python.yml")["jobs"]
    assert "./.github/actions/scan-images" not in json.dumps(pr_jobs)
    assert any(
        step.get("uses") == "./.github/actions/scan-source"
        for step in pr_jobs["source-security"]["steps"]
    )
    docker_steps = pr_jobs["docker-compose-gate"]["steps"]
    assert any("config --quiet" in step.get("run", "") for step in docker_steps)
    build_command = "build control-api agent-runtime jobs-worker"
    assert any(build_command in step.get("run", "") for step in docker_steps)

    steps = workflow("ci-full.yml")["jobs"]["full-acceptance"]["steps"]
    build = next(i for i, step in enumerate(steps) if build_command in step.get("run", ""))
    scans = [step for step in steps if step.get("uses") == "./.github/actions/scan-images"]
    assert len(scans) == 1
    assert steps.index(scans[0]) > build
    assert "if" not in scans[0]
    assert "continue-on-error" not in scans[0]


def test_full_acceptance_is_manual_and_binds_checkout_and_evidence_to_exact_sha():
    config = workflow("ci-full.yml")
    assert set(config["on"]) == {"workflow_dispatch"}
    assert config["permissions"] == {"contents": "read"}
    job = config["jobs"]["full-acceptance"]
    assert job["runs-on"] == "ubuntu-24.04"
    assert job["steps"][0]["with"]["ref"] == "${{ inputs.commit_sha }}"
    steps = {s.get("name"): s for s in job["steps"] if "name" in s}
    binding = steps["Bind acceptance evidence to the exact tested commit"]["run"]
    assert "actual != target" in binding and "revision.json" in binding
    assert "tests/integration/" in steps["Run Full Repository Tests"]["run"]
    assert "runtime/recovery/test_compaction_after_restart.py" in MANUAL_TESTS
    assert "prepare_knowledge_ci.py" in steps["Prepare pinned Knowledge test resources"]["run"]
    assert "Test and build Studio Web" in steps and "Validate and build deployment images" in steps


def test_release_depends_on_acceptance_for_the_requested_sha():
    config = workflow("ci-full.yml")
    jobs = config["jobs"]
    publish = jobs["publish-release"]
    assert set(publish["needs"]) == {"full-acceptance", "source-security"}
    assert "success()" in publish["if"] and "inputs.commit_sha == github.sha" in publish["if"]
    assert "refs/heads/main" in publish["if"]
    assert "inputs.release_tag != ''" in publish["if"]
    assert publish["permissions"] == {"contents": "write"}
    source = jobs["source-security"]
    assert source["steps"][0]["with"]["ref"] == "${{ inputs.commit_sha }}"
    assert source["steps"][1]["uses"] == "./.github/actions/scan-source"
    assert "gh release create" in publish["steps"][0]["run"]


def test_python_changed_ranges_only_includes_added_or_replaced_lines():
    patch = """diff --git a/apps/demo/test.py b/apps/demo/test.py
+++ b/apps/demo/test.py
@@ -1,0 +2,2 @@
+new
+line
@@ -6 +7 @@ module
+replacement
@@ -8 +8,0 @@
-removed
diff --git a/apps/delete.py b/apps/delete.py
+++ /dev/null
@@ -1 +0,0 @@
-deleted
"""
    assert [i for r in changed_ranges(patch)["apps/demo/test.py"] for i in r] == [2, 3, 7]


def test_embedded_python_in_workflows_compiles():
    for name in ("ci-python.yml", "ci-full.yml"):
        for job in workflow(name)["jobs"].values():
            for step in job["steps"]:
                source = step.get("run", "")
                if "<<'PY'\n" in source:
                    block = source.split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
                    ast.parse(block)
