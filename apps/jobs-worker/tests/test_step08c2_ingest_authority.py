"""Non-run cryptographic authority, not a model or production admission test."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import UUID

import pytest
from platform_common.ingest_authority import (
    IngestAuthorityDenied,
    IngestGrantCipher,
    SessionAuthorityUnavailable,
    SessionBinding,
    SessionEvidence,
)
from platform_common.runtime_keys import ScopedRuntimeKeyResolver

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


def aad():
    return {
        **{
            k: str(UUID(int=n))
            for n, k in enumerate(
                (
                    "tenant_id",
                    "workspace_id",
                    "base_id",
                    "document_id",
                    "document_version_id",
                    "ingestion_job_id",
                    "runtime_job_id",
                    "user_id",
                ),
                1,
            )
        },
        **{
            k: str(n) * 64
            for n, k in enumerate(
                (
                    "original_sha256",
                    "intake_sha256",
                    "payload_sha256",
                    "admission_plan_sha256",
                    "processing_profile_sha256",
                ),
                1,
            )
        },
        "purpose": "knowledge_parse_chunk",
        "revision": "1.0",
        "key_id": "test-key-ref",
        "deletion_epoch": 0,
    }


def setup_grant():
    expected = aad()
    tenant, workspace, user = (UUID(expected[k]) for k in ("tenant_id", "workspace_id", "user_id"))
    keys = ScopedRuntimeKeyResolver(
        {
            (
                "knowledge-processing",
                tenant,
                workspace,
                "knowledge_parse_chunk",
                "test-key-ref",
            ): b"k" * 32
        }
    )
    cipher = IngestGrantCipher(keys)
    parent = SessionEvidence(
        SessionBinding("server-session", user, "issuer", "subject", 3),
        NOW + timedelta(seconds=300),
        NOW + timedelta(seconds=600),
        monotonic(),
    )
    return cipher, expected, parent


def test_real_aesgcm_expiry_parent_cap_unique_nonce_and_no_secret_repr():
    cipher, expected, parent = setup_grant()
    one = cipher.issue(expected, parent, now=NOW)
    two = cipher.issue(expected, parent, now=NOW)
    assert one.ciphertext != two.ciphertext
    assert one.expires_at == NOW + timedelta(seconds=300)
    claims = cipher.open(one, expected, now=NOW)
    assert claims["allowed_actions"] == ["parse_chunk"]
    assert claims["parent_rotation_version"] == 3
    assert "server-session" not in repr(parent)
    assert one.ciphertext.hex() not in repr(one)


@pytest.mark.parametrize("field", tuple(aad()))
def test_every_aad_binding_is_authenticated(field):
    cipher, expected, parent = setup_grant()
    envelope = cipher.issue(expected, parent, now=NOW)
    wrong = dict(expected)
    if field == "deletion_epoch":
        wrong[field] = 1
    elif field == "key_id":
        wrong[field] = "missing-key-ref"
    elif field.endswith("sha256"):
        wrong[field] = "f" * 64
    elif field.endswith("_id"):
        wrong[field] = "10000000-0000-4000-8000-000000000000"
    else:
        wrong[field] = "wrong-purpose-or-revision"
    with pytest.raises((IngestAuthorityDenied, SessionAuthorityUnavailable)):
        cipher.open(envelope, wrong, now=NOW)


@pytest.mark.parametrize("change", ["flip", "short", "oversize", "time", "expiry", "key"])
def test_ciphertext_and_sql_envelope_tampering_never_authorizes(change):
    cipher, expected, parent = setup_grant()
    envelope = cipher.issue(expected, parent, now=NOW)
    changed = {
        "flip": replace(
            envelope, ciphertext=envelope.ciphertext[:-1] + bytes([envelope.ciphertext[-1] ^ 1])
        ),
        "short": replace(envelope, ciphertext=b"x" * 27),
        "oversize": replace(envelope, ciphertext=b"x" * 16385),
        "time": replace(envelope, issued_at=envelope.issued_at - timedelta(seconds=1)),
        "expiry": replace(envelope, expires_at=envelope.expires_at + timedelta(seconds=1)),
        "key": replace(envelope, key_id="different-ref"),
    }[change]
    with pytest.raises(IngestAuthorityDenied, match="ingest_grant_invalid"):
        cipher.open(changed, expected, now=NOW)


@pytest.mark.parametrize("at", [NOW - timedelta(microseconds=1), NOW + timedelta(seconds=300)])
def test_exact_expiry_and_future_issue_are_denied(at):
    cipher, expected, parent = setup_grant()
    envelope = cipher.issue(expected, parent, now=NOW)
    with pytest.raises(IngestAuthorityDenied):
        cipher.open(envelope, expected, now=at)


def test_stale_parent_or_wrong_user_cannot_mint_and_900s_is_upper_bound():
    cipher, expected, parent = setup_grant()
    with pytest.raises(IngestAuthorityDenied):
        cipher.issue(expected, replace(parent, observed_at=monotonic() - 3), now=NOW)
    with pytest.raises(IngestAuthorityDenied):
        cipher.issue(
            expected, replace(parent, binding=replace(parent.binding, user_id=UUID(int=1))), now=NOW
        )
    far = replace(
        parent,
        idle_expires_at=NOW + timedelta(hours=1),
        absolute_expires_at=NOW + timedelta(hours=2),
    )
    assert cipher.issue(expected, far, now=NOW).expires_at == NOW + timedelta(seconds=900)


def test_key_is_scope_service_and_purpose_bound():
    cipher, expected, parent = setup_grant()
    envelope = cipher.issue(expected, parent, now=NOW)
    wrong = ScopedRuntimeKeyResolver(
        {
            (
                "agent-runtime",
                UUID(expected["tenant_id"]),
                UUID(expected["workspace_id"]),
                "runtime_execution",
                "test-key-ref",
            ): b"k" * 32
        }
    )
    with pytest.raises(SessionAuthorityUnavailable):
        IngestGrantCipher(wrong).open(envelope, expected, now=NOW)
