"""Reconciliation scope for a single historical synthetic operation, owned by ToolDispatcher."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from platform_common.ingest_authority import SessionBinding

from agent_runtime.llm.secrets import ScopedSecretResolver
from agent_runtime.tools.draft_http import DraftBinding


@dataclass(frozen=True, slots=True)
class DraftQuery:
    tenant: UUID
    workspace: UUID
    run: UUID
    operation: UUID
    account: UUID
    target_digest: str
    operation_key: str
    request_hash: str
    dispatch_token: UUID
    revision: int


@dataclass(frozen=True, slots=True)
class QueryAuthority:
    """Issued by a server-side operator access channel, never deserialized from arguments."""

    query: DraftQuery
    session: SessionBinding
    valid_from: datetime
    expires_at: datetime
    allow_evidence_write: bool


class QueryAccessPort(Protocol):
    async def current(self, query: DraftQuery) -> QueryAuthority | None:
        """Re-check the current independent operator, session, account and exact operation."""
        ...


@dataclass(frozen=True, slots=True)
class DraftProfile:
    binding: DraftBinding
    secrets: ScopedSecretResolver
    access: QueryAccessPort
    # Supplied only by the local fixture owner after the read-only qualification.
    # A connector alone cannot turn a failed or absent query into authority to write.
    qualified_until: datetime | None = None
