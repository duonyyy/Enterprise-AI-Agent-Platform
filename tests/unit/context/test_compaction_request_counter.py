"""Controlled local counter parity and pin-denial tests, without provider qualification."""

from dataclasses import replace
from uuid import UUID

import pytest
from agent_contracts.manifest import canonicalize_json
from agent_contracts.model_contracts import ModelGenerationRequest, ModelMessage, ModelProfile
from agent_runtime.application.execution.compaction_counter import CompactionRequestCounter
from agent_runtime.context.planning.models import ContextCandidate
from agent_runtime.llm.profile import TokenProfiler

from tests.unit.context.helpers import snapshot


def counter_case(*, verified=True):
    source = snapshot()
    profile = ModelProfile.model_validate(
        {
            "provider": "controlled",
            "modelId": "fixture",
            "capabilities": {
                "supportsTools": False,
                "supportsJsonSchema": False,
                "supportsStream": False,
                "supportsEmbeddings": False,
            },
            "contextLimits": {"contextWindow": 16000, "maxOutputTokens": 2048},
        }
    )
    assert source.profile
    context_profile = replace(
        source.profile,
        profile_kind="provider",
        provider_ref="controlled",
        model_ref="fixture",
        measurement_basis="validated_upper_bound",
    )
    candidate = ContextCandidate(context_profile, "text_tools", 1024, 128, source.segments)

    def render(current):
        return ModelGenerationRequest(
            requestId=UUID(int=1),
            tenantId=UUID(int=2),
            workspaceId=UUID(int=3),
            modelConfigId=UUID(int=4),
            requestedProvider="controlled",
            requestedModel="fixture",
            settings={"max_output_tokens": 1024},
            messages=[
                ModelMessage(role="system", content="Platform policy"),
                ModelMessage(
                    role="user", content="\n".join(segment.content for segment in current.segments)
                ),
            ],
        )

    counter = CompactionRequestCounter(
        context_profile,
        profile.model_dump_json().encode(),
        UUID(int=4),
        canonicalize_json({"max_output_tokens": 1024}),
        TokenProfiler(
            validated_utf8_models=frozenset({("controlled", "fixture")})
            if verified
            else frozenset()
        ),
        render,
    )
    return counter, candidate


def test_full_request_count_matches_gateway_envelope_with_unicode():
    counter, candidate = counter_case()
    segment = replace(candidate.segments[0], content='Dữ liệu\n"evidence" 🙂')
    candidate = replace(candidate, segments=(segment, *candidate.segments[1:]))
    request = counter.render(candidate)
    # The independent expectation preserves the pre-change Gateway representation.
    envelope = canonicalize_json(
        {
            "messages": [message.model_dump(mode="json") for message in request.messages],
            "response_format": None,
        }
    )
    measured = counter.measure(candidate)
    assert measured and measured.input_tokens == len(envelope) + 256
    assert measured.profile_revision == candidate.profile.profile_revision
    assert measured.renderer_revision == candidate.profile.renderer_revision


def test_unknown_profile_is_not_promoted_to_bound():
    counter, candidate = counter_case(verified=False)
    assert counter.measure(candidate) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"model_config_id": UUID(int=9)},
        {"requested_model": "different"},
        {"settings": {"max_output_tokens": 32}},
        {"settings": {"max_output_tokens": 1024, "temperature": 0.7}},
        {"messages": [ModelMessage(role="system", content="wrong topology")]},
        {"response_format": {}},
    ],
)
def test_rendered_request_pin_changes_are_denied(changes):
    counter, candidate = counter_case()
    request = counter.render(candidate).model_copy(update=changes)
    counter = replace(counter, render=lambda _: request)
    assert counter.measure(candidate) is None


def test_context_profile_changes_are_denied_before_render():
    counter, candidate = counter_case()
    candidate = replace(candidate, profile=replace(candidate.profile, renderer_revision="changed"))

    def forbidden(_):
        pytest.fail("A mismatched profile must not reach the renderer")

    assert replace(counter, render=forbidden).measure(candidate) is None
