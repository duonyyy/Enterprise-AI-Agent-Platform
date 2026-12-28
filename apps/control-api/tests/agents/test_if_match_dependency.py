"""HTTP integration tests for If-Match optimistic concurrency parser."""

from __future__ import annotations

import pytest
from control_api.core.concurrency import IfMatchRevision
from fastapi import FastAPI
from starlette.testclient import TestClient


def create_test_app() -> FastAPI:
    app = FastAPI()

    @app.patch("/test-resource")
    def patch_resource(revision: IfMatchRevision):
        return {"expected_revision": revision, "status": "ok"}

    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_test_app())


def test_missing_if_match_returns_428(client: TestClient):
    response = client.patch("/test-resource")
    assert response.status_code == 428
    body = response.json()
    assert body["detail"]["code"] == "precondition_required"
    assert "If-Match header is required" in body["detail"]["message"]


@pytest.mark.parametrize(
    ("header", "message"),
    [
        pytest.param("", "must not be empty", id="empty"),
        pytest.param(" \t", "must not be empty", id="whitespace"),
        pytest.param("*", "Wildcard", id="wildcard"),
        pytest.param('W/"3"', "Weak entity-tags", id="weak"),
        pytest.param('w/"3"', "Weak entity-tags", id="lowercase-weak"),
        pytest.param('"1", "2"', "Multiple or comma-separated", id="list"),
        pytest.param("3", "positive integer", id="unquoted"),
        pytest.param('"0"', "positive integer", id="zero"),
        pytest.param('"-1"', "positive integer", id="negative"),
        pytest.param('"v1.0"', "positive integer", id="non-numeric"),
        pytest.param('"2147483648"', "PostgreSQL integer range", id="overflow"),
    ],
)
def test_invalid_if_match_returns_400(client: TestClient, header: str, message: str) -> None:
    response = client.patch("/test-resource", headers={"If-Match": header})
    assert response.status_code == 400
    body = response.json()
    assert body["detail"]["code"] == "invalid_if_match"
    assert message in body["detail"]["message"]


def test_duplicate_if_match_headers_are_rejected(client: TestClient) -> None:
    response = client.patch("/test-resource", headers=[("if-match", '"1"'), ("IF-MATCH", '"2"')])
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_if_match"


@pytest.mark.parametrize(
    ("name", "revision"),
    [("If-Match", 1), ("If-Match", 42), ("If-Match", 2147483647), ("if-match", 7)],
)
def test_valid_strong_etag_returns_parsed_integer(
    client: TestClient, name: str, revision: int
) -> None:
    response = client.patch("/test-resource", headers={name: f'"{revision}"'})
    assert response.status_code == 200
    assert response.json() == {"expected_revision": revision, "status": "ok"}
