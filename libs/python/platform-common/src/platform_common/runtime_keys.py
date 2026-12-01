"""Server-provisioned encryption keys scoped independently from model credentials."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol
from uuid import UUID

KeyScope = tuple[str, UUID, UUID, str, str]


class RuntimeKeyResolverPort(Protocol):
    def resolve(
        self, *, service: str, tenant_id: UUID, workspace_id: UUID, purpose: str, key_id: str
    ) -> bytes: ...


class ScopedRuntimeKeyResolver:
    """Resolve an exact key reference; no global/environment/credential fallback.

    The composition root provisions this registry from its approved secret backend.
    Older key references remain available for checkpoint recovery after rotation.
    """

    def __init__(self, registry: Mapping[KeyScope, bytes]) -> None:
        if any(not scope[4] or len(key) != 32 for scope, key in registry.items()):
            raise ValueError("Runtime encryption keys require a reference and 32 bytes")
        self._registry = dict(registry)

    def resolve(
        self, *, service: str, tenant_id: UUID, workspace_id: UUID, purpose: str, key_id: str
    ) -> bytes:
        try:
            return self._registry[(service, tenant_id, workspace_id, purpose, key_id)]
        except KeyError:
            raise LookupError(
                "Runtime encryption key is unavailable in the requested scope"
            ) from None

    def close(self) -> None:
        self._registry.clear()
