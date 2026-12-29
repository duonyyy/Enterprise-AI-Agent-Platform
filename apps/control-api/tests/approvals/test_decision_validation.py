"""The HTTP decision uses the versioned, closed approval request contract."""

import pytest
from control_api.modules.approvals.schemas import DecisionInputDTO
from pydantic import ValidationError

VALID = {"decision": "APPROVED", "expected_action_hash": "a" * 64, "expected_revision": 1}


@pytest.mark.parametrize("decision", ["APPROVED", "REJECTED"])
def test_accepts_canonical_decisions(decision):
    assert DecisionInputDTO.model_validate({**VALID, "decision": decision}).decision == decision


@pytest.mark.parametrize(
    "delta",
    [
        {"decision": "approved"},
        {"expected_revision": 0},
        {"expected_revision": "1"},
        {"expected_revision": True},
        {"expected_action_hash": "A" * 64},
        {"expected_action_hash": "a" * 64 + "\n"},
        {"decision_reason": "legacy raw note"},
        {"decided_by": "client-chosen"},
    ],
)
def test_denies_invalid_decision_payload(delta):
    with pytest.raises(ValidationError):
        DecisionInputDTO.model_validate({**VALID, **delta})


def test_revision_required():
    with pytest.raises(ValidationError):
        DecisionInputDTO.model_validate({k: v for k, v in VALID.items() if k != "expected_revision"})
