"""PRE-10 synthetic fixtures. No connections or credentials."""

import json
from pathlib import Path

import pytest
import yaml
from agent_contracts.tool_spec import (
    CreateTool,
    parse_tool_body,
    validate_intent,
    validate_invocation,
    validate_tool_spec,
)
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[3]
VECTORS = json.loads(Path(__file__).with_name("tool_vectors.json").read_bytes())


def builtin():
    code = {"type": "string", "enum": ["DEMO-01"]}

    def profile(**fields):
        return {
            "type": "object",
            "properties": fields,
            "required": list(fields),
            "additionalProperties": False,
        }

    return {
        "schemaVersion": "2.0",
        "toolKey": "lookup_test_item",
        "kind": "builtin",
        "version": 1,
        "risk": "read",
        "inputSchema": profile(itemCode=code),
        "outputSchema": profile(itemCode=code, available={"type": "boolean"}),
        "executionConfig": {"builtinKey": "lookup_test_item", "timeoutMs": 500},
    }


def test_boundaries():
    spec = builtin()
    validate_tool_spec(spec)
    validate_tool_spec(VECTORS["toolSpec"])
    intent = {"toolKey": spec["toolKey"], "arguments": {"itemCode": "DEMO-01"}}
    validate_intent(intent, spec)
    with pytest.raises(ValueError):
        validate_intent(dict(intent, grantId="forged"), spec)
    request = dict(VECTORS["requestContext"], **VECTORS["expected"])
    with pytest.raises(ValueError):
        validate_invocation(request)
    validate_invocation(dict(request, approvalId=request["runId"]))
    with pytest.raises(ValueError):
        validate_intent(request, spec)


@pytest.mark.parametrize(
    "change",
    [
        {"version": True},
        {"version": "1"},
        {"kind": "mcp"},
        {"risk": "write"},
        {"riskLevel": "low"},
        {"schemaVersion": "1.0"},
        {
            "executionConfig": {
                "builtinKey": "lookup_test_item",
                "timeoutMs": 2,
                "url": "https://sink.invalid",
            }
        },
        {"inputSchema": {"$ref": "https://sink.invalid"}},
    ],
)
def test_invalid(change):
    with pytest.raises(ValueError):
        validate_tool_spec(dict(builtin(), **change))


@pytest.mark.parametrize(
    "raw", [b'{"version":1,"version":2}', b'{"n":NaN}', b'{"n":9007199254740992}', b'{"x":1.0}']
)
def test_wire(raw):
    with pytest.raises(ValueError):
        parse_tool_body(raw)
    with pytest.raises(OverflowError):
        parse_tool_body(b" " * 65537)


def test_openapi():
    api = yaml.safe_load((ROOT / "contracts/openapi/control-api.openapi.yaml").read_bytes())
    paths = [v for k, v in api["paths"].items() if "/tools" in k]
    assert sum(len(path) - 1 for path in paths) == 7
    assert (
        api["components"]["schemas"]["CreateTool"]["required"]
        == CreateTool.model_json_schema()["required"]
    )
    schema = json.loads((ROOT / "contracts/jsonschema/tool-spec.v1.schema.json").read_bytes())
    example = VECTORS["legacyIllustration"]
    assert len(list(Draft202012Validator(schema).iter_errors(example))) == 4


def test_pre10_reference_hashes():
    from copy import deepcopy

    from agent_contracts.tool_identity import invocation_identity

    for variant in [
        {"change": "base", "value": None, "expected": VECTORS["expected"]},
        *VECTORS["variants"],
    ]:
        target = deepcopy(VECTORS["target"])
        context = deepcopy(VECTORS["requestContext"])
        field = variant["change"]
        if field == "reorder":
            context = dict(reversed(context.items()))
            context["arguments"] = dict(reversed(context["arguments"].items()))
        elif field == "quantity":
            context["arguments"][field] = variant["value"]
        elif field == "accountBindingId":
            target[field] = variant["value"]
        elif field != "base":
            context[field] = variant["value"]
        actual = invocation_identity(VECTORS["toolSpec"], target, context, VECTORS["requiredRole"])
        assert actual == variant["expected"], field


