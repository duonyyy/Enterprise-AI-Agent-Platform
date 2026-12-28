"""Budget boundaries and measurement/profile provenance fail closed."""

from dataclasses import replace
from typing import cast

import pytest
from agent_runtime.context.planning.models import ContextFailure, ContextPlan, InputMeasurement
from agent_runtime.context.planning.planner import ContextPlanner, input_allowance

from tests.unit.context.helpers import ConstantCounter, VectorCounter, snapshot


@pytest.mark.parametrize("limit,expected", [(None, 2944), (1000, 1000), (4000, 2944)])
def test_allowance_uses_minimum_when_separate_input_limit_exists(
    limit: int | None, expected: int
) -> None:
    profile = snapshot().profile
    assert profile is not None
    assert input_allowance(replace(profile, input_token_limit=limit), 1024, 128) == expected


@pytest.mark.parametrize(
    "field,value",
    [
        ("output_reserve_tokens", 2049),
        ("output_reserve_tokens", 0),
        ("output_reserve_tokens", -1),
        ("output_reserve_tokens", True),
        ("safety_margin_tokens", 0),
        ("safety_margin_tokens", 3072),
        ("safety_margin_tokens", 4096),
    ],
)
def test_invalid_budget_is_rejected_before_measurement(field: str, value: object) -> None:
    # Deliberately malformed runtime values exercise defensive checks, not coercion.
    source = (
        replace(snapshot(), output_reserve_tokens=cast(int, value))
        if field == "output_reserve_tokens"
        else replace(snapshot(), safety_margin_tokens=cast(int, value))
    )
    counter = ConstantCounter()
    result = ContextPlanner().plan(source, counter)
    assert isinstance(result, ContextFailure)
    assert result.code == "CONTEXT_INVALID_BUDGET"
    assert counter.calls == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("context_window_tokens", 0),
        ("context_window_tokens", 2),
        ("context_window_tokens", True),
        ("max_output_tokens", -1),
        ("input_token_limit", 0),
        ("input_token_limit", False),
        ("input_token_limit", 2147483648),
    ],
)
def test_invalid_profile_limits_do_not_measure(field: str, value: object) -> None:
    source = snapshot()
    assert source.profile is not None
    profile = source.profile
    if field == "context_window_tokens":
        profile = replace(profile, context_window_tokens=cast(int, value))
    elif field == "max_output_tokens":
        profile = replace(profile, max_output_tokens=cast(int, value))
    else:
        profile = replace(profile, input_token_limit=cast(int, value))
    source = replace(source, profile=profile)
    counter = ConstantCounter()
    result = ContextPlanner().plan(source, counter)
    assert isinstance(result, ContextFailure)
    assert result.code == "CONTEXT_INVALID_BUDGET"
    assert counter.calls == []


@pytest.mark.parametrize("count,code", [(2944, None), (2945, "CONTEXT_BUDGET_EXCEEDED")])
def test_mandatory_at_allowance_and_allowance_plus_one(count: int, code: str | None) -> None:
    counter = ConstantCounter(count)
    result = ContextPlanner().plan(snapshot(), counter)
    assert len(counter.calls) == 1
    if code:
        assert isinstance(result, ContextFailure)
        assert result.code == code
    else:
        assert isinstance(result, ContextPlan)
        assert result.input_allowance_tokens == result.measurement.input_tokens == 2944


