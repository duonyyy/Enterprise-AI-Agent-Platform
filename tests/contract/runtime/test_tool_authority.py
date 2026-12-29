"""10-A envelope compatibility and fail-closed token/role intersection."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from agent_runtime.application.execution.grant import (
    ExecutionGrant,
    decrypt_execution_grant,
    encrypt_execution_grant,
)
from agent_runtime.auth import compute_effective_runtime_scopes


def test_legacy_and_pinned_grant_roundtrip():
    now = datetime.now(UTC)
    scope = {"tenant_id": str(uuid4()), "workspace_id": str(uuid4()), "run_id": str(uuid4())}
    legacy = ExecutionGrant(
        issuer="runtime",
        subject="user",
        user_id=str(uuid4()),
        **scope,
        parent_session_id=str(uuid4()),
        parent_rotation_version=1,
        original_scopes=("run:start", "tool:invoke"),
        granted_at=now.isoformat(),
        authority_expires_at=(now + timedelta(hours=1)).isoformat(),
    )
    pin = (str(uuid4()), str(uuid4()), "developer", "a" * 64)
    bound = replace(legacy, tool_pins=(pin,))
    assert "toolPins" not in legacy.to_dict()
    for item in (legacy, bound):
        key = bytes(range(32))
        encrypted, _, _ = encrypt_execution_grant(item, key)
        restored = decrypt_execution_grant(encrypted, key, **scope)
        assert restored == item
    for data in (
        dict(bound.to_dict(), toolPins=[]),
        dict(bound.to_dict(), schemaVersion="1.0"),
        dict(bound.to_dict(), toolPins=bound.to_dict()["toolPins"] * 2),
    ):
        with pytest.raises(ValueError):
            ExecutionGrant.from_dict(data)


@pytest.mark.parametrize(
    "role", ["owner", "admin", "developer", "operator", "viewer", "maintainer", "service_account"]
)
@pytest.mark.parametrize(
    "scope", ["run:start", "tool:invoke", "run:start tool:invoke", "run:* tool:*"]
)
def test_scope_matrix(role, scope):
    from agent_runtime.auth import _scope_matches

    effective = compute_effective_runtime_scopes(role, frozenset(scope.split()))
    assert (
        _scope_matches(effective, "run:start")
        and _scope_matches(effective, "tool:invoke")
        and role in {"owner", "admin", "developer", "operator"}
    ) == (role in {"owner", "admin", "developer", "operator"} and len(scope.split()) == 2)
    if role in ("developer", "operator"):
        assert not _scope_matches(effective, "tool:grant")


@pytest.mark.parametrize(
    "role", ["owner", "admin", "developer", "operator", "viewer", "maintainer", "service_account"]
)
@pytest.mark.parametrize(
    "requested", ["tool:*", "tool:read", "tool:grant", "run:start", "tool:invoke"]
)
def test_control_role_token_intersection(role, requested):
    from control_api.core.auth import ROLE_PERMISSIONS, compute_effective_permissions

    effective = compute_effective_permissions(ROLE_PERMISSIONS.get(role, []), [requested])
    if role in ("developer", "operator"):
        assert not set(effective).intersection(
            {"tool:*", "tool:create", "tool:publish", "tool:grant"}
        )
        assert ("tool:invoke" in effective) == (requested in ("tool:*", "tool:invoke"))
        assert ("tool:read" in effective) == (requested in ("tool:*", "tool:read"))
    if role in ("owner", "admin"):
        assert ("tool:grant" in effective or "tool:*" in effective) == (
            requested in ("tool:*", "tool:grant")
        )
    if role in ("viewer", "service_account"):
        assert not any(k.startswith("tool:") for k in effective)
