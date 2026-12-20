"""Canonical processing validation, NOT cryptographic or live execution authority.

Consumers must independently verify the encrypted envelope, authoritative parent
session/IAM and SQL/object/lease bindings. No producer or worker is enabled here.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import cast

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from pydantic import JsonValue

_FORMATS = FormatChecker()


@_FORMATS.checks("date-time", raises=(ValueError, TypeError, OverflowError))
def _valid_timestamp(value: object) -> bool:
    # jsonschema's optional RFC3339 dependency may be absent. Do not silently
    # turn a security-critical calendar/timezone check into an annotation.
    if not isinstance(value, str):
        return True  # The schema owns the type check.
    parsed = datetime.fromisoformat(value)
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


class ProcessingContractError(ValueError):
    """Safe reason code; never retain validator exceptions containing secrets."""


@lru_cache(maxsize=1)
def processing_schema() -> dict[str, JsonValue]:
    content = files("agent_contracts").joinpath("schemas/knowledge-processing.v1.schema.json")
    if content.is_file():
        return cast(dict[str, JsonValue], json.loads(content.read_text(encoding="utf-8")))
    for parent in Path(__file__).resolve().parents:
        canonical = parent / "contracts/jsonschema/knowledge-processing.v1.schema.json"
        if canonical.is_file():
            return cast(dict[str, JsonValue], json.loads(canonical.read_text(encoding="utf-8")))
    raise FileNotFoundError("Knowledge processing canonical schema missing")


def validate_processing(name: str, value: JsonValue) -> None:
    root = processing_schema()
    definitions = cast(dict[str, JsonValue], root["$defs"])
    if name not in definitions:
        raise ProcessingContractError("processing_definition_unknown")
    try:
        Draft202012Validator({**root, "$ref": "#/$defs/" + name}, format_checker=_FORMATS).validate(
            value
        )
    except (ValidationError, RecursionError):
        raise ProcessingContractError("processing_schema_invalid") from None


def _object_pairs(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise ProcessingContractError("processing_duplicate_key")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ProcessingContractError("processing_nonfinite_json")


def _finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ProcessingContractError("processing_nonfinite_json")
    return result


def parse_processing(name: str, content: bytes, *, limit_bytes: int) -> dict[str, JsonValue]:
    """Bounded strict UTF8 JSON without duplicate keys or NaN/Infinity."""
    if limit_bytes <= 0 or not content or len(content) > limit_bytes:
        raise ProcessingContractError("processing_bytes_limit")
    try:
        value = json.loads(
            content.decode("utf-8", errors="strict"),
            object_pairs_hook=_object_pairs,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except ProcessingContractError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ProcessingContractError("processing_json_invalid") from None
    if not isinstance(value, dict):
        raise ProcessingContractError("processing_object_required")
    result = cast(dict[str, JsonValue], value)
    validate_processing(name, result)
    return result


def validate_grant_claims(
    grant: dict[str, JsonValue],
    expected_aad: dict[str, JsonValue],
    *,
    now: datetime,
) -> None:
    """Check authenticated plaintext shape/bindings/time, never authenticate it.

    Expected AAD MUST come from scoped trusted SQL/verified immutable objects.
    This function does not decrypt/mint grants or verify parent/session state.
    """
    validate_processing("IngestGrantAAD", expected_aad)
    validate_processing("IngestGrant", grant)
    if any(grant[key] != value for key, value in expected_aad.items()):
        raise ProcessingContractError("ingest_grant_binding_mismatch")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ProcessingContractError("ingest_grant_clock_invalid")
    # FormatChecker plus schema's bounded ISO pattern proved strings/dates.
    granted_at = datetime.fromisoformat(cast(str, grant["granted_at"]))
    expires_at = datetime.fromisoformat(cast(str, grant["authority_expires_at"]))
    if not granted_at <= now < expires_at or expires_at - granted_at > timedelta(seconds=900):
        raise ProcessingContractError("ingest_grant_time_invalid")
