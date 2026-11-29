"""Encrypted, scoped immutable model response snapshots for the Gateway.

This adapter stages bytes only. The ledger transaction owns pointer activation.
"""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from agent_contracts.manifest import canonicalize_json
from agent_contracts.model_contracts import ModelGenerationResponse
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from platform_common.runtime_keys import RuntimeKeyResolverPort
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent_runtime.application.run_data import ObjectStorePort

MAX_RECEIPT_BYTES = 1_048_576
NONCE_BYTES = 12


class ReceiptIntegrityError(ValueError):
    """The encrypted object, identity, or authenticated payload is invalid."""


class ReceiptEnvelope(BaseModel):
    """Typed private receipt contract; content must never be logged."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: Literal["1.0"] = Field(default="1.0", alias="schemaVersion")
    tenant_id: UUID = Field(alias="tenantId")
    workspace_id: UUID = Field(alias="workspaceId")
    run_id: UUID = Field(alias="runId")
    job_id: UUID = Field(alias="jobId")
    request_id: UUID = Field(alias="requestId")
    request_sha256: str = Field(alias="requestSha256", pattern="^[0-9a-f]{64}$")
    reservation_id: UUID = Field(alias="reservationId")
    attempt_id: UUID = Field(alias="attemptId")
    response: ModelGenerationResponse

    @model_validator(mode="after")
    def check_response_identity(self) -> ReceiptEnvelope:
        if self.response.request_id != self.request_id:
            raise ValueError("Receipt and response request identities differ")
        return self


@dataclass(frozen=True, slots=True)
class ReceiptIdentity:
    tenant_id: UUID
    workspace_id: UUID
    run_id: UUID
    job_id: UUID
    request_id: UUID
    request_sha256: str
    reservation_id: UUID
    attempt_id: UUID

    def aad(self, key_id: str) -> bytes:
        return canonicalize_json(
            [
                "runtime_model_response",
                "1.0",
                str(self.tenant_id),
                str(self.workspace_id),
                str(self.run_id),
                str(self.job_id),
                str(self.request_id),
                self.request_sha256,
                str(self.reservation_id),
                str(self.attempt_id),
                key_id,
            ]
        )


@dataclass(frozen=True, slots=True)
class StagedReceipt:
    ref: str
    sha256: str
    size_bytes: int
    key_id: str


class ResponseReceiptPort(Protocol):
    """Gateway-owned staging seam; activation belongs to the ledger transaction."""

    async def stage(
        self, identity: ReceiptIdentity, response: ModelGenerationResponse
    ) -> StagedReceipt: ...

    async def read(
        self, identity: ReceiptIdentity, staged: StagedReceipt
    ) -> ModelGenerationResponse: ...


class EncryptedResponseStore:
    """Stage/read exact-scoped receipts without DB locks or raw content in metadata."""

    def __init__(
        self,
        *,
        store: ObjectStorePort,
        bucket: str,
        key_resolver: RuntimeKeyResolverPort,
        primary_key_id: str,
    ) -> None:
        if not bucket or "/" in bucket or "\\" in bucket or ".." in bucket:
            raise ValueError("Invalid bucket")
        if not 1 <= len(primary_key_id) <= 128:
            raise ValueError("Invalid key reference")
        self._store = store
        self._bucket = bucket
        self._keys = key_resolver
        self._primary_key_id = primary_key_id

    def _key(self, identity: ReceiptIdentity, key_id: str) -> bytes:
        key = self._keys.resolve(
            service="agent-runtime",
            tenant_id=identity.tenant_id,
            workspace_id=identity.workspace_id,
            purpose="runtime_execution",
            key_id=key_id,
        )
        if len(key) != 32:
            raise ReceiptIntegrityError("Invalid receipt key length")
        return key

    def _object_key(self, identity: ReceiptIdentity, digest: str, size: int) -> str:
        return (
            f"tenants/{identity.tenant_id}/workspaces/{identity.workspace_id}/"
            f"runs/{identity.run_id}/model-responses/{identity.attempt_id}/{digest}-{size}.bin"
        )

    async def stage(
        self,
        identity: ReceiptIdentity,
        response: ModelGenerationResponse,
    ) -> StagedReceipt:
        # Revalidate even model_copy()/alternate port instances before durable
        # capture; a Python annotation alone is not runtime validation.
        try:
            response = ModelGenerationResponse.model_validate(
                response.model_dump(mode="json", by_alias=True)
            )
        except ValueError:
            raise ReceiptIntegrityError("Model response failed typed validation") from None
        envelope = ReceiptEnvelope(
            tenant_id=identity.tenant_id,
            workspace_id=identity.workspace_id,
            run_id=identity.run_id,
            job_id=identity.job_id,
            request_id=identity.request_id,
            request_sha256=identity.request_sha256,
            reservation_id=identity.reservation_id,
            attempt_id=identity.attempt_id,
            response=response,
        )
        plaintext = canonicalize_json(envelope.model_dump(mode="json", by_alias=True))
        nonce = os.urandom(NONCE_BYTES)
        ciphertext = nonce + AESGCM(self._key(identity, self._primary_key_id)).encrypt(
            nonce, plaintext, identity.aad(self._primary_key_id)
        )
        if len(ciphertext) > MAX_RECEIPT_BYTES:
            raise ReceiptIntegrityError("Receipt exceeds size limit")
        digest = hashlib.sha256(ciphertext).hexdigest()
        key = self._object_key(identity, digest, len(ciphertext))
        receipt = await self._store.put_immutable_object(
            bucket=self._bucket,
            key=key,
            data=ciphertext,
            expected_sha256=digest,
            content_type="application/octet-stream",
        )
        if (
            receipt.ref != f"s3://{self._bucket}/{key}"
            or receipt.sha256 != digest
            or receipt.size_bytes != len(ciphertext)
        ):
            raise ReceiptIntegrityError("Object store returned an inconsistent receipt")
        staged = StagedReceipt(receipt.ref, digest, len(ciphertext), self._primary_key_id)
        await self.read(identity, staged)
        return staged

    async def read(
        self,
        identity: ReceiptIdentity,
        staged: StagedReceipt,
    ) -> ModelGenerationResponse:
        if not 1 <= staged.size_bytes <= MAX_RECEIPT_BYTES:
            raise ReceiptIntegrityError("Invalid receipt size")
        if len(staged.sha256) != 64 or any(c not in "0123456789abcdef" for c in staged.sha256):
            raise ReceiptIntegrityError("Invalid receipt digest")
        expected_key = self._object_key(identity, staged.sha256, staged.size_bytes)
        if staged.ref != f"s3://{self._bucket}/{expected_key}":
            raise ReceiptIntegrityError("Receipt scope mismatch")
        data = await self._store.get_verified_object(
            bucket=self._bucket,
            key=expected_key,
            expected_sha256=staged.sha256,
            expected_size_bytes=staged.size_bytes,
            max_bytes=MAX_RECEIPT_BYTES,
        )
        if (
            len(data) != staged.size_bytes
            or not hmac.compare_digest(hashlib.sha256(data).hexdigest(), staged.sha256)
            or len(data) <= NONCE_BYTES
        ):
            raise ReceiptIntegrityError("Receipt bytes are corrupt")
        try:
            raw = AESGCM(self._key(identity, staged.key_id)).decrypt(
                data[:NONCE_BYTES], data[NONCE_BYTES:], identity.aad(staged.key_id)
            )
            envelope = ReceiptEnvelope.model_validate_json(raw)
        except (InvalidTag, ValueError) as exc:
            raise ReceiptIntegrityError("Receipt authentication or validation failed") from exc
        if (
            envelope.tenant_id != identity.tenant_id
            or envelope.workspace_id != identity.workspace_id
            or envelope.run_id != identity.run_id
            or envelope.job_id != identity.job_id
            or envelope.request_id != identity.request_id
            or envelope.request_sha256 != identity.request_sha256
            or envelope.reservation_id != identity.reservation_id
            or envelope.attempt_id != identity.attempt_id
        ):
            raise ReceiptIntegrityError("Receipt identity mismatch")
        return envelope.response
