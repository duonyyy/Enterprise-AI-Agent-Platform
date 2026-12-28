"""Opt-in real local inference through the receipt worker, with controlled retrieval."""

import json
import os
from contextlib import asynccontextmanager
from hashlib import sha256

import psycopg
import pytest
from agent_runtime import execution_api
from agent_runtime.application.execution.knowledge import RunKnowledge
from agent_runtime.context.compactor import CompactionPlanner
from agent_runtime.llm.gateway import ModelGateway
from agent_runtime.persistence.compaction_attempts import read_state
from agent_runtime.settings import get_settings
from platform_common.execution import ExecutionCommand, ExecutionDispositionType
from redis import Redis

from tests.helpers.qwen_context import route
from tests.integration.knowledge.compaction.test_checkpoint_recovery import (
    case as case,  # noqa: PLC0414
)
from tests.integration.knowledge.compaction.test_checkpoint_recovery import (
    knowledge_samples,
)
from tests.integration.knowledge.compaction.test_checkpoint_recovery import (
    redis_cluster as redis_cluster,  # noqa: PLC0414
)
from tests.integration.knowledge.compaction.test_checkpoint_recovery import (
    versioned as versioned,  # noqa: PLC0414
)
from tests.integration.runtime.execution.test_admission import (
    TEST_BUCKET,
    _register_redis_session,
    _to_async_pg_url_obj,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.anyio,
    pytest.mark.skipif(
        os.getenv("RUN_LOCAL_QWEN_CONTEXT") != "1", reason="Requires pinned local Ollama"
    ),
]

QUOTE = "Goal: ship Atlas. Constraint: offline only. Failed test: T17. Next: fix parser."


