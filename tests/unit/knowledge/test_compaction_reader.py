"""Exercise the public source owner facade with verified publication artifacts."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from agent_contracts.document_qa import KnowledgeSourceDTO
from control_api.knowledge_api import KnowledgeReader
from control_api.modules.knowledge.services.retrieval import descriptor
from platform_common.knowledge_read import KnowledgeReadError

from tests.fixtures.knowledge_publication import make_publication_fixture


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["same", "restored", "expired", "changed", "foreign", "missing"])
async def test_owner_verifies_content_and_rechecks_receipt_under_lock(change):
    service, snapshot, objects, _, _ = make_publication_fixture()
    actor = snapshot.actor
    chunk = snapshot.chunks[0]
    source = KnowledgeSourceDTO.model_validate(descriptor(snapshot, chunk))
    now = datetime.now(UTC)
    receipt = {
        "schema_version": "1.0",
        "annotation_revision": 1,
        "tenant_id": str(actor.tenant_id),
        "workspace_id": str(actor.workspace_id),
        "issuing_user_id": str(actor.user_id),
        "document_version_id": str(snapshot.version_id),
        "issued_at": now.isoformat(),
        "deletion_epoch": 0,
        "annotations": {
            "schema_version": "1.0",
            "valid_until": (now + timedelta(minutes=2)).isoformat(),
            "chunks": [
                {
                    "chunk_id": str(source.chunk_id),
                    "content_sha256": source.content_sha256,
                    "extraction_allowed": True,
                    "ranges": [{"start": 0, "end": 4}],
                }
            ],
        },
    }
    if change == "foreign":
        receipt["workspace_id"] = str(UUID(int=94))
    snapshot = replace(snapshot, compaction_annotations=receipt)
    reader = KnowledgeReader(AsyncMock(), service.objects, service.sessions, None, "")
    reader.repository.read = AsyncMock(return_value=snapshot)
    scope = {
        "tenant": actor.tenant_id,
        "workspace": actor.workspace_id,
        "user": actor.user_id,
        "version": UUID(int=88),
        "environment": "development",
    }
    if change == "missing":
        del objects[snapshot.original.key]
    if change in {"foreign", "missing"}:
        with pytest.raises(KnowledgeReadError):
            await reader.compaction_source(**scope, parent=actor.session, source=source)
        return
    proof = await reader.compaction_source(**scope, parent=actor.session, source=source)
    assert proof.item.text == chunk["content"]
    assert proof.receipt and proof.receipt.issuing_user_id == actor.user_id
    if change == "changed":
        snapshot = replace(snapshot, compaction_annotations=None)
    if change == "restored":
        snapshot = replace(snapshot, deletion_epoch=2)
    reader.repository._access = AsyncMock()
    reader.repository._snapshot = AsyncMock(return_value=snapshot)
    session = AsyncMock()
    session.scalar.side_effect = ["owner", now + timedelta(minutes=3 if change == "expired" else 1)]
    if change == "same":
        await reader.lock_compaction_sources(session, **scope, sources=[proof])
        reader.repository._access.assert_awaited_once()
    else:
        with pytest.raises(KnowledgeReadError):
            await reader.lock_compaction_sources(session, **scope, sources=[proof])
