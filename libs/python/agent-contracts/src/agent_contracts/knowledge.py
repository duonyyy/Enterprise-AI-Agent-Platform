"""Validate Knowledge boundaries against the packaged canonical contract."""

import json
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import cast

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import JsonValue


@lru_cache(maxsize=1)
def schema() -> dict[str, JsonValue]:
    packaged = files("agent_contracts").joinpath("schemas/knowledge-api.v1.schema.json")
    if packaged.is_file():
        return cast(dict[str, JsonValue], json.loads(packaged.read_text(encoding="utf-8")))
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "contracts/jsonschema/knowledge-api.v1.schema.json"
        if candidate.is_file():
            return cast(dict[str, JsonValue], json.loads(candidate.read_text(encoding="utf-8")))
    raise FileNotFoundError("Knowledge canonical schema is missing")


def validate_knowledge(name: str, value: JsonValue) -> None:
    root = schema()
    Draft202012Validator(
        {**root, "$ref": "#/$defs/" + name}, format_checker=FormatChecker()
    ).validate(value)