@pytest.mark.parametrize(
    ("case", "overflow"),
    [("qwen_text", False), ("qwen_qa", False), ("qwen_qa", True)],
    indirect=["case"],
)
async def test_local_context(case, overflow, redis_cluster, versioned, monkeypatch, tmp_path):
    lease = case.lease
    scope = case.request.context.scope
    qa = case.knowledge_base_id is not None
    with psycopg.connect(case.owner) as db:
        model, ref = db.execute(
            "SELECT v.model_config_id,r.input_ref FROM runtime.runs r JOIN catalog.agent_versions v ON v.id=r.agent_version_id WHERE r.id=%s",
            (lease.run_id,),
        ).fetchone()
        db.execute(
            "INSERT INTO governance.retention_policies (tenant_id,workspace_id,data_class,retention_days) VALUES (%s,%s,'context_compaction',1)",
            (lease.tenant_id, lease.workspace_id),
        )
    _register_redis_session(
        redis_cluster["url"], session_id=case.session_id, user_id=str(scope.user_id)
    )
    with Redis.from_url(redis_cluster["url"], decode_responses=True) as sessions:
        key = f"auth:session:{case.session_id}"
        stored = json.loads(sessions.get(key))
        stored.update(issuer="https://issuer.fixture", subject=str(scope.user_id))
        sessions.set(key, json.dumps(stored), keepttl=True)
    config = tmp_path / "routes.json"
    local_route = route(model)
    if overflow:
        local_route["profile"]["contextLimits"]["contextWindow"] = 4400
    config.write_text(json.dumps({"routes": [local_route]}), encoding="utf8")
    prefix = f"{scope.tenant_id}_{scope.workspace_id}".replace("-", "_").upper()
    env = {
        "DATABASE_URL": _to_async_pg_url_obj(case.app).render_as_string(hide_password=False),
        "REDIS_URL": redis_cluster["url"],
        "ENVIRONMENT": "test",
        "S3_ENDPOINT": versioned["url"],
        "S3_ACCESS_KEY": versioned["app_user"],
        "S3_SECRET_KEY": versioned["app_secret"],
        "S3_BUCKET": TEST_BUCKET,
        "MODEL_GATEWAY_ALLOW_LOCAL_ENDPOINTS": "true",
        "MODEL_GATEWAY_CONFIG_PATH": str(config),
        "RUN_EXECUTION_GRANTS_ENABLED": "true",
        "RUN_EXECUTION_KEY": case.key.hex(),
        "RUN_KNOWLEDGE_ENABLED": str(qa),
        "RUN_KNOWLEDGE_COMPACTION_ENABLED": str(qa),
    }
    env[f"MODEL_GATEWAY_SECRET_MODEL_GATEWAY_{prefix}_LOCAL_QWEN"] = "local-only"
    env[f"MODEL_GATEWAY_SECRET_AGENT_RUNTIME_{prefix}_RUNTIME_COMPACTION_V1"] = (
        case.envelope_key.hex()
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    await execution_api.close_execution_resources()
    get_settings.cache_clear()
    settings = get_settings()
    objects = execution_api.create_object_store(settings)
    try:
        await objects.create_versioned_object(
            key=case.input_key,
            data=case.input_body,
            expected_sha256=sha256(case.input_body).hexdigest(),
        )
    finally:
        await objects.aclose()
    if qa:
        evidence, _, reader = knowledge_samples(case, scope, QUOTE)

        @asynccontextmanager
        async def resources(*args):
            yield RunKnowledge(reader, settings)

        monkeypatch.setattr(execution_api, "knowledge_resources", resources)
    measurements = []
    plan = CompactionPlanner.plan

    def measured(self, request, counter):
        outcome = plan(self, request, counter)
        if outcome.candidate:
            measurement = outcome.candidate.measurement
            measurements.append(measurement)
            print("R2 UTF-8 bounds", measurement.before_tokens, "->", measurement.after_tokens)
        else:
            print("reason", outcome.reason)
        return outcome

    monkeypatch.setattr(CompactionPlanner, "plan", measured)
    seen = []
    generate = ModelGateway.generate

    async def observe(self, session, request, **kwargs):
        admission = kwargs["context_admission"]
        content = request.messages[1].content
        if qa:
            head = await case.saver().aget_tuple(case.config)
            ledger = read_state(head.checkpoint["channel_values"])
            assert ledger.activation_count == 1 and ledger.active_artifact
            payload = json.loads(content.split("\n")[-1])["untrusted_document_evidence"]
            assert payload[0]["extractive_summary"]["excerpts"][0]["quote"] == QUOTE
            assert "removed" not in content
            assert [i["source"]["chunk_id"] for i in payload] == [
                str(i.source.chunk_id) for i in evidence
            ]
            print("R2 projected bound", admission.tokens, "allowance", admission.allowance)
        else:
            assert "RIVER42" in content and "Answer briefly" in request.messages[0].content
        response = await generate(self, session, request, **kwargs)
        seen.append(response)
        return response

    monkeypatch.setattr(ModelGateway, "generate", observe)
    try:
        worker = execution_api.create_receipt_worker_executor(
            lease.tenant_id, lease.workspace_id, settings
        )
        result = await worker.execute(ExecutionCommand(lease_identity=lease, payload_ref=ref))
        print(result.disposition, result.error_code, len(seen))
        if overflow:
            assert result.terminal and result.error_code == "context_budget_exceeded"
            assert not seen
            with psycopg.connect(case.owner) as db:
                assert db.execute(
                    "SELECT status,error_code FROM runtime.runs WHERE id=%s", (lease.run_id,)
                ).fetchone() == ("failed", "context_budget_exceeded")
                assert db.execute(
                    "SELECT count(*) FROM ops.model_reservations WHERE run_id=%s", (lease.run_id,)
                ).fetchone() == (0,)
            return
        assert result.disposition == ExecutionDispositionType.COMPLETED
        assert len(seen) == 1
        if qa:
            (measurement,) = measurements
            assert (
                measurement.after_tokens
                <= measurement.input_allowance_tokens
                < measurement.before_tokens
            )
            assert 0 < seen[0].usage.input_tokens <= measurement.after_tokens
        else:
            assert not measurements
        answer = seen[0].message.content
        print("Qwen", seen[0].usage.input_tokens, seen[0].usage.output_tokens, answer)
        assert all(
            word in answer.lower()
            for word in (["atlas", "offline", "t17", "parser"] if qa else ["river42"])
        )
        with psycopg.connect(case.owner) as db:
            assert db.execute(
                "SELECT status FROM ops.model_reservations WHERE run_id=%s", (lease.run_id,)
            ).fetchall() == [("settled",)]
    finally:
        await execution_api.close_execution_resources()
        get_settings.cache_clear()
