"""Knowledge use-case records and ports; no web, SQL or provider dependencies."""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from platform_common.ingest_authority import SessionBinding
from pydantic import JsonValue

Payload = dict[str, JsonValue]


class KnowledgeError(RuntimeError):
    def __init__(self, code: str, status: int) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


class AcceptanceUnconfirmedError(RuntimeError):
    """The acceptance transaction failed or its commit acknowledgement was lost."""


@dataclass(frozen=True, slots=True)
class Actor:
    tenant_id: UUID
    workspace_id: UUID
    user_id: UUID
    session: SessionBinding | None = None

    def params(self) -> dict[str, object]:
        return {
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "user_id": self.user_id,
        }


@dataclass(frozen=True, slots=True)
class Reservation:
    version_id: UUID
    document_id: UUID
    base_id: UUID
    token: UUID
    original_key: str
    snapshot: Payload
    receipt: Payload
    acquired: bool
    reconcile: bool
    track_writes: bool = False


class ObjectPort(Protocol):
    async def put(self, key: str, data: bytes, content_type: str) -> None: ...
    async def get(self, key: str, sha256: str, size: int) -> bytes: ...


class KnowledgeRepositoryPort(Protocol):
    def upload_write(
        self,
        actor: Actor,
        reservation: Reservation,
        key: str,
        sha256: str,
        size: int,
    ) -> AbstractAsyncContextManager[None]: ...
    async def authorize_upload(
        self, actor: Actor, base_id: UUID | None, document_id: UUID | None
    ) -> UUID: ...
    async def reserve(
        self,
        actor: Actor,
        base_id: UUID,
        document_id: UUID | None,
        key: str,
        request_hash: str,
        metadata: Payload,
        plan: Payload,
        profile_hash: str,
    ) -> Reservation: ...
    async def finalize(
        self,
        actor: Actor,
        reservation: Reservation,
        mime: str,
        intake_key: str,
        intake_hash: str,
        intake_size: int,
        payload_ref: str,
    ) -> Payload: ...
    async def mark_problem(
        self, actor: Actor, reservation: Reservation, code: str, unknown: bool
    ) -> None: ...
    async def recover_acceptance(
        self, actor: Actor, reservation: Reservation, key: str, request_hash: str
    ) -> Payload: ...
    async def receipt(
        self,
        actor: Actor,
        *,
        version_id: UUID | None = None,
        base_id: UUID | None = None,
        key: str | None = None,
    ) -> Payload: ...


SessionCheck = Callable[[], Awaitable[None]]
