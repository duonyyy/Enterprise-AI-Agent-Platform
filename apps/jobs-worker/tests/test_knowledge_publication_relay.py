"""Default-off pilot and versioned publication metadata contract."""

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from agent_contracts.knowledge_indexing import DocumentPublishedEvent
from agent_contracts.knowledge_publication_event import KnowledgePublicationCloudEvent
from jobs_worker.knowledge.publication_relay import (
    EVENT_TYPE,
    ClaimedPublication,
    LocalKafkaPublicationTransport,
    PublicationRelay,
    run_publication_relay,
)
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[3]


def test_pilot_refuses_start_without_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("KNOWLEDGE_KAFKA_PILOT_ENABLED", raising=False)
    with pytest.raises(RuntimeError, match="KNOWLEDGE_KAFKA_PILOT_ENABLED=true"):
        run_publication_relay(once=True)


@pytest.mark.parametrize(
    "bootstrap", ["kafka:9092", "127.0.0.1:65536", "127.0.0.1:9092,kafka:9092"]
)
def test_pilot_requires_loopback_broker(bootstrap):
    with pytest.raises(ValueError, match="loopback bootstrap"):
        LocalKafkaPublicationTransport(bootstrap)


def test_schema_matches_relay_and_scope_headers_are_not_forwarded():
    tenant, workspace, doc, version, event = (uuid4() for _ in range(5))
    data = DocumentPublishedEvent(
        tenant_id=tenant,
        workspace_id=workspace,
        document_id=doc,
        document_version_id=version,
        revision=4,
    ).model_dump(mode="json")
    outbox = {
        "id": str(event),
        "topic": "knowledge.document.published",
        "partition_key": f"{tenant}:{workspace}",
        "headers": {"ignored": "outbox-only"},
        "data": data,
    }
    relay = PublicationRelay(Mock(), tenant, workspace, Mock())
    claim = ClaimedPublication(event, doc, 1, datetime.now(UTC), outbox)
    wire = relay._wire_event(claim).model_dump(mode="json")
    schema = json.loads(
        (ROOT / "contracts/jsonschema/knowledge-publication-cloud-event.v1.schema.json").read_text()
    )
    assert schema == {
        **KnowledgePublicationCloudEvent.model_json_schema(),
        "$schema": "https://json-schema.org/draft/2020-12/schema",
    }
    Draft202012Validator(schema).validate(wire)
    assert wire["type"] == EVENT_TYPE and wire["id"] == str(event)
    assert wire["data"] == data and "headers" not in wire
    outbox["data"]["workspace_id"] = str(uuid4())
    with pytest.raises(ValueError, match="publication_scope_mismatch"):
        relay._wire_event(claim)
