"""Local full-request counter for a server-pinned text compaction route."""

from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

from agent_contracts.manifest import canonicalize_json
from agent_contracts.model_contracts import ModelGenerationRequest, ModelProfile

from agent_runtime.context.planning.models import (
    ContextCandidate,
    InputMeasurement,
    ModelContextProfile,
)
from agent_runtime.llm.ports import TokenProfilePort
from agent_runtime.llm.request_measurement import measure_generation_request


@dataclass(frozen=True, slots=True)
class CompactionRequestCounter:
    """Render each candidate through the same request builder used for dispatch.

    Composition supplies the local profiler and renderer. This adapter does not
    qualify tokenizers or turn an unknown measurement into a verified bound.
    """

    context_profile: ModelContextProfile
    model_profile_json: bytes = field(repr=False)
    model_config_id: UUID
    settings_json: bytes = field(repr=False)
    profiler: TokenProfilePort = field(repr=False)
    render: Callable[[ContextCandidate], ModelGenerationRequest] = field(repr=False)

    def measure(self, candidate: ContextCandidate) -> InputMeasurement | None:
        profile = ModelProfile.model_validate_json(self.model_profile_json)
        pinned = self.context_profile
        if (
            candidate.profile != pinned
            or candidate.mode != "text_tools"
            or pinned.profile_kind != "provider"
            or pinned.measurement_basis != "validated_upper_bound"
            or (pinned.provider_ref, pinned.model_ref) != (profile.provider, profile.model_id)
            or pinned.context_window_tokens > profile.context_limits.context_window
            or pinned.max_output_tokens > profile.context_limits.max_output_tokens
            or (
                profile.context_limits.max_input_tokens is not None
                and (
                    pinned.input_token_limit is None
                    or pinned.input_token_limit > profile.context_limits.max_input_tokens
                )
            )
        ):
            return None
        request = self.render(candidate)
        settings = request.settings or {}
        if (
            request.model_config_id != self.model_config_id
            or (request.requested_provider, request.requested_model)
            != (profile.provider, profile.model_id)
            or canonicalize_json(settings) != self.settings_json
            or settings.get("max_output_tokens") != candidate.output_reserve_tokens
            or settings.get("response_format")
            or request.response_format is not None
            or request.tools
            or len(request.messages) != 2
            or [message.role for message in request.messages] != ["system", "user"]
            or any(
                message.tool_calls or message.tool_call_id or message.name
                for message in request.messages
            )
        ):
            return None
        measurement = measure_generation_request(self.profiler, profile, request, None)
        if (
            measurement.basis != "validated_upper_bound"
            or measurement.profile_revision != profile.schema_version
        ):
            return None
        return InputMeasurement(
            measurement.input_tokens,
            measurement.basis,
            pinned.profile_revision,
            pinned.renderer_revision,
        )
