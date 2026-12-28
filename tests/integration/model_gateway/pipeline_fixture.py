"""Shared setup for real PostgreSQL Model Gateway tests."""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
import redis
from agent_contracts.model_contracts import (
    ContextLimits,
    ModelCapabilities,
    ModelGenerationRequest,
    ModelMessage,
    ModelPricing,
    ModelProfile,
)
from agent_runtime.auth import (
    RedisParentSessionVerifier,
    RuntimePrincipal,
    revalidate_runtime_authorization,
)
from agent_runtime.llm.adapters.http_provider import HttpModelAdapter
from agent_runtime.llm.authority import ModelAuthority, ModelBinding
from agent_runtime.llm.budget_ledger import PostgresModelBudgetLedger
from agent_runtime.llm.gateway import ModelGateway
from agent_runtime.llm.profile import TokenProfiler
from agent_runtime.llm.secrets import ScopedSecretResolver
from agent_runtime.settings import RuntimeSettings
from platform_common.rls import set_rls_context
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_REDIS_URL = ""


@pytest.fixture(scope="module")
def gateway_redis():
    from tests.integration.runtime.execution.test_admission import owned_redis_cluster

    global _REDIS_URL
    with owned_redis_cluster() as cluster:
        _REDIS_URL = cluster["url"]
        client = redis.Redis.from_url(_REDIS_URL)
        try:
            yield client
        finally:
            client.close()
            _REDIS_URL = ""


@pytest.fixture(autouse=True)
def real_parent_sessions(gateway_redis, monkeypatch):
    verifier = RedisParentSessionVerifier(RuntimeSettings(redis_url=_REDIS_URL))
    monkeypatch.setattr("agent_runtime.auth.get_parent_session_verifier", lambda *_: verifier)
    yield
    verifier.close()


def _principal(scope):
    return RuntimePrincipal(
        subject=f"caller-{scope['caller_id'].hex[:12]}",
        user_id=str(scope["caller_id"]),
        tenant_id=str(scope["tenant_id"]),
        workspace_id=str(scope["workspace_id"]),
        roles=("developer",),
        scopes=frozenset({"run:start"}),
        token_scopes=frozenset({"run:start"}),
        session_id=f"gw-{scope['caller_id'].hex}",
    )


def _authority(scope, factory, profile=None):
    @asynccontextmanager
    async def scoped_pg(tenant, workspace, user):
        async with factory() as session, session.begin():
            await set_rls_context(session, tenant_id=tenant, workspace_id=workspace, user_id=user)
            yield session

    async def check(principal):
        return await revalidate_runtime_authorization(
            principal,
            required_scope="run:start",
            session_factory=scoped_pg,
            settings=RuntimeSettings(redis_url=_REDIS_URL),
        )

    return ModelAuthority(
        {scope["model_id"]: ModelBinding(profile or _profile(), "https://api.testprovider.com/v1")},
        principal_check=check,
    )


