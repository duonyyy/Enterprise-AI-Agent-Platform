"""Scoped envelope encryption for private, run-owned compaction objects."""

import os
from dataclasses import dataclass
from uuid import UUID

from agent_contracts.manifest import canonicalize_json
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.keywrap import InvalidUnwrap, aes_key_unwrap, aes_key_wrap

from platform_common.object_contracts import RunDataIntegrityError, RunDataStorageUnavailableError
from platform_common.runtime_keys import RuntimeKeyResolverPort

_PURPOSE = "runtime_compaction"
_NONCE_SIZE = 12
_WRAPPED_SIZE = 40  # RFC 3394 wrapping of a 32-byte data key
_MAGIC = b"CP01"


@dataclass(frozen=True, slots=True)
class CompactionScope:
    tenant: UUID
    workspace: UUID
    run: UUID
    request: UUID

    def aad(self, key_id: str) -> bytes:
        return canonicalize_json(
            [
                _PURPOSE,
                "1.0",
                str(self.tenant),
                str(self.workspace),
                str(self.run),
                str(self.request),
                key_id,
            ]
        )


class CompactionEnvelope:
    """One random data key per object. Keep only its wrapped form in the object."""

    def __init__(self, keys: RuntimeKeyResolverPort, primary_key_id: str):
        if not 1 <= len(primary_key_id.encode("utf-8")) <= 128:
            raise ValueError("Invalid compaction key reference")
        self._keys = keys
        self._primary = primary_key_id

    def _resolve(self, scope: CompactionScope, key_id: str) -> bytes:
        try:
            key = self._keys.resolve(
                service="agent-runtime",
                tenant_id=scope.tenant,
                workspace_id=scope.workspace,
                purpose=_PURPOSE,
                key_id=key_id,
            )
        except LookupError:
            raise RunDataStorageUnavailableError("Compaction key unavailable") from None
        if len(key) != 32:
            raise RunDataStorageUnavailableError("Invalid compaction key")
        return key

    def seal(self, scope: CompactionScope, payload: bytes) -> bytes:
        key_id = self._primary.encode("utf-8")
        data_key = AESGCM.generate_key(bit_length=256)
        wrapped = aes_key_wrap(self._resolve(scope, self._primary), data_key)
        nonce = os.urandom(_NONCE_SIZE)
        ciphertext = AESGCM(data_key).encrypt(nonce, payload, scope.aad(self._primary))
        return _MAGIC + bytes([len(key_id)]) + key_id + wrapped + nonce + ciphertext

    def open(self, scope: CompactionScope, data: bytes) -> bytes:
        if not data.startswith(_MAGIC) or len(data) < 5 or not 1 <= data[4] <= 128:
            raise RunDataIntegrityError("Invalid compaction envelope")
        key_end = 5 + data[4]
        wrapped_end = key_end + _WRAPPED_SIZE
        nonce_end = wrapped_end + _NONCE_SIZE
        if len(data) <= nonce_end + 16:
            raise RunDataIntegrityError("Incomplete compaction envelope")
        try:
            key_id = data[5:key_end].decode("utf-8")
            key = aes_key_unwrap(self._resolve(scope, key_id), data[key_end:wrapped_end])
            return AESGCM(key).decrypt(
                data[wrapped_end:nonce_end], data[nonce_end:], scope.aad(key_id)
            )
        except (InvalidTag, InvalidUnwrap, UnicodeError, ValueError):
            raise RunDataIntegrityError("Compaction envelope verification failed") from None
