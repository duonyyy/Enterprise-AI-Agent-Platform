"""Startup composition from a maintainer-provisioned file, never request-supplied URLs."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from agent_contracts.model_contracts import ModelProfile
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_runtime.knowledge.embeddings import EMBEDDING_MODEL, E5EmbeddingModel
from agent_runtime.llm.adapters.egress import PinnedEgressTransport
from agent_runtime.llm.adapters.gemini_tokens import GeminiTokenCounter, count_tokens_url
from agent_runtime.llm.adapters.http_provider import HttpModelAdapter
from agent_runtime.llm.authority import (
    ModelAuthority,
    ModelBinding,
    PrincipalCheck,
    check_runtime_principal,
)
from agent_runtime.llm.budget_ledger import PostgresModelBudgetLedger
from agent_runtime.llm.embedding_adapter import E5EmbeddingAdapter
from agent_runtime.llm.gateway import ModelGateway
from agent_runtime.llm.ports import TokenProfilePort
from agent_runtime.llm.profile import PinnedTokenizerProfiler, TokenProfiler
from agent_runtime.llm.response_receipt import EncryptedResponseStore
from agent_runtime.llm.secrets import ScopedSecretResolver
from agent_runtime.settings import RuntimeSettings


class TokenizerBound(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    path: Path
    sha256: str = Field(pattern="^[a-f0-9]{64}$")
    framing_tokens: int = Field(strict=True, gt=0)
    bound_verified: StrictBool


class ModelRoute(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    model_config_id: UUID
    profile: ModelProfile
    adapter: Literal["openai-chat", "e5"]
    endpoint_url: str | None = None
    utf8_bound_verified: StrictBool = False
    token_policy: (
        Literal["utf8_bound", "tokenizer_bound", "gemini_count_tokens_estimate"] | None
    ) = None
    tokenizer: TokenizerBound | None = None
    output_parameter: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    billing_policy: Literal["total_tokens", "completion_tokens"] = "total_tokens"

    @model_validator(mode="after")
    def validate_policy(self) -> ModelRoute:
        if self.token_policy == "tokenizer_bound":
            if self.tokenizer is None or not self.tokenizer.bound_verified:
                raise ValueError("Tokenizer policy requires a verified bound")
        elif self.tokenizer is not None:
            raise ValueError("Unexpected tokenizer")
        if self.adapter == "e5":
            if self.token_policy or self.utf8_bound_verified:
                raise ValueError("E5 uses its own tokenizer")
            return self
        if self.utf8_bound_verified:
            if self.token_policy not in (None, "utf8_bound"):
                raise ValueError("Conflicting token policies")
            self.token_policy = "utf8_bound"
        elif self.token_policy == "utf8_bound":
            raise ValueError("UTF-8 policy requires verified framing and tokenizer")
        if self.token_policy == "gemini_count_tokens_estimate":
            caps = self.profile.capabilities
            if caps.supports_tools or caps.supports_json_schema or caps.supports_stream:
                raise ValueError("Native estimate requires a text-only profile")
            if self.billing_policy != "total_tokens":
                raise ValueError("Native estimate requires total usage")
        return self


class GatewayConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    routes: list[ModelRoute]


@asynccontextmanager
async def model_gateway_resources(
    settings: RuntimeSettings,
    *,
    principal_check: PrincipalCheck = check_runtime_principal,
    response_store: EncryptedResponseStore | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> AsyncIterator[ModelGateway]:
    """Absent config is an empty fail-closed gateway; invalid config fails startup."""
    config = GatewayConfiguration(routes=[])
    if settings.model_gateway_config_path:
        config = GatewayConfiguration.model_validate_json(
            Path(settings.model_gateway_config_path).read_bytes()
        )
    if len({r.model_config_id for r in config.routes}) != len(config.routes):
        raise ValueError("Duplicate model route")
    allow_local = settings.model_gateway_allow_local_endpoints
    if allow_local and settings.environment not in {"development", "test"}:
        raise ValueError("Local model endpoints require development/test environment")
    endpoints: list[str] = []
    count_endpoints: list[str] = []
    remote_counts: set[UUID] = set()
    for route in config.routes:
        if route.model_config_id == settings.run_r1c_model_config_id:
            raise ValueError("Offline R1-C model configuration cannot have an outbound route")
        if route.adapter == "openai-chat":
            if route.endpoint_url is None:
                raise ValueError("HTTP model route requires an endpoint")
            if route.profile.capabilities.supports_embeddings:
                raise ValueError("HTTP embedding adapter is not configured")
            endpoints.append(route.endpoint_url)
            if route.token_policy == "gemini_count_tokens_estimate":
                if settings.environment not in {"development", "test"}:
                    raise ValueError("Unverified compatibility framing cannot admit production")
                remote_counts.add(route.model_config_id)
                count_endpoints.append(count_tokens_url(route.endpoint_url, route.profile.model_id))
        elif (
            route.endpoint_url is not None
            or route.profile.model_id != EMBEDDING_MODEL
            or route.profile.provider != "local"
        ):
            raise ValueError("E5 route must use the pinned local model")
    client = httpx.AsyncClient(
        transport=PinnedEgressTransport(
            endpoints, allow_local=allow_local, exact_endpoints=count_endpoints
        ),
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(settings.model_gateway_timeout_seconds, connect=10),
    )
    secrets = ScopedSecretResolver()
    embedding: E5EmbeddingAdapter | None = None
    try:
        if any(r.adapter == "e5" for r in config.routes):
            if not settings.e5_model_snapshot:
                raise ValueError("E5_MODEL_SNAPSHOT must be provisioned offline")
            model = await asyncio.to_thread(E5EmbeddingModel, Path(settings.e5_model_snapshot))
            embedding = E5EmbeddingAdapter(model, validate_normalization=True)
        http_adapter = HttpModelAdapter(
            client,
            allow_local_endpoints=allow_local,
            completion_limit_routes=frozenset(
                r.model_config_id
                for r in config.routes
                if r.output_parameter == "max_completion_tokens"
            ),
            require_total=frozenset(
                r.model_config_id for r in config.routes if r.billing_policy == "total_tokens"
            ),
        )
        ready: set[str] = set()
        text_profiles: dict[UUID, ModelProfile] = {}
        local_profiles: dict[UUID, TokenProfilePort] = {}
        evidence: dict[UUID, str] = {}
        for route in config.routes:
            pricing = route.profile.pricing
            if pricing is None:
                continue
            if route.adapter == "openai-chat" and route.token_policy:
                if spec := route.tokenizer:
                    local_profiles[route.model_config_id] = await asyncio.to_thread(
                        PinnedTokenizerProfiler, spec.path, spec.sha256, spec.framing_tokens
                    )
                    evidence[route.model_config_id] = (
                        f"tokenizer:{spec.sha256}:{spec.framing_tokens}"
                    )
                elif route.utf8_bound_verified:
                    local_profiles[route.model_config_id] = TokenProfiler(
                        validated_utf8_models=frozenset(
                            {(route.profile.provider, route.profile.model_id)}
                        )
                    )
                ready.add("generation")
                text_profiles[route.model_config_id] = route.profile
                if route.profile.capabilities.supports_stream:
                    ready.add("streaming")
            elif (
                route.adapter == "e5"
                and embedding is not None
                and route.profile.capabilities.supports_embeddings
                and pricing.cost_per_prompt_token_usd == 0
                and pricing.cost_per_completion_token_usd == 0
            ):
                ready.add("embeddings")
        yield ModelGateway(
            budget_ledger=PostgresModelBudgetLedger(),
            secret_resolver=secrets,
            token_profiler=TokenProfiler(),
            route_profilers=local_profiles,
            counter_evidence=evidence,
            generation_adapter=http_adapter if endpoints else None,
            streaming_adapter=http_adapter if endpoints else None,
            embedding_adapter=embedding,
            authority=ModelAuthority(
                {r.model_config_id: ModelBinding(r.profile, r.endpoint_url) for r in config.routes},
                principal_check=principal_check,
            ),
            timeout_seconds=settings.model_gateway_timeout_seconds,
            ready_capabilities=frozenset(ready),
            response_store=response_store,
            session_factory=session_factory,
            remote_counter=GeminiTokenCounter(client) if count_endpoints else None,
            remote_count_routes=frozenset(remote_counts),
            admitted_routes=frozenset(text_profiles),
            r1c_profiles=text_profiles,
            knowledge_compaction_profiles={
                key: profile for key, profile in text_profiles.items() if key not in remote_counts
            },
        )
    finally:
        try:
            if embedding is not None:
                await embedding.aclose()
        finally:
            try:
                await client.aclose()
            finally:
                secrets.close()
