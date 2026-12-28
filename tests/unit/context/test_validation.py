"""Semantic validation and UTF-8 bounds always precede the counter."""

from dataclasses import asdict, replace

import pytest
from agent_contracts.context_spec import ContextBuildRequest
from agent_runtime.context.planning.boundary import snapshot_from_dto
from agent_runtime.context.planning.models import ContextFailure, ContextPlan
from agent_runtime.context.planning.planner import ContextPlanner

from tests.unit.context.helpers import ConstantCounter, snapshot


@pytest.mark.parametrize(
    "case",
    [
        "duplicate_id",
        "duplicate_order",
        "decreasing_order",
        "mixed_retention",
        "mixed_priority",
        "missing_policy",
        "optional_policy",
        "missing_task",
        "optional_task",
        "optional_declaration",
        "missing_result",
        "missing_call",
        "wrong_ref",
        "wrong_group",
        "duplicate_call",
        "duplicate_result",
        "result_without_ref",
        "ref_on_data",
        "result_before_call",
        "too_many_segments",
        "invalid_utf8",
    ],
)
def test_invalid_semantics_never_reach_counter(case: str) -> None:
    source = snapshot("CORE-V08")
    segments = list(source.segments)
    match case:
        case "duplicate_id":
            segments[1] = replace(segments[1], segment_id=segments[0].segment_id)
        case "duplicate_order":
            segments[1] = replace(segments[1], order=0)
        case "decreasing_order":
            segments[0], segments[1] = segments[1], segments[0]
        case "mixed_retention":
            segments[3] = replace(segments[3], retention="mandatory")
        case "mixed_priority":
            segments[3] = replace(segments[3], priority=11)
        case "missing_policy":
            segments[0] = replace(segments[0], kind="summary_data")
        case "optional_policy":
            segments[0] = replace(segments[0], retention="optional")
        case "missing_task":
            segments[1] = replace(segments[1], kind="assistant_message")
        case "optional_task":
            segments[1] = replace(segments[1], retention="optional")
        case "optional_declaration":
            segments[2] = replace(segments[2], kind="tool_declaration", tool_call_ref=None)
        case "missing_result":
            segments.pop()
        case "missing_call":
            segments.pop(2)
        case "wrong_ref":
            segments[3] = replace(segments[3], tool_call_ref="other")
        case "wrong_group":
            segments[3] = replace(segments[3], group_id="other")
        case "duplicate_call":
            segments.insert(3, replace(segments[2], segment_id="second-call", order=3))
            segments[4] = replace(segments[4], order=4)
        case "duplicate_result":
            segments.append(replace(segments[3], segment_id="second-result", order=4))
        case "result_without_ref":
            segments[3] = replace(segments[3], tool_call_ref=None)
        case "ref_on_data":
            segments[0] = replace(segments[0], tool_call_ref="unexpected")
        case "result_before_call":
            segments[2], segments[3] = replace(segments[3], order=2), replace(segments[2], order=3)
        case "too_many_segments":
            segments = [
                replace(segments[0], segment_id=f"s-{i}", group_id=f"g-{i}", order=i)
                for i in range(257)
            ]
        case "invalid_utf8":
            segments[0] = replace(segments[0], content="\ud800")
    counter = ConstantCounter()

    result = ContextPlanner().plan(replace(source, segments=tuple(segments)), counter)

    assert isinstance(result, ContextFailure)
    assert result.code == "CONTEXT_INPUT_INVALID"
    assert counter.calls == []


