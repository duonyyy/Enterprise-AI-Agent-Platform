"""Gemini counting, billable thinking and one-generation authorization regressions."""

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from agent_contracts.model_contracts import ModelMessage
from agent_runtime.llm.adapters.gemini_tokens import GeminiTokenCounter, text_count_payload
from agent_runtime.llm.adapters.http_provider import HttpModelAdapter
from agent_runtime.llm.composition import model_gateway_resources
from agent_runtime.llm.errors import (
    ModelInvalidResponseError,
    ModelPolicyDeniedError,
    ModelUnavailableError,
)
from agent_runtime.llm.gateway import ModelGateway
from agent_runtime.settings import RuntimeSettings

from tests.fixtures.model_generation import make_generation_request
from tests.helpers import live_gemini_acceptance as live


def test_counter_includes_system_instruction_and_scoped_key_without_generation():
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url.path.endswith(":countTokens")
        assert request.headers["x-goog-api-key"] == "synthetic-count-key"
        body = json.loads(request.content)["generateContentRequest"]
        assert body["systemInstruction"]["parts"] == [{"text": "system instruction"}]
        assert body["contents"][0]["parts"] == [{"text": "user evidence"}]
        return httpx.Response(200, json={"totalTokens": 29})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await GeminiTokenCounter(client).count(
                [
                    ModelMessage(role="system", content="system instruction"),
                    ModelMessage(role="user", content="user evidence"),
                ],
                model=live.MODEL,
                endpoint=live.ENDPOINT,
                auth_header="Bearer synthetic-count-key",
            )

    result = asyncio.run(check())
    assert result.input_tokens == 285 and result.basis == "unknown"
    assert len(calls) == 1


@pytest.mark.parametrize("value", [None, True, -1, "29", 1_048_577])
def test_invalid_counter_response_never_becomes_a_verified_measurement(value):
    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"totalTokens": value})
            )
        ) as client:
            await GeminiTokenCounter(client).count(
                [ModelMessage(role="user", content="synthetic")],
                model=live.MODEL,
                endpoint=live.ENDPOINT,
                auth_header="Bearer synthetic",
            )

    with pytest.raises(ModelInvalidResponseError):
        asyncio.run(check())


@pytest.mark.parametrize(
    "total, expected", [(25, 15), (13, 3), (None, None), (12, None), (True, None)]
)
def test_gemini_usage_includes_thinking_and_rejects_incomplete_accounting(total, expected):
    request = make_generation_request(requested_provider="gemini", requested_model=live.MODEL)
    body = {
        "model": live.MODEL,
        "choices": [{"message": {"content": "synthetic answer"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": total},
    }
    adapter = HttpModelAdapter(
        httpx.AsyncClient(), require_total=frozenset({request.model_config_id})
    )
    if expected is None:
        with pytest.raises(ModelInvalidResponseError):
            adapter._normalize_response(request, body)
    else:
        assert adapter._normalize_response(request, body).usage.output_tokens == expected


@pytest.mark.parametrize("network_failure", [False, True])
def test_durable_generation_permission_survives_retry_restart_and_unknown_network(
    tmp_path, monkeypatch, network_failure
):
    for name, value in {
        "RUN_LIVE_MODEL_TESTS": "1",
        "MODEL_LIVE_PROVIDER": "gemini",
        "MODEL_LIVE_MODEL": live.MODEL,
        "MODEL_LIVE_BASE_URL": live.ENDPOINT,
        "MODEL_LIVE_MAX_CALLS": "1",
        "MODEL_LIVE_MAX_USD": "0.10",
        "MODEL_LIVE_API_KEY": "synthetic-key",
        "STEP09A_LIVE_CALL_JOURNAL": str(tmp_path / "permission.json"),
    }.items():
        monkeypatch.setenv(name, value)
    sent = []

    def handler(request):
        if request.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 10})
        sent.append(request)
        if network_failure:
            raise httpx.ConnectError("synthetic network loss")
        return httpx.Response(
            200,
            json={
                "model": live.MODEL,
                "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
                "choices": [{"message": {"content": "synthetic answer"}}],
            },
        )

    monkeypatch.setattr(live, "PinnedEgressTransport", lambda *a, **k: httpx.MockTransport(handler))
    provider = live.LiveGeminiProvider(tmp_path)
    messages = [ModelMessage(role="user", content="synthetic question")]
    count = text_count_payload(messages, live.MODEL)
    generation = {
        "model": live.MODEL,
        "messages": [m.model_dump(mode="json") for m in messages],
        "stream": False,
        "max_tokens": 64,
    }
    try:
        provider.forward(f"/v1beta/models/{live.MODEL}:countTokens", count)
        if network_failure:
            with pytest.raises(httpx.ConnectError):
                provider.forward("/v1beta/openai/chat/completions", generation)
        else:
            assert provider.forward("/v1beta/openai/chat/completions", generation)[0] == 200
        with pytest.raises(FileExistsError):
            provider.forward("/v1beta/openai/chat/completions", generation)
        with pytest.raises(RuntimeError, match="already consumed"):
            live.LiveGeminiProvider(tmp_path)
        assert len(sent) == 1
        assert "synthetic-key" not in (tmp_path / "permission.json").read_text()
    finally:
        provider.close()


def test_count_outage_does_not_fabricate_a_measurement_or_retry():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503)

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await GeminiTokenCounter(client).count(
                [ModelMessage(role="user", content="synthetic")],
                model=live.MODEL,
                endpoint=live.ENDPOINT,
                auth_header="Bearer synthetic",
            )

    with pytest.raises(ModelUnavailableError):
        asyncio.run(check())
    assert len(calls) == 1


