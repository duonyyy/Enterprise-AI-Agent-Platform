"""Knowledge compaction recovery on PG/Redis, MinIO and LangGraph.

Knowledge publication verification and outbound generation are controlled ports
in this test. The reservation, versioned encrypted object, CAS and graph resume
use the real adapters.
"""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import psycopg
import pytest
from agent_contracts.document_qa import EvidenceItem, KnowledgeContext, KnowledgeSourceDTO
from agent_contracts.knowledge_compaction import KnowledgeCompactionReceipt
from agent_contracts.model_contracts import ModelGenerationResponse, ModelProfile
from agent_runtime.application.execution.graph_executor import LangGraphRunExecutor
from agent_runtime.application.execution.knowledge import RunKnowledge, render_evidence
from agent_runtime.application.execution.knowledge_compaction import KnowledgeCompaction
from agent_runtime.application.execution.state_owner import ExecutionStateOwner
from agent_runtime.auth import RedisParentSessionVerifier
from agent_runtime.engines.langgraph.graph import compile_execution_graph
from agent_runtime.llm.gateway import ModelGateway
from agent_runtime.llm.profile import TokenProfiler
from agent_runtime.persistence.compaction_attempts import read_state
from agent_runtime.persistence.compaction_store import CompactionStore
from agent_runtime.settings import RuntimeSettings
from control_api.knowledge_api import KnowledgeReader
from platform_common.execution import ExecutionCommand, ExecutionDispositionType
from platform_common.knowledge_read import KnowledgeCompactionSource
from redis import Redis
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.knowledge.compaction.test_activation import (
    case as case,  # noqa: PLC0414
)
from tests.integration.knowledge.compaction.test_activation import (
    prepared_run as prepared_run,  # noqa: PLC0414
)
from tests.integration.knowledge.compaction.test_activation import (
    redis_cluster as redis_cluster,  # noqa: PLC0414
)
from tests.integration.knowledge.compaction.test_activation import (
    versioned as versioned,  # noqa: PLC0414
)
from tests.integration.runtime.execution.test_admission import TEST_BUCKET, _to_async_pg_url_obj

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.mark.parametrize(
    "failure", ["reserved", "active", "revoked", "restored", "expired", "prepare"]
)
@pytest.mark.parametrize("case", ["document_qa"], indirect=True)
async def test_replacement_recovers_knowledge_compaction_before_provider(
    case, prepared_run, redis_cluster, monkeypatch, failure
):
    _, original, objects, _ = prepared_run
    scope = original.context.scope
    with Redis.from_url(redis_cluster["url"], decode_responses=True) as sessions:
        session_key = f"auth:session:{case.session_id}"
        stored = json.loads(sessions.get(session_key))
        stored.update(issuer="https://issuer.fixture", subject=str(scope.user_id))
        sessions.set(session_key, json.dumps(stored), keepttl=True)
    version, model = original.context.agent_version_ref, uuid4()
    evidence, proofs, reader = knowledge_samples(case, scope)
    profile = ModelProfile.model_validate(
        {
            "provider": "controlled",
            "modelId": "fixture",
            "capabilities": {
                "supportsTools": False,
                "supportsJsonSchema": False,
                "supportsStream": False,
                "supportsEmbeddings": False,
            },
            "contextLimits": {"contextWindow": 4400, "maxOutputTokens": 128},
        }
    )
    settings = RuntimeSettings(
        redis_url=redis_cluster["url"],
        run_execution_key=case.key.hex(),
        run_execution_grants_enabled=True,
        s3_bucket=TEST_BUCKET,
        run_knowledge_compaction_enabled=True,
    )
    key_scope = f"{scope.tenant_id}_{scope.workspace_id}".replace("-", "_").upper()
    monkeypatch.setenv(
        f"MODEL_GATEWAY_SECRET_AGENT_RUNTIME_{key_scope}_RUNTIME_COMPACTION_V1",
        case.envelope_key.hex(),
    )
    calls = []

    async def generate(session, request, **options):
        options["context_admission"].validate_request(request, options["total_token_limit"])
        await options["context_check"]()
        payload = json.loads(request.messages[1].content.split("\n")[-1])
        assert (
            payload["untrusted_document_evidence"][0]["extractive_summary"]["excerpts"][0]["quote"]
            == "Keep this."
        )
        assert "removed" not in request.messages[1].content
        assert [
            entry["source"]["chunk_id"] for entry in payload["untrusted_document_evidence"]
        ] == [str(sample.source.chunk_id) for sample in evidence]
        calls.append(request)
        return ModelGenerationResponse.model_validate(
            {
                "requestId": request.request_id,
                "requestedModel": "fixture",
                "returnedModel": "fixture",
                "finishReason": "stop",
                "message": {"content": "Controlled output"},
                "usage": {"inputTokens": 50, "outputTokens": 3, "usageSource": "provider"},
            }
        )

    async def measure_evidence(_, rendered, **options):
        return len(rendered.encode()) + 256

    assert len(render_evidence(evidence).encode()) + 256 <= 4096
    gateway = Mock(
        spec=ModelGateway,
        measure_evidence_tokens=measure_evidence,
        knowledge_compaction_profiles={model: profile},
        generate=generate,
        counter_evidence={},
        remote_count_routes=frozenset(),
        local_token_profiler=lambda _: TokenProfiler(
            validated_utf8_models=frozenset({("controlled", "fixture")})
        ),
    )
    knowledge = RunKnowledge(reader, settings)
    compactor = KnowledgeCompaction(knowledge, gateway, objects, settings)
    graph = compile_execution_graph(case.saver())
    state = {
        "run_id": case.lease.run_id,
        "tenant_id": case.lease.tenant_id,
        "workspace_id": case.lease.workspace_id,
        "job_id": case.lease.job_id,
        "agent_version_id": version,
        "model_config_id": str(model),
        "graph_revision": "document_qa_v1",
        "requested_provider": "controlled",
        "requested_model": "fixture",
        "settings": {"max_output_tokens": 128},
        "spec": {
            "mode": "fixed_plan",
            "persona": {"instructions": "Test."},
            "knowledgeRefs": [str(case.knowledge_base_id)],
        },
        "knowledge_context": KnowledgeContext(environment="development", items=evidence).model_dump(
            mode="json"
        ),
    }
    if failure == "prepare":
        state.pop("knowledge_context")
        await graph.aupdate_state(case.config, state, as_node="__start__")
    else:
        await graph.aupdate_state(case.config, state, as_node="prepare_context")
    verifier = RedisParentSessionVerifier(settings)
    owner = ExecutionStateOwner(
        session_factory=case.scoped, parent_session_verifier=verifier, settings=settings
    )
    engine = create_async_engine(_to_async_pg_url_obj(case.app))

    staged_ledgers = []

    async def stage(state):
        staged_ledgers.append(read_state(state))
        return {"success": True, "outcome": "answer"}

    async def load(_):
        pytest.fail("Recovery must use the existing LangGraph checkpoint")

    async def finalize(command, _):
        return await owner.complete_execution(lease_identity=command.lease_identity)

    def executor(assembly):
        return LangGraphRunExecutor(
            state_owner=owner,
            checkpointer=case.saver(),
            model_gateway=gateway,
            model_session_factory=async_sessionmaker(engine),
            knowledge=knowledge,
            knowledge_compaction=assembly,
            input_loader=load,
            result_stager=stage,
            finalizer=finalize,
            settings=settings,
        )

    async def crash_after(function, store, *args):
        await function(store, *args)
        raise RuntimeError("Worker stopped at durable boundary")

    method = "reserve_attempt" if failure == "reserved" else "activate"
    original_method = getattr(CompactionStore, method)

    async def crash(store, *args):
        await crash_after(original_method, store, *args)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(CompactionStore, method, crash)
            result = await executor(compactor).execute(
                ExecutionCommand(lease_identity=case.lease, payload_ref=None)
            )
        assert result.disposition == ExecutionDispositionType.BLOCKED_UNKNOWN
        assert not calls
        head = await case.saver().aget_tuple(case.config)
        ledger = read_state(head.checkpoint["channel_values"])
        assert len(ledger.attempt_receipts) == 1
        assert reader.search.await_count == int(failure == "prepare")
        assert bool(ledger.active_artifact) == (failure != "reserved")

        replacement = replace(
            case.lease,
            leased_by="cp04k-replacement",
            lease_token=str(uuid4()),
            attempt=case.lease.attempt + 1,
        )
        with psycopg.connect(case.owner) as connection:
            connection.execute(
                "UPDATE runtime.jobs SET leased_by=%s, lease_token=%s, attempt=%s, "
                "leased_until=clock_timestamp()+interval '90 seconds' WHERE id=%s",
                (
                    replacement.leased_by,
                    replacement.lease_token,
                    replacement.attempt,
                    replacement.job_id,
                ),
            )
            if failure == "revoked":
                assert (
                    connection.execute(
                        "DELETE FROM knowledge.base_grants WHERE base_id=%s AND principal_key=%s",
                        (case.knowledge_base_id, str(scope.user_id)),
                    ).rowcount
                    == 1
                )
        first = evidence[0].source.chunk_id
        if failure == "restored":
            proofs[first] = KnowledgeCompactionSource(evidence[0], 2, None)
        if failure == "expired":
            receipt = proofs[first].receipt
            expired = receipt.model_copy(
                update={
                    "annotations": receipt.annotations.model_copy(
                        update={"valid_until": datetime.now(UTC) - timedelta(seconds=1)}
                    )
                }
            )
            proofs[first] = KnowledgeCompactionSource(evidence[0], 0, expired)
        recovered = await executor(
            KnowledgeCompaction(knowledge, gateway, objects, settings)
        ).execute(ExecutionCommand(lease_identity=replacement, payload_ref=None))
        if failure in {"revoked", "restored", "expired"}:
            assert recovered.disposition == ExecutionDispositionType.BLOCKED_UNKNOWN
            assert not calls
        else:
            assert recovered.disposition == ExecutionDispositionType.COMPLETED
            assert len(calls) == 1
            assert reader.search.await_count == int(failure == "prepare")
            (ledger_after,) = staged_ledgers
            assert ledger_after.activation_count == 1
            assert ledger_after.attempt_receipts == ledger.attempt_receipts
    finally:
        await engine.dispose()
        verifier.close()


