"""Versioned, scope-bound data for a single Tool approval intent."""

from __future__ import annotations

import hashlib
import os
import re
from typing import Annotated, Literal
from uuid import UUID

from agent_contracts.manifest import canonicalize_json
from agent_contracts.tool_spec import parse_tool_body
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import BaseModel, ConfigDict, Field

from platform_common.ingest_authority import SessionBinding
from platform_common.object_contracts import RunDataConflictError, RunDataIntegrityError
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.runtime_keys import RuntimeKeyResolverPort

PURPOSE = "tool_approval_intent_v1"
MAX_BYTES = 8192
Digest = Annotated[str, Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]
ShortText = Annotated[str, Field(min_length=1, max_length=128)]


class ApprovalIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    schema_version: Literal["1.0"] = "1.0"
    initiator_id: UUID
    grant_id: UUID
    initiator_role: Literal["owner", "admin", "developer", "operator"]
    tool_version_id: UUID
    tool_digest: Digest
    target_digest: Digest
    target_alias: Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
    risk: Literal["read", "write", "high_impact"]
    required_role: Literal["operator", "owner"]
    usage_mode: Literal["allowed", "requires_approval"]
    policy_revision: Annotated[int, Field(ge=1, le=2147483647)]
    arguments: dict[str, str | int | bool] = Field(max_length=2, repr=False)
    request_hash: Digest
    action_hash: Digest
    parent_session_id: UUID = Field(repr=False)
    parent_rotation_version: Annotated[int, Field(ge=1)]
    issuer: ShortText
    subject: Annotated[str, Field(min_length=1, max_length=256)] = Field(repr=False)

    def parent(self) -> SessionBinding:
        return SessionBinding(
            str(self.parent_session_id), self.initiator_id, self.issuer, self.subject,
            self.parent_rotation_version,
        )


def _coordinates(tenant: UUID, workspace: UUID, run: UUID, request_hash: str) -> tuple[str, bytes]:
    if re.fullmatch(r"[0-9a-f]{64}", request_hash) is None:
        raise RunDataIntegrityError("Invalid approval intent identity")
    path = f"approval-intents/v1/{tenant}/{workspace}/{run}/{request_hash}"
    return path, canonicalize_json({"purpose": PURPOSE, "path": path})


class ApprovalIntentReader:
    """Read one exact object version with a scoped approval-only key."""

    def __init__(
        self, store: S3SigV4ObjectStore, keys: RuntimeKeyResolverPort, service: str
    ) -> None:
        self._store = store
        self._keys = keys
        self._service = service

    def _cipher(self, tenant: UUID, workspace: UUID, key_id: str) -> AESGCM:
        return AESGCM(self._keys.resolve(
            service=self._service, tenant_id=tenant, workspace_id=workspace,
            purpose=PURPOSE, key_id=key_id,
        ))

    async def read(
        self, tenant: UUID, workspace: UUID, run: UUID, request_hash: str, ref: str, digest: str
    ) -> ApprovalIntent:
        path, aad = _coordinates(tenant, workspace, run, request_hash)
        key_id, separator, version = ref.partition(":")
        if not separator or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key_id):
            raise RunDataIntegrityError("Invalid approval intent reference")
        data = await self._store.get_verified_object(
            bucket=self._store.default_bucket, key=path, version_id=version,
            expected_sha256=digest, max_bytes=MAX_BYTES,
        )
        try:
            clear = self._cipher(tenant, workspace, key_id).decrypt(data[:12], data[12:], aad)
            parse_tool_body(clear)
            value = ApprovalIntent.model_validate_json(clear)
        except (ValueError, InvalidTag):
            raise RunDataIntegrityError("Invalid approval intent") from None
        if value.request_hash != request_hash:
            raise RunDataIntegrityError("Approval intent identity changed")
        return value


async def stage_approval_intent(
    store: S3SigV4ObjectStore,
    keys: RuntimeKeyResolverPort,
    tenant: UUID,
    workspace: UUID,
    run: UUID,
    key_id: str,
    intent: ApprovalIntent,
) -> tuple[str, str]:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key_id):
        raise ValueError("Invalid approval intent key reference")
    path, aad = _coordinates(tenant, workspace, run, intent.request_hash)
    key = keys.resolve(
        service="agent-runtime", tenant_id=tenant, workspace_id=workspace,
        purpose=PURPOSE, key_id=key_id,
    )
    nonce = os.urandom(12)
    data = nonce + AESGCM(key).encrypt(nonce, canonicalize_json(intent.model_dump(mode="json")), aad)
    if len(data) > MAX_BYTES:
        raise ValueError("Approval intent too large")
    digest = hashlib.sha256(data).hexdigest()
    version: str | None
    try:
        version = await store.create_versioned_object(key=path, data=data, expected_sha256=digest)
    except RunDataConflictError:
        version = await store.current_object_version(key=path)
        if version is None:
            raise
        prior = await store.get_verified_object(
            bucket=store.default_bucket, key=path, version_id=version, max_bytes=MAX_BYTES,
        )
        digest = hashlib.sha256(prior).hexdigest()
        stored = await ApprovalIntentReader(store, keys, "agent-runtime").read(
            tenant, workspace, run, intent.request_hash, f"{key_id}:{version}", digest
        )
        if stored != intent:
            raise RunDataIntegrityError("Existing approval intent does not match") from None
    return f"{key_id}:{version}", digest
