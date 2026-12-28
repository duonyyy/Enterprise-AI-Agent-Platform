"""Gemini text-only token admission through the same scoped, pinned egress boundary."""

from __future__ import annotations

import re

import httpx
from agent_contracts.model_contracts import ModelMessage, TokenMeasurement

from agent_runtime.llm.errors import (
    ModelAuthError,
    ModelInvalidResponseError,
    ModelPolicyDeniedError,
    ModelRateLimitedError,
    ModelUnavailableError,
)

# Count the native message envelope; retain a conservative allowance for the
# OpenAI compatibility layer's text-only framing. No tools, media or schemas.
TEXT_FRAMING_RESERVE = 256


def count_tokens_url(endpoint: str, model: str) -> str:
    url = httpx.URL(endpoint)
    if not url.path.rstrip("/").endswith("/openai") or not re.fullmatch(r"[a-zA-Z0-9.-]+", model):
        raise ModelPolicyDeniedError("Unsupported Gemini counting route")
    base = url.path.rstrip("/").removesuffix("/openai")
    return str(url.copy_with(path=f"{base}/models/{model}:countTokens"))


class GeminiTokenCounter:
    framing_reserve = TEXT_FRAMING_RESERVE

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def count(
        self,
        messages: list[ModelMessage],
        *,
        model: str,
        endpoint: str,
        auth_header: str,
    ) -> TokenMeasurement:
        total = await self.count_native(
            messages, model=model, endpoint=endpoint, auth_header=auth_header
        )
        return TokenMeasurement(
            input_tokens=total + TEXT_FRAMING_RESERVE,
            basis="unknown",
            profile_revision="gemini-countTokens-text-v1",
        )

    async def count_native(
        self,
        messages: list[ModelMessage],
        *,
        model: str,
        endpoint: str,
        auth_header: str,
    ) -> int:
        body = text_count_payload(messages, model)
        try:
            response = await self._client.post(
                count_tokens_url(endpoint, model),
                json=body,
                headers={"x-goog-api-key": auth_header.removeprefix("Bearer ")},
                timeout=30,
                follow_redirects=False,
            )
        except httpx.HTTPError:
            raise ModelUnavailableError("Gemini token counting unavailable") from None
        if response.status_code in {401, 403}:
            raise ModelAuthError("Gemini token counting authentication failed")
        if response.status_code == 429:
            raise ModelRateLimitedError("Gemini token counting quota exceeded")
        if response.status_code != 200:
            raise ModelUnavailableError(
                f"Gemini token counting failed (HTTP {response.status_code})"
            )
        if len(response.content) > 65536:
            raise ModelInvalidResponseError("Oversized Gemini token count")
        try:
            total = response.json()["totalTokens"]
        except (ValueError, KeyError, TypeError):
            raise ModelInvalidResponseError("Invalid Gemini token count") from None
        if type(total) is not int or not 0 <= total <= 1_048_576:
            raise ModelInvalidResponseError("Invalid Gemini token count")
        return total


def text_count_payload(messages: list[ModelMessage], model: str) -> dict[str, object]:
    """Native text envelope corresponding to the supported chat completion turn."""
    if (
        not messages
        or sum(len((message.content or "").encode("utf8")) for message in messages) > 131072
    ):
        raise ModelPolicyDeniedError("Gemini counting text envelope exceeds its limit")
    payload: dict[str, object] = {"model": f"models/{model}"}
    contents: list[dict[str, object]] = []
    for message in messages:
        if (
            not isinstance(message.content, str)
            or message.tool_calls
            or message.tool_call_id
            or message.name
            or message.role not in {"system", "user", "assistant"}
        ):
            raise ModelPolicyDeniedError("Gemini counting requires plain text messages")
        part = {"parts": [{"text": message.content}]}
        if message.role == "system":
            if "systemInstruction" in payload or contents:
                raise ModelPolicyDeniedError("Duplicate Gemini system instruction")
            payload["systemInstruction"] = part
        else:
            contents.append({"role": "model" if message.role == "assistant" else "user", **part})
    if not contents:
        raise ModelPolicyDeniedError("Gemini counting requires conversation content")
    # countTokens accepts a GenerateContentRequest to include system text.
    payload["contents"] = contents
    return {"generateContentRequest": payload}