def test_source_revocation_blocks_remote_counting_before_generation_preparation():
    gateway = object.__new__(ModelGateway)
    gateway._response_store = None
    gateway._timeout = 30
    gateway._prepare = AsyncMock()
    deny = AsyncMock(side_effect=ModelPolicyDeniedError("Synthetic revoked source"))
    request = make_generation_request(requested_provider="gemini", requested_model=live.MODEL)
    gateway.remote_count_routes = frozenset({request.model_config_id})
    with pytest.raises(ModelPolicyDeniedError):
        asyncio.run(gateway.generate(None, request, principal=None, context_check=deny))
    gateway._prepare.assert_not_awaited()


@pytest.mark.parametrize(
    "environment, verified, allowed",
    [
        ("development", False, True),
        ("production", False, False),
        ("production", True, True),
        ("development", True, True),
    ],
)
def test_production_requires_verified_compatibility_bound(tmp_path, environment, verified, allowed):
    config = tmp_path / "routes.json"
    config.write_text(
        json.dumps(
            {
                "routes": [
                    {
                        "model_config_id": str(uuid4()),
                        "adapter": "openai-chat",
                        "endpoint_url": live.ENDPOINT,
                        "utf8_bound_verified": verified,
                        "token_policy": "utf8_bound"
                        if verified
                        else "gemini_count_tokens_estimate",
                        "profile": {
                            "provider": "gemini",
                            "modelId": live.MODEL,
                            "capabilities": {
                                "supportsTools": False,
                                "supportsJsonSchema": False,
                                "supportsStream": False,
                                "supportsEmbeddings": False,
                            },
                            "contextLimits": {"contextWindow": 16384, "maxOutputTokens": 2048},
                            "pricing": {
                                "pricingVersion": "synthetic-qualification-test",
                                "costPerPromptTokenUsd": "0.00000030",
                                "costPerCompletionTokenUsd": "0.00000250",
                            },
                        },
                    }
                ]
            }
        ),
        encoding="utf8",
    )

    async def check():
        async with model_gateway_resources(
            RuntimeSettings(
                _env_file=None,
                model_gateway_allow_local_endpoints=False,
                environment=environment,
                model_gateway_config_path=str(config),
            )
        ) as gateway:
            assert allowed
            assert bool(gateway.knowledge_compaction_profiles) == verified
            assert bool(gateway.remote_count_routes) != verified

    if allowed:
        asyncio.run(check())
    else:
        with pytest.raises(ValueError, match="Unverified compatibility"):
            asyncio.run(check())


def test_local_counter_does_not_claim_vendor_verified_upper_bound():
    async def check():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"totalTokens": 10}))
        ) as client:
            return await GeminiTokenCounter(client).count(
                [ModelMessage(role="user", content="synthetic")],
                model=live.MODEL,
                endpoint=live.ENDPOINT,
                auth_header="Bearer synthetic",
            )

    measurement = asyncio.run(check())
    assert measurement.basis == "unknown"
    assert measurement.input_tokens == 266


def test_multiturn_native_projection_preserves_roles():
    messages = [
        ModelMessage(role="user", content="first"),
        ModelMessage(role="assistant", content="second"),
        ModelMessage(role="user", content="third"),
    ]
    body = text_count_payload(messages, "other-model")["generateContentRequest"]
    assert [item["role"] for item in body["contents"]] == ["user", "model", "user"]


