"""Bind operator-provisioned key references to one workspace, outside DB transactions."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

from platform_common.compaction_envelope import CompactionEnvelope
from platform_common.object_contracts import RunDataStorageUnavailableError
from platform_common.runtime_keys import KeyScope, ScopedRuntimeKeyResolver

from agent_runtime.llm.errors import SecretAccessDeniedError, SecretNotFoundError
from agent_runtime.llm.ports import SecretResolverPort


@contextmanager
def compaction_envelope(
    secrets: SecretResolverPort,
    *,
    tenant_id: UUID,
    workspace_id: UUID,
    primary: str,
    previous: tuple[str, ...] = (),
) -> Iterator[CompactionEnvelope]:
    """Resolve only configured references. An object header cannot select another secret."""
    refs = (primary, *previous)
    if len(set(refs)) != len(refs) or any(
        not re.fullmatch(r"[a-z0-9_]{1,96}", key_id) for key_id in refs
    ):
        raise ValueError("Invalid compaction key references")
    registry: dict[KeyScope, bytes] = {}
    try:
        for key_id in refs:
            wrapped = secrets.resolve(
                service="agent-runtime",
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                secret_ref=f"runtime_compaction_{key_id}",
            )
            raw = wrapped.expose_secret()
            if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
                raise RunDataStorageUnavailableError("Invalid compaction key material")
            registry[("agent-runtime", tenant_id, workspace_id, "runtime_compaction", key_id)] = (
                bytes.fromhex(raw)
            )
        if len(set(registry.values())) != len(registry):
            raise RunDataStorageUnavailableError("Compaction key references must be distinct")
        keys = ScopedRuntimeKeyResolver(registry)
        del raw, wrapped
    except (SecretNotFoundError, SecretAccessDeniedError):
        raise RunDataStorageUnavailableError("Compaction key unavailable") from None
    finally:
        registry.clear()
    try:
        yield CompactionEnvelope(keys, primary)
    finally:
        keys.close()
