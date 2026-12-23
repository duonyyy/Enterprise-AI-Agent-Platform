"""Session-bound non-run authority (KN-C2-DELTA A); IDs are selectors only.

No application imports, default keys, credential fallback or session renewal.
The caller supplies SQL-derived AAD and a scoped server-provisioned key resolver.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Protocol, cast
from uuid import UUID

from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import (
    ProcessingContractError,
    parse_processing,
    validate_grant_claims,
    validate_processing,
)
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import JsonValue

from platform_common.runtime_keys import RuntimeKeyResolverPort


class IngestAuthorityDenied(RuntimeError):
    """Safe reason only; never attach plaintext, ciphertext or session details."""


class SessionAuthorityUnavailable(RuntimeError):
    """A current authority observation is unavailable; never grant permission."""


@dataclass(frozen=True, slots=True)
class SessionBinding:
    session_id: str = field(repr=False)
    user_id: UUID
    issuer: str
    subject: str = field(repr=False)
    rotation_version: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.user_id, UUID)
            or type(self.rotation_version) is not int
            or self.rotation_version < 1
            or any(
                not 1 <= len(value) <= 256 for value in (self.session_id, self.issuer, self.subject)
            )
        ):
            raise IngestAuthorityDenied("session_binding_invalid")


@dataclass(frozen=True, slots=True)
class SessionEvidence:
    binding: SessionBinding
    idle_expires_at: datetime
    absolute_expires_at: datetime
    observed_at: float

    def require_fresh(self) -> None:
        age = monotonic() - self.observed_at
        if not age >= 0 or any(
            value.tzinfo is None or value.utcoffset() is None
            for value in (self.idle_expires_at, self.absolute_expires_at)
        ):
            raise IngestAuthorityDenied("session_evidence_invalid")
        if age > 2:
            # Scheduling or database lock wait can age otherwise valid evidence.
            # Refuse this operation; a later poll must observe Redis afresh.
            raise SessionAuthorityUnavailable("session_evidence_stale")


class SessionAuthorityPort(Protocol):
    async def verify(self, binding: SessionBinding) -> SessionEvidence: ...


@dataclass(frozen=True, slots=True)
class IngestEnvelope:
    ciphertext: bytes = field(repr=False)
    key_id: str
    issued_at: datetime
    expires_at: datetime


class IngestGrantCipher:
    def __init__(self, keys: RuntimeKeyResolverPort) -> None:
        self._keys = keys

    def _key(self, aad: dict[str, JsonValue]) -> bytes:
        try:
            key = self._keys.resolve(
                service="knowledge-processing",
                tenant_id=UUID(str(aad["tenant_id"])),
                workspace_id=UUID(str(aad["workspace_id"])),
                purpose="knowledge_parse_chunk",
                key_id=str(aad["key_id"]),
            )
        except LookupError:
            raise SessionAuthorityUnavailable("ingest_key_unavailable") from None
        if len(key) != 32:
            raise SessionAuthorityUnavailable("ingest_key_invalid")
        return key

    def issue(
        self, aad: dict[str, JsonValue], parent: SessionEvidence, *, now: datetime
    ) -> IngestEnvelope:
        validate_processing("IngestGrantAAD", aad)
        try:
            parent.require_fresh()
        except SessionAuthorityUnavailable as exc:
            # Minting a new grant must reject stale caller evidence. The
            # retryable classification applies to already-admitted work.
            raise IngestAuthorityDenied("session_evidence_stale") from exc
        if str(parent.binding.user_id) != aad["user_id"]:
            raise IngestAuthorityDenied("ingest_parent_mismatch")
        expiry = min(
            now + timedelta(seconds=900), parent.idle_expires_at, parent.absolute_expires_at
        )
        claims: dict[str, JsonValue] = {
            **aad,
            "issuer": parent.binding.issuer,
            "subject": parent.binding.subject,
            "parent_session_id": parent.binding.session_id,
            "parent_rotation_version": parent.binding.rotation_version,
            "allowed_actions": ["parse_chunk"],
            "granted_at": now.isoformat(),
            "authority_expires_at": expiry.isoformat(),
        }
        try:
            validate_grant_claims(claims, aad, now=now)
        except ProcessingContractError:
            raise IngestAuthorityDenied("ingest_grant_issue_denied") from None
        nonce = os.urandom(12)
        encrypted = nonce + AESGCM(self._key(aad)).encrypt(
            nonce, canonical_intake(claims), canonical_intake(aad)
        )
        if len(encrypted) > 16384:
            raise IngestAuthorityDenied("ingest_grant_limit")
        return IngestEnvelope(encrypted, str(aad["key_id"]), now, expiry)

    def open(
        self, envelope: IngestEnvelope, aad: dict[str, JsonValue], *, now: datetime
    ) -> dict[str, JsonValue]:
        try:
            validate_processing("IngestGrantAAD", aad)
            if envelope.key_id != aad["key_id"] or not 28 <= len(envelope.ciphertext) <= 16384:
                raise IngestAuthorityDenied("ingest_grant_invalid")
            raw = AESGCM(self._key(aad)).decrypt(
                envelope.ciphertext[:12], envelope.ciphertext[12:], canonical_intake(aad)
            )
            claims = parse_processing("IngestGrant", raw, limit_bytes=16356)
            validate_grant_claims(claims, aad, now=now)
            if (
                datetime.fromisoformat(str(claims["granted_at"])) != envelope.issued_at
                or datetime.fromisoformat(str(claims["authority_expires_at"]))
                != envelope.expires_at
            ):
                raise IngestAuthorityDenied("ingest_grant_invalid")
            return claims
        except (InvalidTag, ProcessingContractError, ValueError):
            raise IngestAuthorityDenied("ingest_grant_invalid") from None

    def seal_rebuild(
        self, aad: dict[str, JsonValue], parent: SessionEvidence, *, now: datetime
    ) -> IngestEnvelope:
        parent.require_fresh()
        if str(parent.binding.user_id) != aad["user_id"]:
            raise IngestAuthorityDenied("maintenance_actor_mismatch")
        expires = min(
            now + timedelta(minutes=15), parent.idle_expires_at, parent.absolute_expires_at
        )
        if expires <= now:
            raise IngestAuthorityDenied("maintenance_session_expired")
        claims: dict[str, JsonValue] = {
            "parent_session_id": parent.binding.session_id,
            "user_id": str(parent.binding.user_id),
            "issuer": parent.binding.issuer,
            "subject": parent.binding.subject,
            "parent_rotation_version": parent.binding.rotation_version,
        }
        nonce = os.urandom(12)
        ciphertext = nonce + AESGCM(self._key(aad)).encrypt(
            nonce,
            canonical_intake(claims),
            self._rebuild_binding(aad, expires),
        )
        return IngestEnvelope(ciphertext, str(aad["key_id"]), now, expires)

    @staticmethod
    def _rebuild_binding(aad: dict[str, JsonValue], expiry: datetime) -> bytes:
        return b"knowledge-rebuild-v1\0" + canonical_intake(
            {
                **aad,
                "expires": expiry.astimezone(UTC).isoformat(),
            }
        )

    def open_rebuild(
        self, ciphertext: bytes, aad: dict[str, JsonValue], expiry: datetime, *, now: datetime
    ) -> SessionBinding:
        if now >= expiry or not 28 <= len(ciphertext) <= 4096:
            raise IngestAuthorityDenied("maintenance_session_expired")
        try:
            raw = AESGCM(self._key(aad)).decrypt(
                ciphertext[:12], ciphertext[12:], self._rebuild_binding(aad, expiry)
            )
            claims = json.loads(raw)
            parent = grant_parent(claims)
            if str(parent.user_id) != aad["user_id"]:
                raise IngestAuthorityDenied("maintenance_actor_mismatch")
            return parent
        except (InvalidTag, ValueError, KeyError, TypeError):
            raise IngestAuthorityDenied("maintenance_authority_invalid") from None


def grant_parent(claims: dict[str, JsonValue]) -> SessionBinding:
    return SessionBinding(
        str(claims["parent_session_id"]),
        UUID(str(claims["user_id"])),
        str(claims["issuer"]),
        str(claims["subject"]),
        cast(int, claims["parent_rotation_version"]),
    )


def utc_epoch(value: int) -> datetime:
    return datetime.fromtimestamp(value, UTC)