def test_smallest_positive_budget_and_exact_max_output_reserve() -> None:
    source = snapshot()
    assert source.profile is not None
    source = replace(
        source,
        profile=replace(source.profile, context_window_tokens=3, max_output_tokens=1),
        output_reserve_tokens=1,
        safety_margin_tokens=1,
    )
    result = ContextPlanner().plan(source, ConstantCounter(1))
    assert isinstance(result, ContextPlan)
    assert result.input_allowance_tokens == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("input_tokens", None),
        ("input_tokens", -1),
        ("input_tokens", True),
        ("input_tokens", 1.0),
        ("input_tokens", "800"),
        ("input_tokens", 2147483648),
        ("basis", "unknown"),
        ("basis", "provider_exact"),
        ("basis", None),
        ("profile_revision", "wrong"),
        ("profile_revision", None),
        ("renderer_revision", "wrong"),
        ("renderer_revision", None),
    ],
)
def test_invalid_measurement_has_no_zero_or_retry_fallback(field: str, value: object) -> None:
    measured = InputMeasurement(800, "test_exact", "fixture-v1", "fixture-renderer-v1")
    if field == "input_tokens":
        measured = replace(measured, input_tokens=cast(int, value))
    elif field == "basis":
        measured = replace(measured, basis=cast(str, value))
    elif field == "profile_revision":
        measured = replace(measured, profile_revision=cast(str, value))
    else:
        measured = replace(measured, renderer_revision=cast(str, value))
    counter = VectorCounter({("policy", "task"): measured})
    result = ContextPlanner().plan(snapshot(), counter)
    assert isinstance(result, ContextFailure)
    assert result.code == "CONTEXT_COUNTER_UNSUPPORTED"
    assert len(counter.calls) == 1


@pytest.mark.parametrize("measured", [None, {}, 800])
def test_missing_or_untyped_measurement_is_unsupported(measured: object) -> None:
    counter = VectorCounter({("policy", "task"): cast(InputMeasurement, measured)})
    result = ContextPlanner().plan(snapshot(), counter)
    assert isinstance(result, ContextFailure)
    assert result.code == "CONTEXT_COUNTER_UNSUPPORTED"
    assert len(counter.calls) == 1


@pytest.mark.parametrize(
    "profile_kind,basis,valid",
    [
        ("test", "test_exact", True),
        ("provider", "test_exact", False),
        ("provider", "provider_exact", True),
        ("provider", "validated_upper_bound", True),
        ("test", "validated_upper_bound", True),
        ("test", "unknown", False),
    ],
)
def test_profile_basis_rules_do_not_turn_test_profiles_into_production_authority(
    profile_kind: str, basis: str, valid: bool
) -> None:
    source = snapshot()
    assert source.profile is not None
    source = replace(
        source, profile=replace(source.profile, profile_kind=profile_kind, measurement_basis=basis)
    )
    counter = ConstantCounter()
    result = ContextPlanner().plan(source, counter)
    assert isinstance(result, ContextPlan if valid else ContextFailure)
    assert len(counter.calls) == (1 if valid else 0)
    if not valid:
        assert isinstance(result, ContextFailure)
        assert result.code == "CONTEXT_COUNTER_UNSUPPORTED"
    # Matching provider labels are not qualification evidence or an outbound permission.
    assert source.profile is not None
    assert source.profile.profile_kind == profile_kind


@pytest.mark.parametrize("missing", [False, True])
def test_unsupported_mode_or_missing_profile_never_calls_counter(missing: bool) -> None:
    source = snapshot()
    source = replace(source, profile=None) if missing else replace(source, mode="image")
    counter = ConstantCounter()
    result = ContextPlanner().plan(source, counter)
    assert isinstance(result, ContextFailure)
    assert result.code == (
        "CONTEXT_PROFILE_UNAVAILABLE" if missing else "CONTEXT_COUNTER_UNSUPPORTED"
    )
    assert counter.calls == []


def test_invalid_optional_measurement_fails_instead_of_keeping_old_plan() -> None:
    source = snapshot("CORE-V02")
    counter = VectorCounter(
        {
            ("policy", "task"): InputMeasurement(
                800, "test_exact", "fixture-v1", "fixture-renderer-v1"
            ),
            ("policy", "task", "large"): None,
        }
    )
    result = ContextPlanner().plan(source, counter)
    assert isinstance(result, ContextFailure)
    assert result.code == "CONTEXT_COUNTER_UNSUPPORTED"
    assert len(counter.calls) == 2
