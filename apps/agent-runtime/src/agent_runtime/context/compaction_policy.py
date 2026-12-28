"""Pure eligibility and integer token thresholds for CP-02."""

from dataclasses import dataclass
from typing import Literal

from agent_contracts.compaction_spec import CompactionBoundary, CompactionPolicy

BoundarySkip = Literal["unsafe_boundary", "attempt_limit", "activation_limit", "cooldown"]


def boundary_skip(boundary: CompactionBoundary, policy: CompactionPolicy) -> BoundarySkip | None:
    if not boundary.safe:
        return "unsafe_boundary"
    if (
        boundary.attempts_for_snapshot >= policy.max_attempts_per_snapshot
        or boundary.attempts_for_run >= policy.max_attempts_per_run
    ):
        return "attempt_limit"
    if boundary.activations_for_run >= policy.max_activations_per_run:
        return "activation_limit"
    if boundary.has_prior_compaction and (
        boundary.new_complete_groups_since_last < policy.cooldown_groups
    ):
        return "cooldown"
    return None


@dataclass(frozen=True, slots=True)
class CompactionBudget:
    allowance: int
    trigger: int
    target: int
    minimum_savings: int

    @classmethod
    def from_measurement(
        cls, allowance: int, before: int, policy: CompactionPolicy
    ) -> "CompactionBudget":
        return cls(
            allowance=allowance,
            trigger=(allowance * policy.trigger_permille + 999) // 1000,
            target=allowance * policy.target_permille // 1000,
            minimum_savings=max(
                policy.min_savings_tokens, (before * policy.min_savings_permille + 999) // 1000
            ),
        )
