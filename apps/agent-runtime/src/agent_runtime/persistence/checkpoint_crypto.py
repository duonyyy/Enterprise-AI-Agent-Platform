"""Scoped AES-256-GCM encryption and JsonPlusSerializer for LangGraph checkpoints (DEC-07 D7-06 / D7-07)."""

from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass, field
from typing import Any, Final
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from agent_runtime.application.execution.grant import normalize_encryption_key

# Limits per DEC-07 D7-06 / DATA-07 Section 3
MAX_SNAPSHOT_CIPHERTEXT_BYTES: Final[int] = 4 * 1024 * 1024  # 4 MiB
MAX_WRITE_CIPHERTEXT_BYTES: Final[int] = 1024 * 1024  # 1 MiB
MAX_WRITES_PER_CALL: Final[int] = 128
MAX_WRITES_TOTAL_CIPHERTEXT_PER_CALL: Final[int] = 4 * 1024 * 1024  # 4 MiB
MAX_SNAPSHOTS_PER_RUN: Final[int] = 128
MAX_RUN_STORAGE_BYTES: Final[int] = 16 * 1024 * 1024  # 16 MiB

NONCE_BYTES: Final[int] = 12
TAG_BYTES: Final[int] = 16
DEFAULT_KEY_ID: Final[str] = "key-exec-v1"
GRAPH_VERSION: Final[str] = "single_turn_v1"
SERIALIZER_VERSION: Final[str] = "lg-jsonplus-4.3.1-aesgcm-v1"


class CheckpointCryptoError(Exception):
    """Base exception for checkpoint crypto operations."""


class CheckpointTamperError(CheckpointCryptoError):
    """Decryption failed, AAD mismatch, or ciphertext modified."""


class CheckpointCorruptError(CheckpointCryptoError):
    """Integrity check failed: plaintext hash mismatch or unparseable structure."""


class CheckpointKeyUnavailableError(CheckpointCryptoError):
    """Encryption key cannot be resolved for the requested key_id."""


class CheckpointLimitExceededError(CheckpointCryptoError):
    """Quota or size bounds exceeded for checkpoint storage."""


@dataclass(frozen=True, slots=True)
class CheckpointKeyring:
    """Keyring resolving encryption keys by key_id, supporting rotation and restore."""

    primary_key: bytes = field(repr=False)
    primary_key_id: str = DEFAULT_KEY_ID
    secondary_keys: dict[str, bytes] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        keys = {self.primary_key_id: self.primary_key, **self.secondary_keys}
        if any(not key_id or len(key) != 32 for key_id, key in keys.items()):
            raise ValueError("Checkpoint keys require a nonempty key reference and 32 bytes")
        if self.primary_key_id in self.secondary_keys:
            raise ValueError("Primary key reference must not be shadowed")

    @classmethod
    def from_primary(cls, key: str | bytes, key_id: str = DEFAULT_KEY_ID) -> CheckpointKeyring:
        normalized = normalize_encryption_key(key)
        return cls(primary_key=normalized, primary_key_id=key_id)

    def resolve_key(self, key_id: str) -> bytes:
        if key_id == self.primary_key_id:
            return self.primary_key
        if key_id in self.secondary_keys:
            return self.secondary_keys[key_id]
        raise CheckpointKeyUnavailableError(
            f"Encryption key '{key_id}' cannot be resolved by keyring"
        )


_SERIALIZER: Final[JsonPlusSerializer] = JsonPlusSerializer(
    pickle_fallback=False, allowed_json_modules=[], allowed_msgpack_modules=[]
)


def get_checkpoint_serializer() -> JsonPlusSerializer:
    """Return strict JsonPlusSerializer with pickle fallback strictly disabled."""
    return _SERIALIZER


def _validate_graph_value(value: Any) -> None:
    """Only the primitive values exercised by the fixed three-node graph are allowed."""
    if value is None or type(value) in (str, int, bool, bytes, bytearray):
        return
    if type(value) is float and math.isfinite(value):
        return
    if type(value) in (list, tuple):
        for item in value:
            _validate_graph_value(item)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _validate_graph_value(item)
        return
    raise TypeError("Unsupported checkpoint value type")


