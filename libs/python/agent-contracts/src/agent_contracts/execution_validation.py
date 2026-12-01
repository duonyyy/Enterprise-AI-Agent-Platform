"""Private execution contracts from DATA-07, available in checkout and packaged builds."""

from __future__ import annotations

import importlib.resources
import json
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Literal

from jsonschema import Draft202012Validator, FormatChecker

ExecutionContract = Literal["execution-grant", "execution-state", "run-result"]


@lru_cache(maxsize=3)
def execution_validator(contract: ExecutionContract) -> Draft202012Validator:
    filename = contract + ".v1.schema.json"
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
    return Draft202012Validator(schema, format_checker=FormatChecker())


def validate_execution_payload(contract: ExecutionContract, payload: object) -> None:
    if next(execution_validator(contract).iter_errors(payload), None) is not None:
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
