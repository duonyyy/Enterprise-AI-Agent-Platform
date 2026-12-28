"""Synthetic counters; never registered as production adapters."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypedDict, cast

from agent_contracts.context_spec import ContextBuildRequest
from agent_runtime.context.planning.boundary import snapshot_from_dto
from agent_runtime.context.planning.models import (
    ContextCandidate,
    ContextSnapshot,
    InputMeasurement,
)
from pydantic import JsonValue

FIXTURE_PATH = Path(__file__).parent / "fixtures/context_planner_v1.json"


class MeasurementRecord(TypedDict):
    input_tokens: int
    basis: str
    profile_revision: str
    renderer_revision: str


class CandidateRecord(TypedDict):
    segment_ids: list[str]
    measurement: MeasurementRecord | None


class VectorCase(TypedDict):
    id: str
    request: dict[str, JsonValue]
    candidate_measurements: list[CandidateRecord]
    expected: dict[str, JsonValue]


# Synthetic JSON is additionally validated by the R1-A parser in every vector test.
CASES = cast(list[VectorCase], json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))["cases"])


def snapshot(case_id: str = "CORE-V01") -> ContextSnapshot:
    case = next(c for c in CASES if c["id"] == case_id)
    return snapshot_from_dto(ContextBuildRequest.model_validate_json(json.dumps(case["request"])))


@dataclass
class ConstantCounter:
    input_tokens: int = 800
    calls: list[ContextCandidate] = field(default_factory=list)

    def measure(self, candidate: ContextCandidate) -> InputMeasurement:
        self.calls.append(candidate)
        return InputMeasurement(
            self.input_tokens,
            candidate.profile.measurement_basis,
            candidate.profile.profile_revision,
            candidate.profile.renderer_revision,
        )


@dataclass
class VectorCounter:
    measurements: dict[tuple[str, ...], InputMeasurement | None]
    calls: list[ContextCandidate] = field(default_factory=list)

    def measure(self, candidate: ContextCandidate) -> InputMeasurement | None:
        self.calls.append(candidate)
        ids = tuple(s.segment_id for s in candidate.segments)
        # Missing candidate raises KeyError: tests must specify the exact full candidate.
        return self.measurements[ids]
