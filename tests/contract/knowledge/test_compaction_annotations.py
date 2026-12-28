"""Publication annotations preserve strict span and scope boundaries."""

import json
from pathlib import Path
from uuid import UUID

import pytest
from agent_contracts.knowledge_compaction import KnowledgeCompactionAnnotations
from agent_contracts.knowledge_indexing import PublishRequest
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError
from referencing import Registry, Resource


def annotation():
    return {
        "schema_version": "1.0",
        "valid_until": "2099-01-01T00:00:00Z",
        "chunks": [
            {
                "chunk_id": str(UUID(int=1)),
                "content_sha256": "a" * 64,
                "extraction_allowed": True,
                "ranges": [{"start": 0, "end": 8}],
            }
        ],
    }


def test_annotation_publication_matches_canonical_schema():
    registry = Registry()
    for filename in [
        "knowledge-indexing.v1.schema.json",
        "knowledge-compaction-annotations.v1.schema.json",
    ]:
        root = json.loads((Path("contracts/jsonschema") / filename).read_text())
        registry = registry.with_resource(root["$id"], Resource.from_contents(root))
    value = PublishRequest(
        compaction_annotations=KnowledgeCompactionAnnotations.model_validate(annotation())
    )
    validator = Draft202012Validator(
        {
            "$ref": "https://enterprise.vinai.vn/contracts/knowledge-indexing.v1.schema.json#/$defs/PublishRequest"
        },
        registry=registry,
        format_checker=FormatChecker(),
    )
    validator.validate(value.model_dump(mode="json"))
    assert PublishRequest.model_validate_json(value.model_dump_json()) == value


@pytest.mark.parametrize(
    "span",
    [
        {"start": True, "end": 3},
        {"start": 1.5, "end": 3},
        {"start": 0, "end": 0},
        {"start": 5, "end": 4},
        {"start": -1, "end": 4},
        {"start": 0, "end": 32769},
    ],
)
def test_rejects_invalid_annotation_ranges(span):
    value = annotation()
    value["chunks"][0]["ranges"] = [span]
    with pytest.raises(ValidationError):
        KnowledgeCompactionAnnotations.model_validate(value)


def test_client_cannot_supply_issuer_or_duplicate_chunk():
    value = annotation()
    value["issuing_user_id"] = str(UUID(int=2))
    with pytest.raises(ValidationError):
        KnowledgeCompactionAnnotations.model_validate(value)
    del value["issuing_user_id"]
    value["chunks"] *= 2
    with pytest.raises(ValidationError):
        KnowledgeCompactionAnnotations.model_validate(value)


@pytest.mark.parametrize("validity", ["2099-01-01T00:00:00", "2099-01-01T00:00:00+07:00"])
def test_annotation_validity_requires_utc(validity):
    value = annotation()
    value["valid_until"] = validity
    with pytest.raises(ValidationError):
        KnowledgeCompactionAnnotations.model_validate(value)
