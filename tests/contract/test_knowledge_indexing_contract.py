"""08-D contract invariants. Real model/storage evidence lives in integration tests."""

import json
from pathlib import Path
from uuid import UUID

import pytest
from agent_contracts.knowledge_indexing import (
    IndexArtifact,
    IndexedPoint,
    IndexedVector,
    IndexPlan,
    PublishRequest,
    vector_digest,
)
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError
from referencing import Registry, Resource

VECTOR = (1.0,) + (0.0,) * 383


def artifact():
    plan = IndexPlan(
        model_config_id=UUID(int=1), collection="knowledge_test", manifest_sha256="a" * 64
    )
    point = IndexedPoint(
        chunk_id=UUID(int=7),
        point_id=UUID(int=8),
        content_sha256="b" * 64,
        vector_sha256=vector_digest(VECTOR),
    )
    return IndexArtifact(
        tenant_id=UUID(int=2),
        workspace_id=UUID(int=3),
        base_id=UUID(int=4),
        document_id=UUID(int=5),
        document_version_id=UUID(int=6),
        plan=plan,
        vectors=(IndexedVector(point=point, vector=VECTOR),),
    )


def test_canonical_schema_and_packaged_models_validate_real_artifact_shape():
    root = json.loads(Path("contracts/jsonschema/knowledge-indexing.v1.schema.json").read_text())
    Draft202012Validator.check_schema(root)
    registry = Registry().with_resource(root["$id"], Resource.from_contents(root))
    validator = Draft202012Validator(
        {"$ref": root["$id"] + "#/$defs/IndexArtifact"},
        registry=registry,
        format_checker=FormatChecker(),
    )
    value = artifact()
    validator.validate(value.model_dump(mode="json"))
    assert value.proof().plan_sha256 == value.plan.sha256
    assert IndexArtifact.model_validate_json(value.model_dump_json()) == value


@pytest.mark.parametrize(
    "field,value",
    [
        ("collection", "../other"),
        ("collection", ""),
        ("model", "another-model"),
        ("revision", "f" * 40),
        ("dimensions", 768),
        ("manifest_sha256", "invalid"),
        ("distance", "Dot"),
    ],
)
def test_index_plan_rejects_unapproved_route_or_identity(field, value):
    data = artifact().plan.model_dump()
    data[field] = value
    with pytest.raises(ValidationError):
        IndexPlan.model_validate(data)


def test_manifest_or_collection_change_produces_distinct_plan_identity():
    plan = artifact().plan
    for update in ({"collection": "other"}, {"manifest_sha256": "c" * 64}):
        assert IndexPlan.model_validate({**plan.model_dump(), **update}).sha256 != plan.sha256


def test_same_count_different_vector_cannot_reuse_proof():
    value = artifact()
    first = value.vectors[0]
    wrong = IndexedVector(point=first.point, vector=tuple(-x for x in VECTOR))
    with pytest.raises(ValueError, match="digest_mismatch"):
        value.model_copy(update={"vectors": (wrong,)}).proof()


def test_duplicate_members_cannot_inflate_a_complete_set():
    value = artifact()
    with pytest.raises(ValueError, match="duplicate_index_member"):
        value.model_copy(update={"vectors": value.vectors * 2}).proof()


@pytest.mark.parametrize(
    "vector", [(0.0,) * 384, (1.0,) * 383, (float("nan"),) + (0.0,) * 383, (True,) + (0.0,) * 383]
)
def test_vector_digest_refuses_invalid_vectors(vector):
    with pytest.raises(ValueError):
        vector_digest(vector)


@pytest.mark.parametrize(
    "field", ["tenant_id", "workspace_id", "actor", "permissions", "status", "collection"]
)
def test_publish_body_cannot_supply_authority_or_index_settings(field):
    with pytest.raises(ValidationError):
        PublishRequest.model_validate({field: "untrusted"})
