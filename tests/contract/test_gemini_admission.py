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

from tests.contract.test_model_gateway_adapters import _make_sample_request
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
            return await GeminiTokenCounter(client, synthetic_qualification=True).count(
                [
                    ModelMessage(role="system", content="system instruction"),
                    ModelMessage(role="user", content="user evidence"),
                ],
                model=live.MODEL,
                endpoint=live.ENDPOINT,
                auth_header="Bearer synthetic-count-key",
            )

    result = asyncio.run(check())
    assert result.input_tokens == 285 and result.basis == "validated_upper_bound"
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
    request = _make_sample_request(requested_provider="gemini", requested_model=live.MODEL)
    body = {
        "model": live.MODEL,
        "choices": [{"message": {"content": "synthetic answer"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": total},
    }
    adapter = HttpModelAdapter(httpx.AsyncClient())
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
    request = _make_sample_request(requested_provider="gemini", requested_model=live.MODEL)
    with pytest.raises(ModelPolicyDeniedError):
        asyncio.run(gateway.generate(None, request, principal=None, context_check=deny))
    gateway._prepare.assert_not_awaited()


@pytest.mark.parametrize(
    "environment, local_enabled, allowed",
    [
        ("development", False, False),
        ("production", False, False),
        ("production", True, False),
        ("development", True, True),
    ],
)
def test_gemini_serving_requires_explicit_development_opt_in(
    tmp_path, environment, local_enabled, allowed
):
    config = tmp_path / "routes.json"
    config.write_text(
        json.dumps(
            {
                "routes": [
                    {
                        "model_config_id": str(uuid4()),
                        "adapter": "openai-chat",
                        "endpoint_url": live.ENDPOINT,
                        "utf8_bound_verified": False,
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
                environment=environment,
                model_gateway_config_path=str(config),
                model_gateway_gemini_local_enabled=local_enabled,
            )
        ) as gateway:
            assert allowed
            assert gateway._gemini_local_estimates_allowed is True

    if allowed:
        asyncio.run(check())
    else:
        with pytest.raises(ValueError, match="synthetic acceptance"):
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