@pytest.mark.parametrize("text", ["x", "á", "ệ", "😀"])
@pytest.mark.parametrize("extra", [0, 1])
def test_segment_limit_counts_utf8_bytes(text: str, extra: int) -> None:
    source = snapshot()
    size = 256 * 1024
    content = text * (size // len(text.encode("utf-8")))
    content += "x" * (size - len(content.encode("utf-8")) + extra)
    source = replace(
        source, segments=(replace(source.segments[0], content=content), source.segments[1])
    )
    counter = ConstantCounter()

    result = ContextPlanner().plan(source, counter)

    assert isinstance(result, ContextPlan if extra == 0 else ContextFailure)
    assert len(counter.calls) == (1 if extra == 0 else 0)
    if isinstance(result, ContextFailure):
        assert result.code == "CONTEXT_INPUT_INVALID"


@pytest.mark.parametrize("extra", [0, 1])
def test_total_content_limit_includes_all_optional_groups(extra: int) -> None:
    source = snapshot()
    # Four chunks of exactly 256 KiB total 1 MiB, using valid multibyte text.
    template = source.segments[1]
    segments = [
        replace(
            template,
            segment_id=f"s-{i}",
            group_id=f"g-{i}",
            order=i,
            content="😀" * 65536,
            kind="system_policy" if i == 0 else "user_message",
            retention="mandatory" if i < 2 else "optional",
        )
        for i in range(4)
    ]
    if extra:
        segments.append(
            replace(
                template,
                segment_id="extra",
                group_id="extra",
                order=4,
                retention="optional",
                content="x",
            )
        )
    counter = ConstantCounter()

    result = ContextPlanner().plan(replace(source, segments=tuple(segments)), counter)

    assert isinstance(result, ContextPlan if extra == 0 else ContextFailure)
    assert len(counter.calls) == (3 if extra == 0 else 0)


@pytest.mark.parametrize("extra", [0, 1])
def test_declaration_limit_is_aggregate_utf8_bytes(extra: int) -> None:
    source = snapshot()
    template = source.segments[1]
    declarations = tuple(
        replace(
            template,
            segment_id=f"d-{i}",
            group_id=f"gd-{i}",
            order=i + 2,
            kind="tool_declaration",
            content="á" * 32768,
        )
        for i in range(2)
    )
    if extra:
        declarations += (
            replace(
                template,
                segment_id="extra",
                group_id="extra",
                order=4,
                kind="tool_declaration",
                content="x",
            ),
        )
    counter = ConstantCounter()

    result = ContextPlanner().plan(
        replace(source, segments=source.segments + declarations), counter
    )

    assert isinstance(result, ContextPlan if extra == 0 else ContextFailure)
    assert len(counter.calls) == (1 if extra == 0 else 0)
    if not extra:
        assert all(s.kind == "tool_declaration" for s in counter.calls[0].segments[2:])


def test_multiple_completed_pairs_and_a_shared_mandatory_group_are_valid() -> None:
    source = snapshot("CORE-V08")
    pair = source.segments[2:]
    segments = (
        source.segments[0],
        replace(source.segments[1], group_id="g-policy"),
        *pair,
        replace(pair[0], segment_id="call-2", order=4, tool_call_ref="call-2"),
        replace(pair[1], segment_id="result-2", order=5, tool_call_ref="call-2"),
    )
    counter = ConstantCounter()

    result = ContextPlanner().plan(replace(source, segments=segments), counter)

    assert isinstance(result, ContextPlan)
    assert result.selected_group_ids == ("g-policy", "g-call")
    assert result.selected_segment_ids == ("policy", "task", "call", "result", "call-2", "result-2")
    assert len(counter.calls) == 2


@pytest.mark.parametrize("same_group", [False, True])
@pytest.mark.parametrize("reverse_results", [False, True])
def test_overlapping_tool_calls_are_outside_the_paired_core_protocol(
    same_group: bool, reverse_results: bool
) -> None:
    source = snapshot("CORE-V08")
    call, result = source.segments[2:]
    second_group = call.group_id if same_group else "g-second-call"
    second_call = replace(
        call, segment_id="call-2", group_id=second_group, order=3, tool_call_ref="call-2"
    )
    second_result = replace(
        result, segment_id="result-2", group_id=second_group, tool_call_ref="call-2"
    )
    results = (second_result, result) if reverse_results else (result, second_result)
    source = replace(
        source,
        segments=(
            *source.segments[:2],
            call,
            second_call,
            replace(results[0], order=4),
            replace(results[1], order=5),
        ),
    )
    # This is valid R1-A structure; rejection must come from semantic validation.
    request = asdict(source)
    request["schema_version"] = "1.0"
    request["profile"]["schema_version"] = "1.0"
    request["segments"] = list(request["segments"])
    source = snapshot_from_dto(ContextBuildRequest.model_validate(request))
    counter = ConstantCounter()

    outcome = ContextPlanner().plan(source, counter)

    assert isinstance(outcome, ContextFailure)
    assert outcome.code == "CONTEXT_INPUT_INVALID"
    assert counter.calls == []


def test_sequential_pairs_in_independent_groups_remain_supported() -> None:
    source = snapshot("CORE-V08")
    call, result = source.segments[2:]
    source = replace(
        source,
        segments=(
            *source.segments,
            replace(
                call, segment_id="call-2", group_id="g-second-call", order=4, tool_call_ref="call-2"
            ),
            replace(
                result,
                segment_id="result-2",
                group_id="g-second-call",
                order=5,
                tool_call_ref="call-2",
            ),
        ),
    )
    counter = ConstantCounter()

    outcome = ContextPlanner().plan(source, counter)

    assert isinstance(outcome, ContextPlan)
    assert outcome.selected_segment_ids == (
        "policy",
        "task",
        "call",
        "result",
        "call-2",
        "result-2",
    )
    assert len(counter.calls) == 3