def knowledge_samples(case, scope, quote="Keep this."):
    evidence = []
    for value in [
        quote + " " + "removed " * (210 if quote == "Keep this." else 198),
        "Keep second.",
        "Keep third.",
    ]:
        source = KnowledgeSourceDTO(
            base_id=case.knowledge_base_id,
            document_id=uuid4(),
            document_version_id=uuid4(),
            chunk_id=uuid4(),
            content_sha256=sha256(value.encode()).hexdigest(),
            normalized_sha256="b" * 64,
            normalized_text_sha256="c" * 64,
            source_trust="untrusted",
            locators=[
                {
                    "kind": "normalized_span",
                    "artifact_sha256": "c" * 64,
                    "start": 0,
                    "end": len(value),
                }
            ],
        )
        evidence.append(EvidenceItem(source=source, text=value))
    now = datetime.now(UTC)
    receipt = KnowledgeCompactionReceipt.model_validate(
        {
            "schema_version": "1.0",
            "annotation_revision": 1,
            "tenant_id": scope.tenant_id,
            "workspace_id": scope.workspace_id,
            "issuing_user_id": scope.user_id,
            "document_version_id": evidence[0].source.document_version_id,
            "issued_at": now,
            "deletion_epoch": 0,
            "annotations": {
                "schema_version": "1.0",
                "valid_until": now + timedelta(hours=1),
                "chunks": [
                    {
                        "chunk_id": evidence[0].source.chunk_id,
                        "content_sha256": evidence[0].source.content_sha256,
                        "extraction_allowed": True,
                        "ranges": [{"start": 0, "end": len(quote)}],
                    }
                ],
            },
        }
    )
    proofs = {
        sample.source.chunk_id: KnowledgeCompactionSource(
            sample, 0, receipt if index == 0 else None
        )
        for index, sample in enumerate(evidence)
    }

    async def read_source(**options):
        return proofs[options["source"].chunk_id]

    owner_reader = KnowledgeReader(AsyncMock(), Mock(), Mock(), None, "")

    async def pinned_snapshot(session, role, actor, version_id, *, reading):
        # Use a controlled index snapshot. Membership, base ACL and publication
        # binding queries execute under the checkpoint transaction's app role.
        proof = next(
            proof
            for proof in proofs.values()
            if proof.item.source.document_version_id == version_id
        )
        source = proof.item.source
        metadata = {"locators": source.locators, "content_hash": source.content_sha256}
        return Mock(
            base_id=source.base_id,
            document_id=source.document_id,
            version_id=version_id,
            normalized=Mock(sha256=source.normalized_sha256),
            chunks=(
                {"id": str(source.chunk_id), "content": proof.item.text, "metadata": metadata},
            ),
            deletion_epoch=proof.deletion_epoch,
            compaction_annotations=proof.receipt.model_dump(mode="json") if proof.receipt else None,
        )

    owner_reader.repository._snapshot = pinned_snapshot

    reader = Mock(
        search=AsyncMock(return_value=evidence),
        compaction_source=read_source,
        source=AsyncMock(side_effect=lambda **options: proofs[options["source"].chunk_id].item),
        lock_compaction_sources=owner_reader.lock_compaction_sources,
    )
    return evidence, proofs, reader
