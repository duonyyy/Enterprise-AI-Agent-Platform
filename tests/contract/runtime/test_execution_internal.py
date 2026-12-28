"""DATA-07 private canonical schemas agree with current grant and sparse graph channels."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from agent_contracts.execution_validation import validate_execution_payload
from agent_runtime.application.execution.grant import (
    ExecutionGrant,
    decrypt_execution_grant,
    encrypt_execution_grant,
)
from agent_runtime.auth import (
    RuntimePrincipal,
    RuntimeStreamAuthError,
    revalidate_runtime_authorization,
)


def grant_payload():
    now = datetime.now(UTC)
    return {
        "issuer": "https://owned.test",
        "subject": "owned-user",
        "parent_session_id": str(uuid4()),
        **{k: str(uuid4()) for k in ("user_id", "tenant_id", "workspace_id", "run_id")},
        "parent_rotation_version": 1,
        "original_scopes": ["run:start"],
        "granted_at": now.isoformat(),
        "authority_expires_at": (now + timedelta(hours=1)).isoformat(),
    }


def test_canonical_grant_preserves_existing_wire_and_encryption_roundtrip():
    value = grant_payload()
    grant = ExecutionGrant.from_dict(value)
    assert grant.to_dict() == value
    ciphertext, _, _ = encrypt_execution_grant(grant, bytes(range(32)))
    assert (
        decrypt_execution_grant(
            ciphertext,
            bytes(range(32)),
            tenant_id=grant.tenant_id,
            workspace_id=grant.workspace_id,
            run_id=grant.run_id,
        )
        == grant
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("user_id", "bad"),
        ("parent_rotation_version", True),
        ("original_scopes", ["x"] * 65),
        ("original_scopes", ["x" * 129]),
        ("original_scopes", ["run:start", "run:start"]),
        ("granted_at", "2026-11-28T00:00:00"),
        ("credential", "forbidden"),
    ],
)
def test_grant_rejects_invalid_raw_values_without_coercion(field, value):
    raw = {**grant_payload(), field: value}
    with pytest.raises(ValueError, match="canonical") as error:
        ExecutionGrant.from_dict(raw)
    assert "forbidden" not in str(error.value)


def test_state_contract_accepts_sparse_updates_and_real_generation_shape():
    validate_execution_payload("execution-state", {"status": "running"})
    validate_execution_payload(
        "execution-state",
        {
            "run_id": str(uuid4()),
            "generation_output": {
                "text": "owned output",
                "outcome": "answer",
                "finish_reason": "stop",
                "usage": {"input_tokens": 1, "output_tokens": 1, "usage_source": "provider"},
            },
            "finalization_intent": {
                "success": True,
                "output_sha256": "a" * 64,
                "output_size_bytes": 32,
            },
        },
    )


@pytest.mark.parametrize(
    "value",
    [
        {"bearer": "secret"},
        {"run_id": "bad"},
        {"status": "succeeded"},
        {"finalization_intent": {"success": True, "output_sha256": "bad"}},
    ],
)
def test_state_rejects_unknown_channels_or_invalid_shapes(value):
    with pytest.raises(ValueError, match="canonical"):
        validate_execution_payload("execution-state", value)


@pytest.mark.parametrize("hours", [0, 25])
def test_grant_lifetime_is_positive_and_never_exceeds_24_hours(hours):
    raw = grant_payload()
    raw["authority_expires_at"] = (
        datetime.fromisoformat(raw["granted_at"]) + timedelta(hours=hours)
    ).isoformat()
    with pytest.raises(ValueError, match="canonical"):
        ExecutionGrant.from_dict(raw)


def test_fractional_grant_expiry_denies_at_exact_instant_before_backend_io(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    expiry = 1735689600.75
    principal = RuntimePrincipal(
        subject="owned",
        user_id=str(uuid4()),
        tenant_id=str(uuid4()),
        workspace_id=str(uuid4()),
        roles=("developer",),
        scopes=frozenset({"run:start"}),
        session_id="owned-parent",
        token_expires_at=expiry,
    )
    monkeypatch.setattr("agent_runtime.auth.time", SimpleNamespace(time=lambda: expiry))

    async def check():
        with pytest.raises(RuntimeStreamAuthError) as denied:
            await revalidate_runtime_authorization(principal, required_scope="run:start")
        assert denied.value.code == "authorization_expired"

    asyncio.run(check())
