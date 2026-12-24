"""Document QA payloads. Validation conveys identity, never access authority."""

from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Literal, cast
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator
from referencing import Registry, Resource


@lru_cache(maxsize=8)
def canonical_schema(filename: str) -> dict[str, JsonValue]:
    packaged = files("agent_contracts").joinpath("schemas/" + filename)
    if packaged.is_file():
        return cast(dict[str, JsonValue], json.loads(packaged.read_text(encoding="utf-8")))
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "contracts/jsonschema" / filename
        if candidate.is_file():
            return cast(dict[str, JsonValue], json.loads(candidate.read_text(encoding="utf-8")))
    raise FileNotFoundError("Required QA contract unavailable")


@lru_cache(maxsize=1)
def qa_registry() -> Registry:
    registry = Registry()
    for filename in ("knowledge-processing.v1.schema.json", "knowledge-retrieval.v1.schema.json"):
        resource = Resource.from_contents(canonical_schema(filename))
        registry = registry.with_resource(filename, resource)
        registry = registry.with_resource(
            "https://enterprise.vinai.vn/contracts/" + filename, resource
        )
    return registry


class KnowledgeSourceDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    base_id: UUID
    document_id: UUID
    document_version_id: UUID
    chunk_id: UUID
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    normalized_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    normalized_text_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    locators: list[dict[str, JsonValue]]
    source_trust: Literal["untrusted"]

    @model_validator(mode="after")
    def canonical(self) -> KnowledgeSourceDTO:
        root = canonical_schema("knowledge-retrieval.v1.schema.json")
        validator = Draft202012Validator(
            {**root, "$ref": "#/$defs/Source"},
            registry=qa_registry(),
            format_checker=FormatChecker(),
        )
        if next(validator.iter_errors(self.model_dump(mode="json")), None) is not None:
            raise ValueError("Invalid source descriptor")
        return self


class EvidenceItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source: KnowledgeSourceDTO
    text: str = Field(min_length=1, max_length=32768)


class DocumentQAInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    question: str = Field(min_length=1, max_length=8192)
    environment: Literal["development", "staging", "production"]


class KnowledgeContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    revision: Literal["document_qa_v1"] = "document_qa_v1"
    environment: Literal["development", "staging", "production"]
    items: list[EvidenceItem] = Field(min_length=1, max_length=5)
