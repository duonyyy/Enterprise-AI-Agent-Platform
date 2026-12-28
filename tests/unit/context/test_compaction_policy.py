"""Decision precedence and token budget edges using synthetic measurements."""

from uuid import UUID

import pytest
from agent_runtime.context.compaction_policy import CompactionBudget
from agent_runtime.context.compactor import CompactionPlanner
from agent_runtime.context.planning.models import ContextCandidate, CounterUnsupportedError

from tests.unit.context.test_extractive_compactor import (
    SyntheticCounter,
    fixture_counter,
    vector_request,
)


@pytest.mark.parametrize(
    "tokens,reason,calls",
    [
        (7999, "below_trigger", 1),
        (8000, None, 2),
        (8001, None, 2),
    ],
)
def test_trigger_at_80_percent(tokens: int, reason: str | None, calls: int) -> None:
    counter = fixture_counter(before=tokens)
    outcome = CompactionPlanner().plan(vector_request(), counter)
    assert outcome.reason == reason
    assert len(counter.calls) == calls
    assert (outcome.candidate is not None) == (reason is None)


def test_integer_rounding_and_minimum_savings_floor() -> None:
    policy = vector_request().policy
    a = CompactionBudget.from_measurement(10001, 9001, policy)
    assert (a.trigger, a.target, a.minimum_savings) == (8001, 6000, 451)
    assert CompactionBudget.from_measurement(100, 80, policy).minimum_savings == 64


@pytest.mark.parametrize(
    "prior,new_groups,reason,calls",
    [
        (False, 0, None, 2),
        (True, 1, "cooldown", 0),
        (True, 2, None, 2),
    ],
)
def test_first_attempt_and_cooldown_boundary(
    prior: bool,
    new_groups: int,
    reason: str | None,
    calls: int,
) -> None:
    request = vector_request()
    boundary = request.boundary.model_copy(
        update={
            "has_prior_compaction": prior,
            "new_complete_groups_since_last": new_groups,
        }
    )
    counter = fixture_counter()
    outcome = CompactionPlanner().plan(request.model_copy(update={"boundary": boundary}), counter)
    assert outcome.reason == reason
    assert len(counter.calls) == calls


def test_validation_precedes_safe_boundary_and_caps_precede_counter() -> None:
    request = vector_request("CMP-V12")
    boundary = request.boundary.model_copy(
        update={
            "safe": False,
            "blocked_reason": "waiting_approval",
            "attempts_for_run": 32,
        }
    )
    counter = fixture_counter()
    request = request.model_copy(update={"boundary": boundary})
    assert CompactionPlanner().plan(request, counter).reason == "source_invalid"
    safe_source = vector_request().model_copy(update={"boundary": boundary})
    assert CompactionPlanner().plan(safe_source, counter).reason == "unsafe_boundary"
    assert counter.calls == []


def test_new_request_id_does_not_bypass_authoritative_run_cap() -> None:
    request = vector_request("CMP-V23")
    counter = fixture_counter()
    other_id = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
    outcome = CompactionPlanner().plan(request.model_copy(update={"request_id": other_id}), counter)
    assert (outcome.request_id, outcome.kind, outcome.reason) == (
        other_id,
        "skipped",
        "attempt_limit",
    )
    assert counter.calls == []


@pytest.mark.parametrize(
    "missing", ["initial", "trial", "unsupported", "invalid_budget", "zero_target"]
)
def test_unknown_budget_returns_typed_failure_without_fabricating_counts(missing: str) -> None:
    request = vector_request()

    def unsupported(_: ContextCandidate) -> int:
        raise CounterUnsupportedError

    counter = {
        "initial": SyntheticCounter(lambda _: None),
        "trial": fixture_counter(after=None),
        "unsupported": SyntheticCounter(unsupported),
        "invalid_budget": fixture_counter(),
        "zero_target": fixture_counter(),
    }[missing]
    if missing in {"invalid_budget", "zero_target"}:
        profile = request.context.profile.model_copy(
            update={
                "context_window_tokens": 2000 if missing == "invalid_budget" else 2001,
            }
        )
        request = request.model_copy(
            update={
                "context": request.context.model_copy(update={"profile": profile}),
            }
        )
    outcome = CompactionPlanner().plan(request, counter)
    assert (outcome.kind, outcome.reason, outcome.candidate) == ("rejected", "budget_unknown", None)
    assert len(counter.calls) == {"trial": 2, "invalid_budget": 0}.get(missing, 1)
