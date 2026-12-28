"""Qdrant HTTP seam regressions, not model/IAM or full ingestion evidence."""

import copy
import json
import math
from dataclasses import replace
from uuid import UUID

import httpx
import pytest
from agent_runtime.knowledge.qdrant_index import QdrantVectorIndex, vector_payload
from agent_runtime.knowledge.retrieval_types import (
    KnowledgeChunk,
    RetrievalScope,
    RetrievalUnavailable,
)

SCOPE = RetrievalScope(UUID(int=1), UUID(int=2))
SOURCE = KnowledgeChunk(SCOPE, UUID(int=3), UUID(int=4), UUID(int=5), UUID(int=6), "quy trình")
VECTOR = (0.6, 0.8) + (0.0,) * 382


class Server:
    def __init__(self):
        self.points = {}
        self.calls = []
        self.change = lambda points: points
        self.lose_ack = False

    def __call__(self, request):
        body = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, body))
        if request.method == "GET":
            result = {"config": {"params": {"vectors": {"size": 384, "distance": "Cosine"}}}}
        elif request.method == "PUT":
            self.points.update({point["id"]: point for point in body["points"]})
            if self.lose_ack:
                raise httpx.ReadTimeout("synthetic lost ACK", request=request)
            result = {"status": "completed"}
        else:
            assert body["with_vector"] is True and body["with_payload"] is True
            result = self.change(
                copy.deepcopy([self.points[k] for k in body["ids"] if k in self.points])
            )
        return httpx.Response(200, json={"status": "ok", "result": result})


@pytest.fixture
def pair():
    server = Server()
    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        yield server, QdrantVectorIndex(url="http://qdrant", collection="test", client=client)


def test_verified_write_reads_actual_values_and_identity(pair):
    server, index = pair
    assert index.upsert_verified(SOURCE, VECTOR) == SOURCE.point_id
    assert index.verify_points([SOURCE], [VECTOR]) == (SOURCE.point_id,)
    assert server.points[SOURCE.point_id]["payload"] == vector_payload(SOURCE).model_dump()


def test_lost_ack_reconciles_read_only_without_second_write(pair):
    server, index = pair
    server.lose_ack = True
    with pytest.raises(RetrievalUnavailable, match="request_unconfirmed"):
        index.upsert_verified(SOURCE, VECTOR)
    assert index.verify_points([SOURCE], [VECTOR]) == (SOURCE.point_id,)
    assert sum(method == "PUT" for method, _ in server.calls) == 1


@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "duplicate",
        "foreign",
        "hash",
        "revision",
        "wrong_vector",
        "none",
        "named",
        "bool",
        "nan",
        "dimension",
    ],
)
def test_completed_write_cannot_hide_readback_corruption(pair, mutation):
    server, index = pair

    def corrupt(points):
        if mutation == "missing":
            return []
        if mutation == "duplicate":
            return points * 2
        point = points[0]
        if mutation == "foreign":
            point["payload"]["workspace_id"] = str(UUID(int=90))
        elif mutation == "hash":
            point["payload"]["content_hash"] = "a" * 64
        elif mutation == "revision":
            point["payload"]["embedding_revision"] = "a" * 40
        elif mutation == "wrong_vector":
            point["vector"] = [-v for v in VECTOR]
        elif mutation == "none":
            point.pop("vector")
        elif mutation == "named":
            point["vector"] = {"other": list(VECTOR)}
        elif mutation == "bool":
            point["vector"][0] = True
        elif mutation == "nan":
            # JSON cannot encode NaN. A non-numeric response must also fail closed.
            point["vector"][0] = "NaN"
        elif mutation == "dimension":
            point["vector"] = point["vector"][:-1]
        return points

    server.change = corrupt
    with pytest.raises(RetrievalUnavailable):
        index.upsert_verified(SOURCE, VECTOR)


def test_float32_rounding_is_accepted_but_different_direction_is_not(pair):
    server, index = pair
    index.upsert(SOURCE, VECTOR)
    server.points[SOURCE.point_id]["vector"][0] += 1e-8
    assert index.verify_points([SOURCE], [VECTOR])
    angle = 0.01
    server.points[SOURCE.point_id]["vector"] = [math.cos(angle), math.sin(angle)] + [0.0] * 382
    with pytest.raises(RetrievalUnavailable, match="vector_mismatch"):
        index.verify_points([SOURCE], [VECTOR])


@pytest.mark.parametrize(
    "kind",
    ["empty", "too_many", "count", "duplicate", "scope", "document", "version", "bad_vector"],
)
def test_invalid_expected_batch_is_rejected_before_io(pair, kind):
    server, index = pair
    chunks, vectors = [SOURCE], [VECTOR]
    if kind == "empty":
        chunks, vectors = [], []
    elif kind == "too_many":
        chunks, vectors = [SOURCE] * 33, [VECTOR] * 33
    elif kind == "count":
        vectors = []
    elif kind == "duplicate":
        chunks, vectors = [SOURCE, SOURCE], [VECTOR, VECTOR]
    elif kind in {"scope", "document", "version"}:
        updates = {
            "scope": {"scope": RetrievalScope(UUID(int=99), SCOPE.workspace_id)},
            "document": {"document_id": UUID(int=99)},
            "version": {"document_version_id": UUID(int=99)},
        }[kind]
        chunks, vectors = [SOURCE, replace(SOURCE, **updates)], [VECTOR, VECTOR]
    else:
        vectors = [(0.0,) * 384]
    with pytest.raises((ValueError, PermissionError)):
        index.verify_points(chunks, vectors)
    assert not server.calls


def test_batch_retrieval_order_does_not_change_expected_point_order(pair):
    server, index = pair
    second = replace(SOURCE, chunk_id=UUID(int=7), text="thứ hai")
    index.upsert(SOURCE, VECTOR)
    index.upsert(second, VECTOR)
    server.change = lambda points: list(reversed(points))
    assert index.verify_points([SOURCE, second], [VECTOR, VECTOR]) == (
        SOURCE.point_id,
        second.point_id,
    )