def _load_graph_value(plaintext: bytes) -> Any:
    fmt_bytes, raw = plaintext.split(b"\n", 1)
    fmt = fmt_bytes.decode("ascii")
    # Only formats emitted by the pinned serializer are accepted. In particular,
    # legacy JSON constructor revival is not part of this new storage protocol.
    if fmt not in {"msgpack", "null", "bytes", "bytearray"}:
        raise ValueError("Unsupported checkpoint serialization format")
    value = _SERIALIZER.loads_typed((fmt, raw))
    _validate_graph_value(value)
    return value


def build_checkpoint_aad(
    *,
    tenant_id: str,
    workspace_id: str,
    run_id: str,
    checkpoint_id: str,
) -> bytes:
    """Canonical AAD binding purpose, tenant, workspace, run, checkpoint_id, and graph version."""
    return json.dumps(
        [
            "runtime_checkpoint",
            str(UUID(tenant_id)),
            str(UUID(workspace_id)),
            str(UUID(run_id)),
            checkpoint_id,
            GRAPH_VERSION,
            SERIALIZER_VERSION,
            1,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def build_write_aad(
    *,
    tenant_id: str,
    workspace_id: str,
    run_id: str,
    checkpoint_id: str,
    task_id: str,
    idx: int,
) -> bytes:
    """Canonical AAD binding purpose, tenant, workspace, run, checkpoint_id, task_id, idx."""
    return json.dumps(
        [
            "runtime_checkpoint_write",
            str(UUID(tenant_id)),
            str(UUID(workspace_id)),
            str(UUID(run_id)),
            checkpoint_id,
            task_id,
            idx,
            GRAPH_VERSION,
            SERIALIZER_VERSION,
            1,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def encrypt_checkpoint_payload(
    data: dict[str, Any],
    key: bytes,
    *,
    tenant_id: str,
    workspace_id: str,
    run_id: str,
    checkpoint_id: str,
    key_id: str = DEFAULT_KEY_ID,
) -> tuple[bytes, str, str]:
    """Serialize and encrypt checkpoint data (checkpoint, metadata, new_versions).

    Returns:
        (ciphertext: bytes, key_id: str, payload_sha256: str)
    """
    _validate_graph_value(data)
    fmt, raw = _SERIALIZER.dumps_typed(data)
    packed = fmt.encode("ascii") + b"\n" + raw
    payload_sha256 = hashlib.sha256(packed).hexdigest().lower()

    nonce = os.urandom(NONCE_BYTES)
    aad = build_checkpoint_aad(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
    )
    aesgcm = AESGCM(key)
    encrypted = aesgcm.encrypt(nonce, packed, aad)
    ciphertext = nonce + encrypted

    if len(ciphertext) > MAX_SNAPSHOT_CIPHERTEXT_BYTES:
        raise CheckpointLimitExceededError(
            f"Checkpoint ciphertext ({len(ciphertext)} bytes) exceeds limit of "
            f"{MAX_SNAPSHOT_CIPHERTEXT_BYTES} bytes"
        )

    return ciphertext, key_id, payload_sha256


def decrypt_checkpoint_payload(
    ciphertext: bytes,
    key: bytes,
    *,
    expected_sha256: str,
    tenant_id: str,
    workspace_id: str,
    run_id: str,
    checkpoint_id: str,
) -> dict[str, Any]:
    """Decrypt and verify checkpoint data with AAD and integrity hash check."""
    if len(ciphertext) < NONCE_BYTES + TAG_BYTES:
        raise CheckpointTamperError("Ciphertext too short for nonce and auth tag")
    if len(ciphertext) > MAX_SNAPSHOT_CIPHERTEXT_BYTES:
        raise CheckpointTamperError(
            f"Ciphertext exceeds maximum allowed snapshot size ({len(ciphertext)} bytes)"
        )

    nonce = ciphertext[:NONCE_BYTES]
    encrypted = ciphertext[NONCE_BYTES:]
    aad = build_checkpoint_aad(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
    )

    try:
        aesgcm = AESGCM(key)
        plaintext = aesgcm.decrypt(nonce, encrypted, aad)
    except InvalidTag as exc:
        raise CheckpointTamperError(
            "Checkpoint auth tag verification failed (tamper or wrong key/AAD)"
        ) from exc

    actual_sha256 = hashlib.sha256(plaintext).hexdigest().lower()
    if actual_sha256 != expected_sha256.lower():
        raise CheckpointCorruptError(
            f"Payload integrity hash mismatch: expected {expected_sha256}, got {actual_sha256}"
        )

    try:
        loaded = _load_graph_value(plaintext)
    except Exception as exc:
        raise CheckpointCorruptError("Failed to deserialize checkpoint payload") from exc

    if not isinstance(loaded, dict):
        raise CheckpointCorruptError(f"Expected dict from checkpoint payload, got {type(loaded)}")

    return loaded


def encrypt_write_value(
    value: Any,
    key: bytes,
    *,
    tenant_id: str,
    workspace_id: str,
    run_id: str,
    checkpoint_id: str,
    task_id: str,
    idx: int,
    key_id: str = DEFAULT_KEY_ID,
) -> tuple[bytes, str, str]:
    """Serialize and encrypt a single write value.

    Returns:
        (ciphertext: bytes, key_id: str, value_sha256: str)
    """
    _validate_graph_value(value)
    fmt, raw = _SERIALIZER.dumps_typed(value)
    packed = fmt.encode("ascii") + b"\n" + raw
    value_sha256 = hashlib.sha256(packed).hexdigest().lower()

    nonce = os.urandom(NONCE_BYTES)
    aad = build_write_aad(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
        task_id=task_id,
        idx=idx,
    )
    aesgcm = AESGCM(key)
    encrypted = aesgcm.encrypt(nonce, packed, aad)
    ciphertext = nonce + encrypted

    if len(ciphertext) > MAX_WRITE_CIPHERTEXT_BYTES:
        raise CheckpointLimitExceededError(
            f"Write ciphertext ({len(ciphertext)} bytes) exceeds limit of "
            f"{MAX_WRITE_CIPHERTEXT_BYTES} bytes"
        )

    return ciphertext, key_id, value_sha256


def decrypt_write_value(
    ciphertext: bytes,
    key: bytes,
    *,
    expected_sha256: str,
    tenant_id: str,
    workspace_id: str,
    run_id: str,
    checkpoint_id: str,
    task_id: str,
    idx: int,
) -> Any:
    """Decrypt and verify a single write value."""
    if len(ciphertext) < NONCE_BYTES + TAG_BYTES:
        raise CheckpointTamperError("Write ciphertext too short")
    if len(ciphertext) > MAX_WRITE_CIPHERTEXT_BYTES:
        raise CheckpointTamperError("Write ciphertext exceeds maximum allowed size")

    nonce = ciphertext[:NONCE_BYTES]
    encrypted = ciphertext[NONCE_BYTES:]
    aad = build_write_aad(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        run_id=run_id,
        checkpoint_id=checkpoint_id,
        task_id=task_id,
        idx=idx,
    )

    try:
        aesgcm = AESGCM(key)
        plaintext = aesgcm.decrypt(nonce, encrypted, aad)
    except InvalidTag as exc:
        raise CheckpointTamperError("Write auth tag verification failed") from exc

    actual_sha256 = hashlib.sha256(plaintext).hexdigest().lower()
    if actual_sha256 != expected_sha256.lower():
        raise CheckpointCorruptError(
            f"Write value integrity hash mismatch: expected {expected_sha256}, got {actual_sha256}"
        )

    try:
        return _load_graph_value(plaintext)
    except Exception as exc:
        raise CheckpointCorruptError("Failed to deserialize checkpoint write") from exc
