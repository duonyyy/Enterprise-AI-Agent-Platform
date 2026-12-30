"""Immutable, encrypted result objects owned by the Tool Gateway."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from agent_contracts.manifest import canonicalize_json
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from platform_common.object_contracts import RunDataIntegrityError
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.runtime_keys import RuntimeKeyResolverPort

RESULT_PURPOSE = "tool_result_v1"
MAX_OUTPUT_BYTES = 16_384
MAX_RECEIPT_BYTES = 32_768


@dataclass(frozen=True, slots=True)
class ToolReceiptIdentity:
    tenant: UUID
    workspace: UUID
    run: UUID
    operation: UUID
    request_hash: str

    def aad(self, key_id: str) -> bytes:
        return canonicalize_json(
            [
                RESULT_PURPOSE,
                str(self.tenant),
                str(self.workspace),
                str(self.run),
                str(self.operation),
                self.request_hash,
                key_id,
            ]
        )

    def key(self, digest: str) -> str:
        return (
            f"tenants/{self.tenant}/workspaces/{self.workspace}/runs/{self.run}/"
            f"tool-results/{self.operation}/{digest}.bin"
        )


@dataclass(frozen=True, slots=True)
class ToolReceipt:
    ref: str
    sha256: str
    size_bytes: int


class ToolReceiptStore:
    def __init__(
        self, objects: S3SigV4ObjectStore, keys: RuntimeKeyResolverPort, key_id: str
    ) -> None:
        if not key_id or ":" in key_id or len(key_id) > 128:
            raise ValueError("Invalid Tool receipt key reference")
        self.objects = objects
        self.keys = keys
        self.key_id = key_id

    def _cipher(self, identity: ToolReceiptIdentity, key_id: str) -> AESGCM:
        return AESGCM(
            self.keys.resolve(
                service="agent-runtime",
                tenant_id=identity.tenant,
                workspace_id=identity.workspace,
                purpose=RESULT_PURPOSE,
                key_id=key_id,
            )
        )

    async def stage(self, identity: ToolReceiptIdentity, output: dict[str, Any]) -> ToolReceipt:
        raw = canonicalize_json(output)
        if not 0 < len(raw) <= MAX_OUTPUT_BYTES:
            raise RunDataIntegrityError("Tool output limit exceeded")
        nonce = os.urandom(12)
        encrypted = nonce + self._cipher(identity, self.key_id).encrypt(
            nonce, raw, identity.aad(self.key_id)
        )
        digest = hashlib.sha256(encrypted).hexdigest()
        version = await self.objects.create_versioned_object(
            key=identity.key(digest),
            data=encrypted,
            expected_sha256=digest,
        )
        staged = ToolReceipt(f"{self.key_id}:{version}", digest, len(encrypted))
        if await self.read(identity, staged) != output:
            raise RunDataIntegrityError("Tool receipt readback differs")
        return staged

    async def read(self, identity: ToolReceiptIdentity, receipt: ToolReceipt) -> dict[str, Any]:
        key_id, _, version_id = receipt.ref.partition(":")
        if (
            not key_id
            or not version_id
            or len(receipt.ref) > 1024
            or len(receipt.sha256) != 64
            or any(ch not in "0123456789abcdef" for ch in receipt.sha256)
            or not 28 < receipt.size_bytes <= MAX_RECEIPT_BYTES
        ):
            raise RunDataIntegrityError("Invalid Tool receipt pointer")
        encrypted = await self.objects.get_verified_object(
            bucket=self.objects.default_bucket,
            key=identity.key(receipt.sha256),
            version_id=version_id,
            expected_sha256=receipt.sha256,
            expected_size_bytes=receipt.size_bytes,
            max_bytes=MAX_RECEIPT_BYTES,
        )
        if (
            len(encrypted) != receipt.size_bytes
            or hashlib.sha256(encrypted).hexdigest() != receipt.sha256
        ):
            raise RunDataIntegrityError("Tool receipt bytes differ from ledger")
        raw = self._cipher(identity, key_id).decrypt(
            encrypted[:12], encrypted[12:], identity.aad(key_id)
        )
        output = json.loads(raw)
        if not isinstance(output, dict) or len(raw) > MAX_OUTPUT_BYTES:
            raise RunDataIntegrityError("Invalid Tool receipt output")
        return output


@dataclass(frozen=True, slots=True)
class VerifiedToolReceipt:
    operation_id: UUID
    actor_id: UUID
    grant_id: UUID
    tool_version_id: UUID
    request_hash: str
    pointer: ToolReceipt
    output: dict[str, Any]
    approval_id: UUID | None
    parent_id: str | None
