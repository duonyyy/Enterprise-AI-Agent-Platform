"""Private execution contracts from DATA-07, available in checkout and packaged builds."""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import lru_cache
from typing import Literal

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Resource

from agent_contracts._schema_resources import read_schema
from agent_contracts.document_qa import canonical_schema, qa_registry

ExecutionContract = Literal["execution-grant", "execution-state", "run-result"]


@lru_cache(maxsize=7)
def execution_validator(contract: ExecutionContract, version: int = 1) -> Draft202012Validator:
    filename = contract + f".v{version}.schema.json"
    schema = read_schema(
        filename, missing_message="Required canonical execution contract is unavailable"
    )
    Draft202012Validator.check_schema(schema)
    resource = Resource.from_contents(canonical_schema("document-qa.v1.schema.json"))
    registry = qa_registry().with_resource("document-qa.v1.schema.json", resource)
    registry = registry.with_resource(
        "https://enterprise.vinai.vn/contracts/document-qa.v1.schema.json", resource
    )
    if contract == "execution-state" and version == 3:
        base = read_schema(
            "execution-state.v1.schema.json",
            missing_message="Required execution contract unavailable",
        )
        registry = registry.with_resource(
            "execution-state.v1.schema.json", Resource.from_contents(base)
        ).with_resource(str(base["$id"]), Resource.from_contents(base))
    return Draft202012Validator(schema, format_checker=FormatChecker(), registry=registry)


def validate_execution_payload(contract: ExecutionContract, payload: object) -> None:
    version = (
        2
        if isinstance(payload, dict)
        and (
            (contract == "run-result" and payload.get("schemaVersion") == "2.0")
            or (
                contract == "execution-state"
                and ("knowledge_context" in payload or "graph_revision" in payload)
            )
        )
        else 1
    )
    if (
        contract == "execution-state"
        and isinstance(payload, dict)
        and ("context_binding" in payload or payload.get("graph_revision") == "r1c_text_v1")
    ):
        version = 3
    if contract == "execution-grant" and isinstance(payload, dict) and "schemaVersion" in payload:
        version = 2
    if next(execution_validator(contract, version).iter_errors(payload), None) is not None:
        # Schema error objects contain the offending grant/content. Never expose them.
        raise ValueError(f"Execution payload violates canonical {contract} v{version}")
    if contract == "execution-grant" and isinstance(payload, dict):
        try:
            granted = datetime.fromisoformat(payload["granted_at"])
            expires = datetime.fromisoformat(payload["authority_expires_at"])
            if (
                granted.tzinfo is None
                or expires.tzinfo is None
                or not timedelta(0) < expires - granted <= timedelta(hours=24)
            ):
                raise ValueError()
        except (TypeError, ValueError):
            raise ValueError("Execution payload violates canonical execution-grant v1") from None
