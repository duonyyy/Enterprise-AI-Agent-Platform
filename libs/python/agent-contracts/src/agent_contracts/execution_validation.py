"""Private execution contracts from DATA-07, available in checkout and packaged builds."""

from __future__ import annotations

import importlib.resources
import json
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Literal

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Resource

from agent_contracts.document_qa import canonical_schema, qa_registry

ExecutionContract = Literal["execution-grant", "execution-state", "run-result"]


@lru_cache(maxsize=6)
def execution_validator(contract: ExecutionContract, version: int = 1) -> Draft202012Validator:
    filename = contract + f".v{version}.schema.json"
    packaged = importlib.resources.files("agent_contracts").joinpath("schemas/" + filename)
    if packaged.is_file():
        schema = json.loads(packaged.read_text(encoding="utf-8"))
    else:
        for parent in Path(__file__).resolve().parents:
            candidate = parent / "contracts" / "jsonschema" / filename
            if candidate.is_file():
                schema = json.loads(candidate.read_text(encoding="utf-8"))
                break
        else:
            raise FileNotFoundError("Required canonical execution contract is unavailable")
    Draft202012Validator.check_schema(schema)
    resource = Resource.from_contents(canonical_schema("document-qa.v1.schema.json"))
    registry = qa_registry().with_resource("document-qa.v1.schema.json", resource)
    registry = registry.with_resource(
        "https://enterprise.vinai.vn/contracts/document-qa.v1.schema.json", resource
    )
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
    if next(execution_validator(contract, version).iter_errors(payload), None) is not None:
        # Schema error objects contain the offending grant/content. Never expose them.
        raise ValueError("Execution payload violates canonical " + contract + " v1")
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
