"""RFC 8785 identity functions for the fixed single-operation G10 plan.

Only the scoped reader constructs the request context. The model supplies an intent.
"""

from .manifest import compute_bundle_sha256
from .tool_spec import Document, validate_tool_spec

CONTEXT_FIELDS = frozenset(
    (
        "tenantId",
        "workspaceId",
        "userId",
        "grantId",
        "runId",
        "stepKey",
        "agentVersionId",
        "toolVersionId",
        "risk",
        "usageMode",
        "policyRevision",
        "arguments",
    )
)


def digest(tag: str, data: Document) -> str:
    return compute_bundle_sha256({"tag": tag, "data": data})


def version_identity(spec: Document, target: Document) -> dict[str, str]:
    validate_tool_spec(spec)
    config = spec["executionConfig"]
    if spec["kind"] == "builtin":
        if (
            set(target) != {"builtinKey", "implementationRevision", "environment"}
            or target["builtinKey"] != config["builtinKey"]
            or type(target["implementationRevision"]) is not int
            or target["implementationRevision"] != 1
        ):
            raise ValueError("Invalid builtin target")
    elif (
        set(target)
        != {
            "connectionId",
            "method",
            "path",
            "normalizedOrigin",
            "environment",
            "connectorProfile",
            "accountBindingId",
        }
        or any(target[k] != config[k] for k in ("connectionId", "method", "path"))
        or target["connectorProfile"] != "synthetic-draft-v1"
    ):
        raise ValueError("Invalid synthetic target")
    target_digest = digest("tool-target/v1", target)
    tool_digest = digest("tool-version/v2", {"spec": spec, "targetDigest": target_digest})
    return {"targetDigest": target_digest, "toolDigest": tool_digest}


def operation_key(*, tenant_id: str, workspace_id: str, run_id: str, step_key: str) -> str:
    return digest(
        "tool-operation/v1",
        {
            "tenantId": tenant_id,
            "workspaceId": workspace_id,
            "runId": run_id,
            "stepKey": step_key,
            "ordinal": 0,
        },
    )


def invocation_identity(
    spec: Document, target: Document, context: Document, required_role: str | None
) -> dict[str, str]:
    if set(context) != CONTEXT_FIELDS or context["risk"] != spec["risk"]:
        raise ValueError("Untrusted invocation context")
    role = (
        "owner" if spec["risk"] == "high_impact" else
        "operator" if spec["risk"] == "write" or context["usageMode"] == "requires_approval" else None
    )
    if required_role != role:
        raise ValueError("Approval policy mismatch")
    identity = version_identity(spec, target)
    key = operation_key(
        tenant_id=context["tenantId"],
        workspace_id=context["workspaceId"],
        run_id=context["runId"],
        step_key=context["stepKey"],
    )
    request = digest("tool-request/v1", dict(context, operationKey=key, **identity))
    action = digest(
        "tool-action/v1",
        {
            "requestHash": request,
            "targetDigest": identity["targetDigest"],
            "risk": context["risk"],
            "requiredRole": role,
            "policyRevision": context["policyRevision"],
        },
    )
    return dict(identity, operationKey=key, requestHash=request, actionHash=action)


def check_version(row: Document, live_target: Document) -> Document:
    """Rebuild the SQL projection and reject drift before consuming a stored digest."""
    config = row["execution_config"]
    spec = {
        "schemaVersion": config["schemaVersion"],
        "toolKey": row["tool_key"],
        "kind": row["kind"],
        "version": row["version"],
        "risk": row["risk"],
        "inputSchema": row["input_schema"],
        "outputSchema": row["output_schema"],
        "executionConfig": config["executionConfig"],
    }
    hashes = version_identity(spec, live_target)
    if (
        config["target"] != live_target
        or config["targetDigest"] != hashes["targetDigest"]
        or row["sha256"] != hashes["toolDigest"]
    ):
        raise ValueError("Tool identity mismatch")
    return spec