def test_production_route_isolation_and_multiple_local_counters(tmp_path):
    import hashlib
    from pathlib import Path
    from uuid import UUID

    from agent_runtime.application.execution.context_adapter import TextContextRoutes
    from agent_runtime.application.execution.knowledge_compaction import KnowledgeCompaction
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel

    config = json.loads(
        (Path(__file__).parents[3] / "examples/model-gateway.routes.json").read_text()
    )
    first, second, third = config["routes"]
    first.update(token_policy="utf8_bound", utf8_bound_verified=True)
    # Same vendor and model do not grant another endpoint the first route's bound.
    second["profile"] = first["profile"]
    tokenizer = tmp_path / "tokenizer.json"
    Tokenizer(WordLevel({"[UNK]": 0}, unk_token="[UNK]")).save(str(tokenizer))
    third.update(
        token_policy="tokenizer_bound",
        tokenizer={
            "path": str(tokenizer),
            "sha256": hashlib.sha256(tokenizer.read_bytes()).hexdigest(),
            "framing_tokens": 50,
            "bound_verified": True,
        },
    )
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    settings = RuntimeSettings(
        _env_file=None,
        environment="production",
        model_gateway_config_path=str(path),
        run_knowledge_compaction_enabled=True,
    )

    async def check():
        async with model_gateway_resources(settings) as gateway:
            ids = {UUID(item["model_config_id"]) for item in [first, third]}
            assert set(gateway.r1c_profiles) == set(gateway.knowledge_compaction_profiles) == ids
            context = TextContextRoutes(
                gateway.r1c_profiles, counter_evidence=gateway.counter_evidence
            )
            compactor = KnowledgeCompaction(None, gateway, None, settings)
            for key in ids:
                profile = gateway.r1c_profiles[key]
                state = {
                    "model_config_id": str(key),
                    "agent_version_id": str(uuid4()),
                    "requested_provider": profile.provider,
                    "requested_model": profile.model_id,
                    "settings": {"max_output_tokens": 4096},
                }
                assert context.resolve(state).profile.context_window_tokens == 32768
                assert compactor.enabled(dict(state, graph_revision="document_qa_v1"))
                measurement = gateway.local_token_profiler(key).measure(profile, "hello")
                assert measurement.input_tokens == (
                    51 if str(key) == third["model_config_id"] else 261
                )
            denied = UUID(second["model_config_id"])
            assert (
                gateway.local_token_profiler(denied)
                .measure(gateway.r1c_profiles[UUID(first["model_config_id"])], "hello")
                .basis
                == "unknown"
            )

    asyncio.run(check())
    tokenizer.write_text("changed")
    with pytest.raises(ValueError, match="digest mismatch"):
        asyncio.run(check())


def test_verified_gemini_compat_envelope_keeps_tools_schema_and_history():
    from agent_contracts.model_contracts import ModelToolDefinition

    request = make_generation_request(
        requested_provider="gemini",
        requested_model="other-model",
        settings={"max_output_tokens": 4096},
        messages=[ModelMessage(role=role, content=role) for role in ("user", "assistant", "user")],
        tools=[
            ModelToolDefinition(
                type="function", function={"name": "lookup", "parameters": {"type": "object"}}
            )
        ],
        response_format={"type": "json_schema", "jsonSchema": {"type": "object"}},
    )

    async def prepare():
        from agent_runtime.llm.authority import ModelBinding
        from agent_runtime.llm.composition import ModelRoute
        from agent_runtime.llm.profile import TokenProfiler

        route = ModelRoute.model_validate(
            {
                "model_config_id": request.model_config_id,
                "adapter": "openai-chat",
                "endpoint_url": "https://gateway.example.org/v1",
                "utf8_bound_verified": True,
                "profile": {
                    "provider": request.requested_provider,
                    "modelId": request.requested_model,
                    "contextLimits": {"contextWindow": 65536, "maxOutputTokens": 8192},
                    "capabilities": {
                        "supportsTools": True,
                        "supportsJsonSchema": True,
                        "supportsStream": False,
                        "supportsEmbeddings": False,
                    },
                    "pricing": {
                        "pricingVersion": "fixture",
                        "costPerPromptTokenUsd": "0.00001",
                        "costPerCompletionTokenUsd": "0.00002",
                    },
                },
            }
        )
        gateway = ModelGateway(
            generation_adapter=None,
            budget_ledger=AsyncMock(),
            secret_resolver=AsyncMock(),
            authority=AsyncMock(),
            token_profiler=TokenProfiler(
                validated_utf8_models=frozenset(
                    {(request.requested_provider, request.requested_model)}
                )
            ),
        )
        settings = {**request.settings, "response_format": request.response_format}
        gateway._authorize = AsyncMock(
            return_value=(ModelBinding(route.profile, route.endpoint_url), "ref", settings)
        )
        prepared, _, envelope = await gateway._prepare(
            AsyncMock(), request.model_copy(update={"settings": settings}), None, None, None
        )
        assert envelope.max_output_tokens == 4096
        route.profile.capabilities.supports_tools = False
        with pytest.raises(ModelPolicyDeniedError, match="Unsupported model capability"):
            await gateway._prepare(AsyncMock(), prepared, None, None, None)
        return prepared

    payload = HttpModelAdapter._build_payload(asyncio.run(prepare()), completion_limit=True)
    assert len(payload["messages"]) == 3
    assert payload["tools"][0]["function"]["name"] == "lookup"
    assert payload["response_format"]["json_schema"]["schema"] == {"type": "object"}
    assert payload["max_completion_tokens"] == 4096 and "max_tokens" not in payload
