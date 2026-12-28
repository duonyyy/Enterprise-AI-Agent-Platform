"""Validate Knowledge boundaries against the packaged canonical contract."""

from functools import lru_cache

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import JsonValue

from agent_contracts._schema_resources import read_schema


@lru_cache(maxsize=1)
def schema() -> dict[str, JsonValue]:
    return read_schema(
        "knowledge-api.v1.schema.json", missing_message="Knowledge canonical schema is missing"
    )


def validate_knowledge(name: str, value: JsonValue) -> None:
    root = schema()
    Draft202012Validator(
        {**root, "$ref": "#/$defs/" + name}, format_checker=FormatChecker()
    ).validate(value)
