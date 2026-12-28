"""HS256 wire codec; callers own token profiles and current authorization.

PyJWS deliberately handles only JOSE/signatures. Session, Control and Runtime
have different claim/type/time rules, including injected clocks and revocation
of older credentials, so JWT claim validation must remain with those owners.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import cast

import jwt

_HS256 = jwt.PyJWS(algorithms=["HS256"])


def _payload_object(raw: bytes) -> dict[str, object]:
    payload: object = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("JWT payload must be a JSON object")  # noqa: TRY004 -- codec error contract
    return cast(dict[str, object], payload)


def decode_jwt_unverified(
    token: str,
) -> tuple[dict[str, object], dict[str, object], bytes, bytes]:
    """Inspect wire data for profile dispatch only; this does not authenticate it."""
    try:
        decoded = _HS256.decode_complete(token, options={"verify_signature": False})
        return (
            cast(dict[str, object], decoded["header"]),
            _payload_object(decoded["payload"]),
            token.rsplit(".", 1)[0].encode("ascii"),
            cast(bytes, decoded["signature"]),
        )
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("Malformed JWT") from exc


def sign_jwt_hs256(
    payload: Mapping[str, object],
    secret: str,
    headers: Mapping[str, object] | None = None,
) -> str:
    """Encode an object with the fixed HS256 algorithm, without claim coercion."""
    if headers is not None and headers.get("alg", "HS256") != "HS256":
        raise ValueError("Unsupported JWT algorithm")
    try:
        return _HS256.encode(
            json.dumps(dict(payload), separators=(",", ":")).encode("utf-8"),
            secret,
            algorithm="HS256",
            headers=dict(headers) if headers is not None else None,
        )
    except jwt.PyJWTError as exc:
        raise ValueError("Invalid HS256 JWT") from exc


def verify_jwt_hs256(token: str, secret: str) -> dict[str, object]:
    """Verify the fixed signature algorithm; no claims or authority are inferred."""
    try:
        raw = _HS256.decode(token, secret, algorithms=["HS256"])
        return _payload_object(raw)
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("Invalid HS256 JWT") from exc