@asynccontextmanager
async def _pipeline(database, handler, *, ledger=None, timeout=60):
    scope = _seed_scope(database["owner_url"])
    engine = create_async_engine(_async_url(database["app_url"]), poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = HttpModelAdapter(client, default_base_url="https://api.testprovider.com/v1")
        gateway = ModelGateway(
            budget_ledger=ledger or PostgresModelBudgetLedger(),
            secret_resolver=ScopedSecretResolver(),
            token_profiler=TokenProfiler(
                validated_utf8_models=frozenset({("test-provider", "test-model")})
            ),
            generation_adapter=adapter,
            streaming_adapter=adapter,
            authority=_authority(scope, factory),
            timeout_seconds=timeout,
        )
        try:
            yield scope, gateway, factory
        finally:
            await engine.dispose()


@asynccontextmanager
async def _raises(expected):
    with pytest.raises(expected):
        yield


def _response():
    return httpx.Response(
        200,
        json={
            "model": "test-model",
            "choices": [{"message": {"content": "test answer"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        },
    )


def _state(database, scope):
    with psycopg.connect(database["owner_url"]) as conn:
        return conn.execute(
            """SELECT r.status, b.reserved_usd, b.spent_usd,
            (SELECT count(*) FROM ops.model_usage u WHERE u.reservation_id=r.id)
            FROM ops.model_reservations r JOIN ops.workspace_budgets b ON b.id=r.budget_id
            WHERE r.tenant_id=%s AND r.workspace_id=%s""",
            (scope["tenant_id"], scope["workspace_id"]),
        ).fetchall()


def _async_url(url: str) -> str:
    parts = psycopg.conninfo.conninfo_to_dict(url)
    return (
        f"postgresql+asyncpg://{parts['user']}:{parts.get('password', '')}"
        f"@{parts['host']}:{parts['port']}/{parts['dbname']}"
    )


def _profile(
    *,
    context_window: int = 16_384,
    max_output: int = 1_000,
    cost_prompt: Decimal = Decimal("0.00001000"),
    cost_comp: Decimal = Decimal("0.00002000"),
    supports_stream: bool = True,
    supports_tools: bool = True,
) -> ModelProfile:
    return ModelProfile(
        provider="test-provider",
        model_id="test-model",
        capabilities=ModelCapabilities(
            supports_tools=supports_tools,
            supports_json_schema=True,
            supports_stream=supports_stream,
            supports_embeddings=False,
        ),
        context_limits=ContextLimits(
            context_window=context_window,
            max_input_tokens=context_window - max_output,
            max_output_tokens=max_output,
        ),
        pricing=ModelPricing(
            pricing_version="test-v1",
            cost_per_prompt_token_usd=cost_prompt,
            cost_per_completion_token_usd=cost_comp,
        ),
    )


def _seed_scope(
    owner_url: str,
    budget_limit_usd: Decimal = Decimal("1.00000000"),
    profile: ModelProfile | None = None,
    effective_settings: dict | None = None,
) -> dict[str, UUID]:
    tenant_id, workspace_id, model_id, agent_id, version_id, run_id, caller_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    from agent_contracts.manifest import build_agent_manifest, compute_bundle_sha256

    selected = profile or _profile()
    spec = {
        "schemaVersion": "1.0",
        "kind": "Agent",
        "metadata": {"name": "gw-agent"},
        "mode": "react",
        "modelRef": selected.model_id,
        "persona": {"instructions": "Synthetic Gateway integration test"},
        "limits": {"maxSteps": 1},
    }
    manifest = build_agent_manifest(
        agent_id=agent_id,
        slug="gw-agent",
        spec=spec,
        model={
            "modelConfigId": str(model_id),
            "provider": selected.provider,
            "providerModelId": selected.model_id,
            "effectiveSettings": effective_settings or {},
        },
    )
    with psycopg.connect(owner_url) as conn:
        conn.execute(
            "INSERT INTO iam.tenants (id, slug, name) VALUES (%s, %s, 'Gateway Tenant')",
            (tenant_id, f"gw-{tenant_id.hex[:12]}"),
        )
        conn.execute(
            "INSERT INTO iam.workspaces (tenant_id, id, slug, name) VALUES (%s, %s, %s, 'Gateway Workspace')",
            (tenant_id, workspace_id, f"gw-{workspace_id.hex[:12]}"),
        )
        conn.execute(
            "INSERT INTO iam.users (id, issuer, subject, display_name, email_normalized) VALUES (%s, %s, %s, %s, %s)",
            (
                caller_id,
                "https://gw.test",
                f"caller-{caller_id.hex[:12]}",
                "GW Caller",
                f"{caller_id.hex}@example.test",
            ),
        )
        conn.execute(
            "INSERT INTO catalog.model_configs (tenant_id, workspace_id, id, name, provider, provider_model_id) VALUES (%s, %s, %s, 'gw-model', %s, %s)",
            (tenant_id, workspace_id, model_id, selected.provider, selected.model_id),
        )
        conn.execute(
            "INSERT INTO catalog.agents (tenant_id, workspace_id, id, slug, display_name) VALUES (%s, %s, %s, 'gw-agent', 'GW Agent')",
            (tenant_id, workspace_id, agent_id),
        )
        conn.execute(
            """INSERT INTO catalog.agent_versions
            (tenant_id,workspace_id,id,agent_id,version,schema_version,frozen_spec,bundle_sha256,bundle_manifest,model_config_id)
            VALUES (%s,%s,%s,%s,1,'1.0',%s::jsonb,%s,%s::jsonb,%s)""",
            (
                tenant_id,
                workspace_id,
                version_id,
                agent_id,
                json.dumps(spec),
                compute_bundle_sha256(manifest),
                json.dumps(manifest),
                model_id,
            ),
        )
        conn.execute(
            "UPDATE catalog.agent_versions SET bindings_sealed_at = now() WHERE id = %s",
            (version_id,),
        )
        conn.execute(
            "INSERT INTO runtime.runs (tenant_id, workspace_id, id, agent_version_id, initiated_by, external_request_key) VALUES (%s, %s, %s, %s, %s, %s)",
            (tenant_id, workspace_id, run_id, version_id, caller_id, f"gw-{run_id.hex}"),
        )
        conn.execute(
            "INSERT INTO ops.workspace_budgets (tenant_id, workspace_id, budget_limit_usd, period_start, period_end) VALUES (%s, %s, %s, now() - interval '1 minute', now() + interval '1 day')",
            (tenant_id, workspace_id, budget_limit_usd),
        )
    with psycopg.connect(owner_url) as conn:
        conn.execute(
            "INSERT INTO iam.memberships (tenant_id,workspace_id,user_id,role) VALUES (%s,%s,%s,'developer')",
            (tenant_id, workspace_id, caller_id),
        )
    client = redis.Redis.from_url(_REDIS_URL)
    now = int(time.time())
    sid = f"gw-{caller_id.hex}"
    client.set(
        f"auth:session:{sid}",
        json.dumps(
            {
                "session_id": sid,
                "user_id": str(caller_id),
                "rotation_version": 1,
                "created_at": now,
                "idle_expires_at": now + 3600,
                "absolute_expires_at": now + 3600,
            }
        ),
        ex=3600,
    )
    client.close()
    return {
        "tenant_id": tenant_id,
        "workspace_id": workspace_id,
        "model_id": model_id,
        "run_id": run_id,
        "caller_id": caller_id,
    }


def _make_req(scope: dict[str, UUID], text_prompt: str = "Hello, agent!") -> ModelGenerationRequest:
    return ModelGenerationRequest(
        request_id=uuid4(),
        tenant_id=scope["tenant_id"],
        workspace_id=scope["workspace_id"],
        model_config_id=scope["model_id"],
        requested_provider="test-provider",
        requested_model="test-model",
        messages=[ModelMessage(role="user", content=text_prompt)],
    )