def test_identity_survives_restart_and_unicode_order():
    import sys
    from subprocess import check_output

    from agent_contracts.manifest import canonicalize_json
    from agent_contracts.tool_identity import invocation_identity

    context = dict(VECTORS["requestContext"], stepKey="b\u01b0\u1edbc")
    assert canonicalize_json({"x": "\u00e9"}) == bytes.fromhex("7b2278223a22c3a9227d")
    assert canonicalize_json({"x": "\u00e9"}) != canonicalize_json({"x": "e\u0301"})
    expected = invocation_identity(
        VECTORS["toolSpec"], VECTORS["target"], context, VECTORS["requiredRole"]
    )
    restart = """from agent_contracts.tool_identity import invocation_identity
import json,sys
print(json.dumps(invocation_identity(*json.load(sys.stdin))))"""
    payload = json.dumps([VECTORS["toolSpec"], VECTORS["target"], context, VECTORS["requiredRole"]])
    assert (
        json.loads(check_output([sys.executable, "-B", "-c", restart], input=payload.encode()))
        == expected
    )
    for field in ("tenantId", "workspaceId", "agentVersionId", "stepKey"):
        changed = dict(context)
        changed[field] = context["userId"]
        result = invocation_identity(
            VECTORS["toolSpec"], VECTORS["target"], changed, VECTORS["requiredRole"]
        )
        assert result["requestHash"] != expected["requestHash"]
        assert result["actionHash"] != expected["actionHash"]


def test_projection_rejects_config_risk_digest_or_live_target_drift():
    from copy import deepcopy

    from agent_contracts.tool_identity import check_version

    spec = VECTORS["toolSpec"]
    target = VECTORS["target"]
    row = {
        "tool_key": spec["toolKey"],
        "kind": spec["kind"],
        "version": spec["version"],
        "risk": spec["risk"],
        "input_schema": spec["inputSchema"],
        "output_schema": spec["outputSchema"],
        "sha256": VECTORS["expected"]["toolDigest"],
        "execution_config": {
            "schemaVersion": spec["schemaVersion"],
            "executionConfig": spec["executionConfig"],
            "target": target,
            "targetDigest": VECTORS["expected"]["targetDigest"],
        },
    }
    assert check_version(row, target) == spec
    for field, value in (
        ("risk", "read"),
        ("version", 2),
        ("sha256", "0" * 64),
        ("tool_key", "different"),
    ):
        with pytest.raises(ValueError):
            check_version(dict(row, **{field: value}), target)
    copy = deepcopy(row)
    copy["execution_config"]["executionConfig"]["timeoutMs"] = 4000
    with pytest.raises(ValueError):
        check_version(copy, target)
    with pytest.raises(ValueError):
        check_version(row, dict(target, normalizedOrigin="https://different.invalid"))


def test_client_operations_and_seven_routed_contracts():
    api = yaml.safe_load((ROOT / "contracts/openapi/control-api.openapi.yaml").read_bytes())
    client = (ROOT / "packages/api-client/src/index.ts").read_text(encoding="utf8")
    for path, entry in api["paths"].items():
        if "/tools" not in path:
            continue
        for method, contract in entry.items():
            if method != "parameters":
                assert contract["operationId"] + "(" in client
                assert "AgentError" in str(contract["responses"]["422"])
    for key in (
        "targetDigest",
        "normalizedOrigin",
        "accountBindingId",
        "secret_ref",
        "grantRevision",
    ):
        assert key not in api["components"]["schemas"]["VersionMetadata"]["properties"]


def test_profile_budget_and_duplicate_or_invalid_fields():
    from copy import deepcopy

    spec = deepcopy(builtin())
    oversized = {"type": "string", "enum": [("x" * 252) + str(i) for i in range(79)]}
    spec["inputSchema"]["properties"]["itemCode"] = oversized
    with pytest.raises(ValueError):
        validate_tool_spec(spec)
    for leaf in (
        {"type": "integer", "enum": [True]},
        {"type": "string", "minLength": 11, "maxLength": 10},
        {"type": "string", "format": "uri"},
        {"type": "string", "pattern": "^.*$"},
    ):
        spec["inputSchema"]["properties"]["itemCode"] = leaf
        with pytest.raises(ValueError):
            validate_tool_spec(spec)
