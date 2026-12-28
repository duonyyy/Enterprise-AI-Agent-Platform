"""Read canonical resources; callers own caching and validation policy."""

from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path
from typing import cast

from pydantic import JsonValue


def read_schema(filename: str, *, missing_message: str) -> dict[str, JsonValue]:
    """Prefer packaged UTF-8 JSON, then the enclosing source checkout.

    Only absent resources fall back. Read/JSON errors propagate to the caller;
    this helper neither caches schemas nor resolves references.
    """
    packaged = files("agent_contracts").joinpath("schemas/" + filename)
    if packaged.is_file():
        return cast(dict[str, JsonValue], json.loads(packaged.read_text(encoding="utf-8")))
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "contracts/jsonschema" / filename
        if candidate.is_file():
            return cast(dict[str, JsonValue], json.loads(candidate.read_text(encoding="utf-8")))
    raise FileNotFoundError(missing_message)
