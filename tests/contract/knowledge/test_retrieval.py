"""08-E immutable query identity, bounds and full-corpus ranking."""

from uuid import uuid4

import pytest
from agent_contracts.knowledge_retrieval import SearchRequest
from agent_runtime.knowledge.hybrid_retriever import HybridRetriever, SnapshotRanking
from platform_common.knowledge_types import KnowledgeChunk, RetrievalScope, VectorHit
from pydantic import ValidationError


@pytest.mark.parametrize(
    "data",
    [
        {"query": ""},
        {"query": " "},
        {"query": "ữ" * 3000},
        {"query": "x", "top_k": True},
        {"query": "x", "top_k": 21},
        {"query": "x", "top_k": 0},
        {"query": "x", "allowed_chunks": []},
        {"query": "x", "agent_version_id": "client"},
        {"query": "x", "workspace_id": "client"},
    ],
)
def test_no_client_authority_or_invalid_query(data):
    with pytest.raises(ValidationError):
        SearchRequest.model_validate(data)


def test_global_scores_include_tail_and_match_bm25plus():
    scope = RetrievalScope(uuid4(), uuid4())
    ids = (uuid4(), uuid4(), uuid4())
    chunks = [KnowledgeChunk(scope, *ids, uuid4(), "common " * (1 + j % 8)) for j in range(300)]
    chunks.append(KnowledgeChunk(scope, *ids, uuid4(), "rare common"))
    rank = SnapshotRanking("rare common")
    for offset in range(0, len(chunks), 256):
        batch = chunks[offset : offset + 256]
        rank.add(
            batch,
            [VectorHit(ch.point_id, float(ch.text.startswith("rare"))) for ch in batch[::-1][:20]],
        )
    assert rank.finish(1) == [(chunks[-1].point_id, 2 / 61)]
    assert HybridRetriever._lexical("rare common", chunks)[0][0] == chunks[-1].point_id


def test_schema_resolves_processing_locators_and_rejects_internal_fields():
    import json
    from pathlib import Path

    from control_api.modules.knowledge.services.retrieval import descriptor
    from jsonschema import Draft202012Validator, FormatChecker
    from jsonschema import ValidationError as SchemaError
    from referencing import Registry, Resource

    from tests.fixtures.knowledge_publication import make_publication_fixture

    root = Path("contracts/jsonschema")
    schema = json.loads((root / "knowledge-retrieval.v1.schema.json").read_text())
    native = json.loads((root / "knowledge-processing.v1.schema.json").read_text())
    registry = Registry().with_resource(
        "knowledge-processing.v1.schema.json", Resource.from_contents(native)
    )
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(
        {**schema, "$ref": "#/$defs/SourceResponse"},
        registry=registry,
        format_checker=FormatChecker(),
    )
    snapshot = next(x for x in make_publication_fixture() if hasattr(x, "chunks"))
    source = descriptor(snapshot, snapshot.chunks[0])
    data = {"schema_version": "1.0", "text": snapshot.chunks[0]["content"], "source": source}
    validator.validate(data)
    source["object_key"] = "hidden"
    with pytest.raises(SchemaError):
        validator.validate(data)
    del source["object_key"]
    source["locators"][0]["start"] = -1
    with pytest.raises(SchemaError):
        validator.validate(data)
