"""Contract checks for the private model response receipt envelope."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[2] / "contracts" / "jsonschema"


def _validator():
    receipt = json.loads((ROOT / "model-response-receipt.v1.schema.json").read_text())
    response = json.loads((ROOT / "model-generation-response.v1.schema.json").read_text())
    Draft202012Validator.check_schema(receipt)
    registry = Registry().with_resource(response["$id"], Resource.from_contents(response))
    return Draft202012Validator(receipt, registry=registry, format_checker=FormatChecker())


def _receipt():
    return {
        "schemaVersion": "1.0",
        **{
            name: str(uuid4())
            for name in (
                "tenantId",
                "workspaceId",
                "runId",
                "jobId",
                "requestId",
                "reservationId",
                "attemptId",
            )
        },
        "requestSha256": "a" * 64,
        "response": {
            "requestId": str(uuid4()),
            "requestedModel": "fixture-model",
            "finishReason": "stop",
            "message": {"role": "assistant", "content": "fixture"},
            "usage": {"usageSource": "unknown"},
        },
    }


def test_receipt_accepts_unknown_usage_as_unknown():
    assert not list(_validator().iter_errors(_receipt()))


@pytest.mark.parametrize("change", ["bad_hash", "missing_attempt", "extra", "invalid_response"])
def test_receipt_rejects_invalid_envelopes(change):
    value = _receipt()
    if change == "bad_hash":
        value["requestSha256"] = "x" * 64
    elif change == "missing_attempt":
        del value["attemptId"]
    elif change == "extra":
        value["credential"] = "not-allowed"
    else:
        value["response"]["usage"]["usageSource"] = "fabricated"
    assert list(_validator().iter_errors(value))
