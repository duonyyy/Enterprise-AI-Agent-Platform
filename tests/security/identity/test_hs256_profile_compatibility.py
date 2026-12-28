"""Legacy HS256 interoperability and application policy compatibility, no services.

The small legacy token fixture retains the pre-migration wire format. Actual
production codecs, session service and both API profiles consume those tokens.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Iterator
from unittest.mock import patch

import jwt
import pytest
from agent_runtime.auth import verify_runtime_token
from agent_runtime.settings import RuntimeSettings
from control_api.core import auth as control_auth
from control_api.core.settings import settings
from control_api.modules.identity.repositories.session_repository import InMemoryRevocationStore
from control_api.modules.identity.security import crypto
from control_api.modules.identity.services.session_service import SessionManager
from fastapi import HTTPException
from platform_common import jwt_codec
from pydantic import SecretStr

NOW = 1_800_000_000
SESSION_KEY = "synthetic-session-key-for-dr007-compatibility"
RUNTIME_KEY = "synthetic-runtime-key-for-dr007-compatibility"
ISSUER = "https://session.example.test"
RUNTIME_ISSUER = "https://runtime.example.test"
USER = "00000000-0000-4000-8000-000000000001"
TENANT = "00000000-0000-4000-8000-000000000002"
WORKSPACE = "00000000-0000-4000-8000-000000000003"
SESSION = "00000000-0000-4000-8000-000000000004"


@pytest.fixture(autouse=True)
def fixed_profiles(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "jwt_secret_key", SecretStr(SESSION_KEY))
    monkeypatch.setattr(settings, "runtime_jwt_secret", SecretStr(RUNTIME_KEY))
    monkeypatch.setattr(settings, "jwt_issuer", ISSUER)
    monkeypatch.setattr(settings, "runtime_jwt_issuer", RUNTIME_ISSUER)
    monkeypatch.setattr(settings, "jwt_audience", "enterprise-control-api")
    monkeypatch.setattr(settings, "runtime_jwt_audience", "agent-runtime")
    with patch("time.time", return_value=NOW):
        yield


def legacy_token(
    payload: dict[str, object], key: str = RUNTIME_KEY, headers: dict[str, object] | None = None
) -> str:
    """Generate synthetic pre-migration tokens, independent of the new codec."""
    def segment(value: object) -> str:
        raw = json.dumps(value, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    signing_input = f'{segment({"alg": "HS256", "typ": "JWT", **(headers or {})})}.{segment(payload)}'
    signature = hmac.new(key.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f'{signing_input}.{base64.urlsafe_b64encode(signature).decode().rstrip("=")}'


def scoped_claims() -> dict[str, object]:
    return {
        "iss": RUNTIME_ISSUER, "aud": ["enterprise-control-api", "agent-runtime"],
        "sub": USER, "user_id": USER, "tenant_id": TENANT, "workspace_id": WORKSPACE,
        "session_id": SESSION, "exp": NOW + 300, "nbf": NOW - 1,
        "roles": ["developer"], "scopes": ["runs:read"],
    }


def runtime_settings(**overrides: object) -> RuntimeSettings:
    return RuntimeSettings(**{
        "runtime_jwt_secret": RUNTIME_KEY, "runtime_jwt_issuer": RUNTIME_ISSUER,
        "runtime_jwt_audience": "agent-runtime", **overrides,
    })


@pytest.mark.parametrize("legacy", [True, False])
def test_legacy_and_new_tokens_interoperate_with_both_profiles(legacy: bool) -> None:
    payload = scoped_claims()
    token = legacy_token(payload) if legacy else crypto.sign_jwt_hs256(payload, RUNTIME_KEY)
    assert control_auth._decode_and_verify_jwt(token) == payload
    principal = verify_runtime_token(token, runtime_settings(), require_session_id=True)
    assert (principal.user_id, principal.tenant_id, principal.workspace_id) == (USER, TENANT, WORKSPACE)
    assert principal.scopes == frozenset({"runs:read"})
    assert principal.session_id == SESSION
    assert principal.token_expires_at == NOW + 300
    header, decoded, signing_input, signature = crypto.decode_jwt_unverified(f" {token} ")
    assert header["alg"] == "HS256" and decoded == payload
    assert hmac.compare_digest(hmac.new(RUNTIME_KEY.encode(), signing_input, hashlib.sha256).digest(), signature)


def test_signature_codec_does_not_apply_or_coerce_application_claims() -> None:
    payload = {"exp": NOW - 1, "iat": NOW + 10, "nbf": NOW + 10, "iss": 42, "sub": 42, "jti": 42}
    for token in (legacy_token(payload), crypto.sign_jwt_hs256(payload, RUNTIME_KEY)):
        assert crypto.verify_jwt_hs256(token, RUNTIME_KEY) == payload
        assert jwt_codec.verify_jwt_hs256(token, RUNTIME_KEY) == payload


def test_control_keeps_candidate_key_set_while_runtime_requires_its_own_key() -> None:
    token = legacy_token(scoped_claims(), SESSION_KEY)
    assert control_auth._decode_and_verify_jwt(token)["sub"] == USER
    with pytest.raises(ValueError, match="invalid_token_signature"):
        verify_runtime_token(token, runtime_settings())


def test_profiles_keep_different_typ_policy() -> None:
    token = legacy_token(scoped_claims(), headers={"typ": "application/custom"})
    with pytest.raises(HTTPException) as error:
        control_auth._decode_and_verify_jwt(token)
    assert error.value.status_code == 401
    assert error.value.detail == "Unsupported bearer token algorithm"
    assert verify_runtime_token(token, runtime_settings()).user_id == USER


def test_profiles_keep_different_numeric_date_rules() -> None:
    payload = {**scoped_claims(), "exp": NOW + 30.75}
    token = legacy_token(payload)
    assert control_auth._decode_and_verify_jwt(token) == payload
    with pytest.raises(ValueError, match="token_expired"):
        verify_runtime_token(token, runtime_settings())
    payload = {**scoped_claims(), "nbf": NOW + 30.75}
    token = legacy_token(payload)
    with pytest.raises(HTTPException) as error:
        control_auth._decode_and_verify_jwt(token)
    assert error.value.detail == "Bearer token is not active"
    assert verify_runtime_token(token, runtime_settings()).user_id == USER


def test_unused_claims_and_optional_runtime_issuer_stay_profile_owned() -> None:
    payload = {**scoped_claims(), "iat": NOW + 300, "jti": 42, "nbf": "unused"}
    token = legacy_token(payload)
    assert control_auth._decode_and_verify_jwt(token) == payload
    assert verify_runtime_token(token, runtime_settings()).user_id == USER
    assert verify_runtime_token(token, runtime_settings(runtime_jwt_issuer="")).user_id == USER


@pytest.mark.parametrize(
    ("claim", "value", "control_error", "runtime_error"),
    [
        ("iss", "https://other.example.test", "Invalid bearer token issuer", "invalid_token_issuer"),
        ("aud", ["another-api"], "Invalid bearer token audience", "invalid_token_audience"),
        ("exp", NOW, "Expired bearer token", "token_expired"),
        ("exp", str(NOW + 300), "Expired bearer token", "token_expired"),
        ("nbf", NOW + 1, "Bearer token is not active", "token_not_yet_valid"),
    ],
)
def test_profile_claim_rejections_preserve_error_mapping(
    claim: str, value: object, control_error: str, runtime_error: str
) -> None:
    token = legacy_token({**scoped_claims(), claim: value})
    with pytest.raises(HTTPException) as error:
        control_auth._decode_and_verify_jwt(token)
    assert error.value.status_code == 401 and error.value.detail == control_error
    assert error.value.headers == {"WWW-Authenticate": "Bearer"}
    with pytest.raises(ValueError, match=f"^{runtime_error}$"):
        verify_runtime_token(token, runtime_settings())


@pytest.mark.parametrize("algorithm", ["HS384", "HS512"])
def test_algorithm_allowlist_is_fixed_for_both_profiles(algorithm: str) -> None:
    token = jwt.encode(scoped_claims(), RUNTIME_KEY * 2, algorithm=algorithm)
    with pytest.raises(HTTPException) as error:
        control_auth._decode_and_verify_jwt(token)
    assert error.value.detail == "Unsupported bearer token algorithm"
    with pytest.raises(ValueError, match="unsupported_token_algorithm"):
        verify_runtime_token(token, runtime_settings())
    with pytest.raises(ValueError):
        jwt_codec.sign_jwt_hs256(scoped_claims(), RUNTIME_KEY, {"alg": algorithm})


def test_legacy_session_survives_migration_then_rotation_and_revocation_still_apply() -> None:
    manager = SessionManager(denylist=InMemoryRevocationStore())
    session, token = manager.create_session(USER, "https://idp.example.test", "subject", now=NOW)
    old_token = legacy_token(crypto.verify_jwt_hs256(token, SESSION_KEY), SESSION_KEY)
    assert manager.verify_session_token(old_token, now=NOW).session_id == session.session_id
    rotated, new_token = manager.refresh_session(session, now=NOW + 1)
    with pytest.raises(HTTPException) as stale:
        manager.verify_session_token(old_token, now=NOW + 1)
    assert stale.value.status_code == 401
    assert manager.verify_session_token(new_token, now=NOW + 1).rotation_version == 2
    manager.revoke_session_by_token(old_token, now=NOW + 2)
    with pytest.raises(HTTPException) as revoked:
        manager.verify_session_token(new_token, now=NOW + 2)
    assert revoked.value.status_code == 401
    assert rotated.absolute_expires_at == session.absolute_expires_at


@pytest.mark.parametrize("token", ["not-a-token", "e30.W10.AA", "e30.e30.AA"])
def test_malformed_or_unsupported_wire_tokens_remain_unauthorized(token: str) -> None:
    with pytest.raises(HTTPException) as error:
        control_auth._decode_and_verify_jwt(token)
    assert error.value.status_code == 401
    with pytest.raises(ValueError):
        verify_runtime_token(token, runtime_settings())
