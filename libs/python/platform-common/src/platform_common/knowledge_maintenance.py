"""Trusted Knowledge maintenance job bindings shared by Control and Worker."""

from collections.abc import Mapping

from pydantic import JsonValue


def rebuild_binding(row: Mapping[str, object]) -> dict[str, JsonValue]:
    return {
        "tenant_id": str(row["tenant_id"]),
        "workspace_id": str(row["workspace_id"]),
        "job_id": str(row["id"]),
        "document_id": str(row["knowledge_document_id"]),
        "version_id": str(row["knowledge_version_id"]),
        "user_id": str(row["knowledge_requester_id"]),
        "key_id": str(row["knowledge_key_id"]),
        "revision": str(row["knowledge_expected_revision"]),
        "epoch": str(row["knowledge_expected_epoch"]),
        "payload_ref": str(row["payload_ref"]),
        "payload_sha256": str(row["knowledge_content_sha256"]),
        "request_sha256": str(row["knowledge_request_sha256"]),
    }
