"""Internal typed Protocol ports for Model Gateway orchestration."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Any, Protocol
from uuid import UUID

from agent_contracts.model_contracts import (
    ModelEmbeddingRequest,
    ModelEmbeddingResponse,
    ModelGenerationRequest,
    ModelGenerationResponse,
    ModelMessage,
    ModelProfile,
    ModelStreamingDelta,
    TokenMeasurement,
)


class ContextAdmissionPort(Protocol):
    """Local full-request recheck; this port cannot authorize provider dispatch."""

    def validate_request(
        self, request: ModelGenerationRequest, total_token_limit: int | None
    ) -> None: ...

    def admit_native(self, tokens: int, total: int | None, framing: int) -> None: ...


class GenerationPort(Protocol):
    """Port for executing text/structured model generation."""

    async def generate(
        self,
        request: ModelGenerationRequest,
        *,
        auth_header: str | None = None,
        endpoint_url: str | None = None,
    ) -> ModelGenerationResponse:
        """Execute model generation under admission guard and return normalized response."""
        ...


class StreamingPort(Protocol):
    """Port for streaming generation tokens and tool deltas."""

    def stream(
        self,
        request: ModelGenerationRequest,
        *,
        auth_header: str | None = None,
        endpoint_url: str | None = None,
    ) -> AsyncGenerator[ModelStreamingDelta, None]:
        """Stream chunks from the model provider."""
        ...


class EmbeddingPort(Protocol):
    """Port for generating dense vector embeddings."""

    async def count_tokens(self, request: ModelEmbeddingRequest) -> int:
        """Measure using the pinned tokenizer before inference admission."""
        ...

    async def embed(self, request: ModelEmbeddingRequest) -> ModelEmbeddingResponse:
        """Generate normalized vector embeddings with finite float validation."""
        ...


class RemoteTokenCounter(Protocol):
    """Native text measurement. Compatibility framing is accounted separately."""

    framing_reserve: int

    async def count_native(
        self, messages: list[ModelMessage], *, model: str, endpoint: str, auth_header: str
    ) -> int: ...

    async def count(
        self, messages: list[ModelMessage], *, model: str, endpoint: str, auth_header: str
    ) -> TokenMeasurement: ...


class TokenProfilePort(Protocol):
    """Port for measuring tokens and checking context allowance against verified profile."""

    def measure(
        self,
        profile: ModelProfile,
        text: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> TokenMeasurement:
        """Measure token count with explicit accuracy basis."""
        ...


class SecretValuePort(Protocol):
    def expose_secret(self) -> str: ...


class SecretResolverPort(Protocol):
    """Port for resolving scoped credentials from trusted server-side state."""

    def resolve(
        self,
        service: str,
        tenant_id: UUID,
        workspace_id: UUID,
        secret_ref: str,
    ) -> SecretValuePort:
        """Resolve a secret reference within verified tenant and workspace boundaries."""
        ...
