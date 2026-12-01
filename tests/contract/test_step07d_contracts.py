"""07-D canonical producer/consumer parity and immutable historical contracts."""

import copy
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from agent_contracts.execution_validation import validate_execution_payload
from agent_runtime.application.run_data import build_result_manifest
from agent_runtime.application.run_events import map_row_to_run_event_dto
from agent_runtime.application.run_result import RunResultResponseDTO
from agent_runtime.main import app
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[2]


def test_api_24_provider_result_dto_matches_consumer_schema():
    spec = yaml.safe_load((ROOT / "contracts/openapi/runtime-api.openapi.yaml").read_text())
    assert app.version == spec["info"]["version"] == "2.4.0"
    assert "/v1/runs/{run_id}/result" in app.openapi()["paths"]
    dto = RunResultResponseDTO(
        run_id=str(uuid4()),
        outcome="refusal",
        output={"text": "Verified refusal."},
        finished_at=datetime.now(UTC),
    )
    Draft202012Validator(
        spec["components"]["schemas"]["RunResultResponse"], format_checker=FormatChecker()
    ).validate(dto.model_dump(mode="json"))
    assert set(spec["paths"]["/v1/runs/{run_id}/result"]["get"]["responses"]) == {
        "200",
        "400",
        "401",
        "403",
        "404",
        "409",
        "410",
        "503",
    }


@pytest.mark.parametrize("legacy", ["1.0", "1.1", "1.2"])
@pytest.mark.parametrize("reason", ["queue_deadline_exceeded", "execution_deadline_exceeded"])
def test_historical_projection_emits_13_preserving_identity_and_reason(legacy, reason):
    event_id, run, workspace = (str(uuid4()) for _ in range(3))
    when = datetime(2026, 11, 27, tzinfo=UTC)
    dto = map_row_to_run_event_dto(
        {
            "id": event_id,
            "event_type": "run.timed_out",
            "sequence": 7,
            "created_at": when,
            "redacted_payload": {
                "schemaVersion": legacy,
                "reasonCode": reason,
                "text": "secret",
                "output_ref": "s3://private",
            },
        },
        workspace_id=workspace,
        run_id=run,
    )
    assert (dto.eventId, dto.runId, dto.workspaceId, dto.sequence, dto.timestamp) == (
        event_id,
        run,
        workspace,
        7,
        "2026-11-27T00:00:00Z",
    )
    assert dto.schemaVersion == "1.3"
    assert dto.data == {"status": "timed_out", "reasonCode": reason}
    schema = json.loads((ROOT / "contracts/jsonschema/run-event.v1.3.schema.json").read_text())
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(dto.to_wire_envelope())


@pytest.mark.parametrize(
    "mutation",
    ["empty_text", "wrong_type", "tool_calls", "unknown_usage", "extra_root", "invalid_outcome"],
)
def test_result_manifest_rejects_unreleasable_shapes(mutation):
    tenant, workspace, run, creator = (str(uuid4()) for _ in range(4))
    manifest = build_result_manifest(
        tenant_id=tenant,
        workspace_id=workspace,
        run_id=run,
        initiated_by=creator,
        attempt=1,
        outcome="answer",
        output={"text": "Verified output"},
    )
    validate_execution_payload("run-result", manifest)
    bad = copy.deepcopy(manifest)
    if mutation == "empty_text":
        bad["output"]["text"] = ""
    elif mutation == "wrong_type":
        bad["output"]["text"] = False
    elif mutation == "tool_calls":
        bad["output"]["tool_calls"] = [{}]
    elif mutation == "unknown_usage":
        bad["outcome"] = "unknown"
    elif mutation == "extra_root":
        bad["secret"] = "never"
    else:
        bad["outcome"] = "length"
    with pytest.raises(ValueError, match="canonical run-result"):
        validate_execution_payload("run-result", bad)


def test_historical_schemas_remain_byte_identical_to_pre07d_baseline():
    expected = {
        "contracts/jsonschema/run-event.v1.1.schema.json": "e54bd3892c1620af31c29f35357d8c87b80e86c0a0ee4d5f8a39680a11f46aa3",
        "contracts/jsonschema/run-event.v1.2.schema.json": "49b1fa3487afcabcf0a717a6bd22a6ca2b95c8e03a462f16719c869ce17dfe28",
        "contracts/jsonschema/run-event.v1.schema.json": "d4fc8577a81265274d7448cf29436203cfca4d295a0a88227b9515609a98fa5c",
    }
    assert expected
    for path, digest in expected.items():
        # Git text checkouts translate LF to CRLF on Windows. Pin the published
        # LF blob content so that only checkout newline conversion is ignored.
        published = (ROOT / path).read_bytes().replace(b"\r\n", b"\n")
        assert hashlib.sha256(published).hexdigest() == digest
