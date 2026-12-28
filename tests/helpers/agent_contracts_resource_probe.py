"""Standalone validation probe for copied checkouts and isolated wheel installs."""

import copy

from agent_contracts.document_qa import KnowledgeSourceDTO, canonical_schema, qa_registry
from agent_contracts.execution_validation import execution_validator, validate_execution_payload
from agent_contracts.knowledge import schema, validate_knowledge
from agent_contracts.knowledge_processing import (
    ProcessingContractError,
    processing_schema,
    validate_processing,
)
from jsonschema import Draft202012Validator, ValidationError
from referencing.exceptions import Unresolvable

UUID = "00000000-0000-4000-8000-000000000001"
source = {
    **{key: UUID for key in ("base_id", "document_id", "document_version_id", "chunk_id")},
    **{key: "a" * 64 for key in ("content_sha256", "normalized_sha256", "normalized_text_sha256")},
    "source_trust": "untrusted",
    "locators": [{"kind": "normalized_span", "artifact_sha256": "a" * 64, "start": 0, "end": 1}],
}
assert KnowledgeSourceDTO.model_validate(source).model_dump(mode="json") == source
assert schema()["$id"].endswith("knowledge-api.v1.schema.json")
validate_knowledge("ArtifactRef", {"key": "owned", "sha256": "a" * 64, "size_bytes": 1})
assert processing_schema()["$id"] == "urn:eap:knowledge-processing:v1"

# Both relative and absolute registry aliases must resolve locally through
# retrieval -> processing; an unknown resource must not trigger network I/O.
for prefix in ("", "https://enterprise.vinai.vn/contracts/"):
    Draft202012Validator(
        {"$ref": prefix + "knowledge-retrieval.v1.schema.json#/$defs/Source"},
        registry=qa_registry(),
    ).validate(source)
try:
    qa_registry().resolver().lookup("https://unprovided.invalid/schema.json")
except Unresolvable:
    pass
else:
    raise AssertionError("Unexpected implicit registry retrieval")

state = {
    "graph_revision": "document_qa_v1",
    "knowledge_context": {
        "revision": "document_qa_v1",
        "environment": "development",
        "items": [{"source": source, "text": "x"}],
    },
}
validate_execution_payload("execution-state", state)
result = {
    **{key: UUID for key in ("tenantId", "workspaceId", "runId", "initiatedBy")},
    "schemaVersion": "2.0",
    "kind": "run_result",
    "attempt": 1,
    "outcome": "answer",
    "output": {"text": "x", "sources": [source]},
    "provenance": {
        "agent_version_id": UUID,
        "environment": "development",
        "graph_revision": "document_qa_v1",
        "context_sha256": "b" * 64,
    },
    "contentType": "application/json; charset=utf-8",
}
validate_execution_payload("run-result", result)
for contract in ("execution-state", "run-result"):
    for version in (1, 2):
        validator = execution_validator(contract, version)
        assert validator.schema["$id"].endswith(f"{contract}.v{version}.schema.json")
        assert validator is execution_validator(contract, version)
execution_validator("execution-grant")
assert execution_validator.cache_info().maxsize == 7
assert canonical_schema.cache_info().maxsize == 8
assert qa_registry.cache_info().maxsize == 1
assert schema.cache_info().maxsize == processing_schema.cache_info().maxsize == 1

# Exercise owner-specific error/format policy on nested refs, not just loading.
bad = copy.deepcopy(result)
bad["output"]["sources"][0]["chunk_id"] = "sensitive-invalid-uuid"
try:
    validate_execution_payload("run-result", bad)
except ValueError as error:
    assert str(error) == "Execution payload violates canonical run-result v2"
    assert error.__cause__ is None
else:
    raise AssertionError("Execution format checks disappeared")
bad = copy.deepcopy(source)
bad["locators"][0]["kind"] = "unknown"
try:
    KnowledgeSourceDTO.model_validate(bad)
except ValueError as error:
    assert "Invalid source descriptor" in str(error)
else:
    raise AssertionError("Source locator ref was not checked")
try:
    validate_processing("not-a-definition", {})
except ProcessingContractError as error:
    assert str(error) == "processing_definition_unknown"
else:
    raise AssertionError("Processing definition check disappeared")
try:
    validate_knowledge("ArtifactRef", {"key": "x", "sha256": "sensitive", "size_bytes": 1})
except ValidationError:
    pass
else:
    raise AssertionError("Knowledge validation policy disappeared")
print("RESOURCE_VALIDATION_PASS")
