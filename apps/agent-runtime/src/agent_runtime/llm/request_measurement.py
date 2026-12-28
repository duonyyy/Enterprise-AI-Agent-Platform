"""Canonical request measurement shared by local planning and Gateway admission."""

from typing import Any

from agent_contracts.manifest import canonicalize_json
from agent_contracts.model_contracts import (
    ModelGenerationRequest,
    ModelProfile,
    TokenMeasurement,
)

from agent_runtime.llm.ports import TokenProfilePort


def measure_generation_request(
    profiler: TokenProfilePort,
    profile: ModelProfile,
    request: ModelGenerationRequest,
    response_format: dict[str, Any] | None,
) -> TokenMeasurement:
    """Use the Gateway envelope, including roles, optional fields and tool schemas."""
    return profiler.measure(
        profile,
        canonicalize_json(
            {
                "messages": [message.model_dump(mode="json") for message in request.messages],
                "response_format": response_format,
            }
        ).decode(),
        tools=[tool.model_dump() for tool in request.tools] if request.tools else None,
    )
