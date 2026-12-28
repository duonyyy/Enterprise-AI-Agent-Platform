"""Forged packet candidates must fail CP-02's reuse of the CP-01 proof."""

import json

import pytest
from agent_contracts.compaction_spec import (
    CompactionCandidate,
    CompactionValidationError,
    ExecutionRef,
)
from agent_runtime.context.compaction_validation import validate_candidate
from agent_runtime.context.compactor import CompactionPlanner

from tests.unit.context.test_extractive_compactor import (
    FORGED,
    VECTORS,
    Vector,
    fixture_counter,
    vector_request,
)


@pytest.mark.parametrize(
    "vector", [v for v in VECTORS if v["id"] in FORGED], ids=lambda vector: vector["id"]
)
def test_packet_forged_candidate_vectors(vector: Vector) -> None:
    request = vector_request(vector["id"])
    candidate = CompactionCandidate.model_validate_json(json.dumps(vector["candidate"]))
    with pytest.raises(CompactionValidationError) as caught:
        validate_candidate(request, candidate)
    assert caught.value.reason == vector["expected"]["reason"]
    assert vector["expected"]["kind"] == "rejected"
    if vector["id"] == "CMP-V18":
        # The planner can still compact the unrelated log. The distinct source
        # revision only prevents dropping the alleged duplicate.
        outcome = CompactionPlanner().plan(request, fixture_counter(after=7000))
        assert outcome.candidate is not None
        assert [
            t.action for t in outcome.candidate.transforms if t.source_group_id == "g-duplicate"
        ] == ["KEEP"]


def test_validator_rejects_a_duplicate_drop_that_loses_a_direct_reference() -> None:
    request = vector_request("CMP-V17")
    vector = next(v for v in VECTORS if v["id"] == "CMP-V17")
    candidate = CompactionCandidate.model_validate_json(json.dumps(vector["candidate"]))
    validate_candidate(request, candidate)
    dependency = ExecutionRef(kind="artifact", ref="duplicate", revision="fixture-v1")
    request.execution_refs.append(dependency)
    candidate.execution_refs.append(dependency)
    with pytest.raises(CompactionValidationError, match="^candidate_invalid$"):
        validate_candidate(request, candidate)
