"""
Contract test suite for Step 04-D: Agent Version History, Publication Pointers, and Promotion/Rollback CAS.
Implementation guards not yet replaced by equivalent behavioral tests.
OpenAPI/DTO coverage lives in test_openapi_compatibility.py.

Document ID: TEST-AG-001 D01..D09
ADR References: ADR-009, ADR-021, ADR-022
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AGENT_REPO_SRC = (
    _REPO_ROOT
    / "apps"
    / "control-api"
    / "src"
    / "control_api"
    / "modules"
    / "agents"
    / "repositories"
    / "agent_repository.py"
)
_AGENT_PROMO_SERVICE_SRC = (
    _REPO_ROOT
    / "apps"
    / "control-api"
    / "src"
    / "control_api"
    / "modules"
    / "agents"
    / "services"
    / "promotion_service.py"
)


@pytest.fixture(scope="module")
def repo_source_text() -> str:
    assert _AGENT_REPO_SRC.exists(), f"agent_repository.py not found: {_AGENT_REPO_SRC}"
    return _AGENT_REPO_SRC.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def service_source_text() -> str:
    assert _AGENT_PROMO_SERVICE_SRC.exists(), f"promotion_service.py not found: {_AGENT_PROMO_SERVICE_SRC}"
    return _AGENT_PROMO_SERVICE_SRC.read_text(encoding="utf-8")


def _extract_method(source: str, method_name: str) -> str:
    parsed = ast.parse(source)
    for node in ast.walk(parsed):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == method_name
        ):
            lines = source.splitlines(keepends=True)
            start = node.lineno - 1
            end = node.end_lineno
            return "".join(lines[start:end])
    raise AssertionError(f"method {method_name} not found in source")


# ---------------------------------------------------------------------------
# D02: Role Authority & Environment Confinement (R04-ENV)
# ---------------------------------------------------------------------------
class TestRoleAuthorityAndConfinement:
    """D02: Verify Owner/Admin enforcement and Developer/Operator/Viewer exclusion."""

    def test_promotion_service_enforces_owner_admin_only(self, service_source_text: str) -> None:
        assert 'PROMOTION_ALLOWED_ROLES = {"owner", "admin"}' in service_source_text or (
            '"owner"' in service_source_text and '"admin"' in service_source_text
        )
        assert "AgentAccessDeniedError" in service_source_text

    def test_repo_rechecks_live_authority_under_lock(self, repo_source_text: str) -> None:
        body = _extract_method(repo_source_text, "promote_version")
        assert "_recheck_live_authority" in body
        assert 'role not in ("owner", "admin")' in body or "owner" in body


# ---------------------------------------------------------------------------
# D03, D04, D05, D06, D07, D09: Persistence Invariant Verification
# ---------------------------------------------------------------------------
class TestPromotionPersistenceInvariants:
    """Source guards with no complete behavioral replacement in this cleanup.

    CAS/serialization: integration test_it11/test_it12.
    No-op/rollback/emissions: integration test_it01.
    Atomic failure: test_post_write_fault_rolls_back_entire_lifecycle_transaction.
    """

    def test_agent_row_check_and_archived_guard(self, repo_source_text: str) -> None:
        """D05: Archived agents must be rejected with AgentArchivedError."""
        body = _extract_method(repo_source_text, "promote_version")
        assert "catalog.agents" in body
        assert "FOR SHARE" in body
        assert "archived_at" in body
        assert "AgentArchivedError" in body

    def test_version_must_be_sealed(self, repo_source_text: str) -> None:
        """D05: Target version must have bindings_sealed_at IS NOT NULL."""
        body = _extract_method(repo_source_text, "promote_version")
        assert "bindings_sealed_at" in body
        assert "unsealed_version" in body or "Cannot promote an unsealed agent version" in body

    def test_live_dependencies_rechecked_under_share_locks(self, repo_source_text: str) -> None:
        """D06: Model config, tools, skills, knowledge dependencies rechecked under SHARE locks."""
        body = _extract_method(repo_source_text, "promote_version")
        assert "catalog.model_configs" in body
        assert "catalog.agent_tool_bindings" in body
        assert "catalog.agent_skill_bindings" in body
        assert "catalog.agent_knowledge_bindings" in body
        assert "FOR SHARE" in body
