"""07-B controlled HTTP integration; real PG/Redis/MinIO, no external provider."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import UUID, uuid4

import psycopg
import pytest
from agent_contracts.manifest import build_agent_manifest, compute_bundle_sha256
from agent_contracts.model_contracts import ModelProfile
from agent_runtime.application.execution.data_adapter import ExecutionDataAdapter
from agent_runtime.application.execution.model_adapter import bind_model_gateway
from agent_runtime.application.run_data_service import RunDataService
from agent_runtime.auth import RuntimePrincipal, revalidate_runtime_authorization
from agent_runtime.engines.langgraph.context import ExecutionCapabilityError
from agent_runtime.engines.langgraph.graph import compile_execution_graph
from agent_runtime.llm.composition import model_gateway_resources
from agent_runtime.llm.response_receipt import EncryptedResponseStore
from agent_runtime.persistence.checkpoint_crypto import CheckpointKeyring
from agent_runtime.persistence.checkpoint_saver import PostgresCheckpointSaver, build_thread_id
from agent_runtime.persistence.object_store import S3SigV4ObjectStore
from agent_runtime.settings import RuntimeSettings
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.runtime.checkpoints.test_langgraph_persistence import (
    _create_test_run_and_job,
    _make_async_scoped_factory,
)
from tests.integration.runtime.execution.test_admission import (
    TEST_BUCKET,
    _register_redis_session,
    _seed_admission_fixture,
    _to_async_pg_url_obj,
    owned_minio_cluster,
    owned_redis_cluster,
)

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def redis_cluster():
    with owned_redis_cluster() as cluster:
        yield cluster


@pytest.fixture(scope="module")
def minio_cluster():
    with owned_minio_cluster() as cluster:
        yield cluster


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case",
    [
        "success",
        "budget_exhausted",
        "model_drift",
        "unknown_profile",
        "input_oversize",
        "unsupported_mode",
    ],
)
async def test_published_input_through_real_gateway_and_http(
    migrated_database,
    redis_cluster,
    minio_cluster,
    tmp_path,
    monkeypatch,
    case,
):
    observed = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            observed.append((self.path, body))
            payload = json.dumps(
                {
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": "Controlled HTTP answer"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    engine = create_async_engine(_to_async_pg_url_obj(migrated_database["app_url"]))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    scoped = _make_async_scoped_factory(migrated_database["app_url"])
    store = S3SigV4ObjectStore(
        endpoint=minio_cluster["url"],
        access_key=minio_cluster["app_user"],
        secret_key=minio_cluster["app_secret"],
        bucket=TEST_BUCKET,
        region="us-east-1",
    )
    try:
        fx = _seed_admission_fixture(migrated_database["owner_url"], redis_cluster["url"])
        tenant, workspace, user = fx["t_a"], fx["w_a1"], fx["dev_a"]
        sid, version, run = str(uuid4()), str(uuid4()), str(uuid4())
        _register_redis_session(redis_cluster["url"], session_id=sid, user_id=user)
        principal = RuntimePrincipal(
            subject=f"dev-{user[:8]}",
            user_id=user,
            tenant_id=tenant,
            workspace_id=workspace,
            roles=("developer",),
            scopes=frozenset({"run:start", "run:read"}),
            token_scopes=frozenset({"run:start", "run:read"}),
            session_id=sid,
        )
        spec = {
            "schemaVersion": "1.0",
            "kind": "Agent",
            "metadata": {"name": "owned-07b"},
            "mode": "react" if case == "unsupported_mode" else "fixed_plan",
            "modelRef": "gpt-4o-mini",
            "persona": {
                "instructions": "Answer the controlled fixture without other dependencies."
            },
            "limits": {"maxSteps": 1, "maxTotalTokens": 1 if case == "budget_exhausted" else 1200},
        }
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            agent, model = conn.execute(
                "SELECT agent_id,model_config_id FROM catalog.agent_versions WHERE id=%s",
                (fx["av_no_grants"],),
            ).fetchone()
            manifest = build_agent_manifest(
                agent_id=agent,
                slug="agent-ok",
                spec=spec,
                model={
                    "modelConfigId": str(model),
                    "provider": "openai",
                    "providerModelId": "gpt-4o-mini",
                    "effectiveSettings": {"max_output_tokens": 1000},
                },
            )
            conn.execute(
                "INSERT INTO catalog.agent_versions "
                "(tenant_id,workspace_id,id,agent_id,version,schema_version,frozen_spec,bundle_sha256,"
                "bundle_manifest,model_config_id,published_by) VALUES (%s,%s,%s,%s,6,'1.0',%s::jsonb,%s,%s::jsonb,%s,%s)",
                (
                    tenant,
                    workspace,
                    version,
                    agent,
                    json.dumps(spec),
                    compute_bundle_sha256(manifest),
                    json.dumps(manifest),
                    model,
                    user,
                ),
            )
            conn.execute(
                "UPDATE catalog.agent_versions SET bindings_sealed_at=now() WHERE id=%s", (version,)
            )
            conn.execute(
                "UPDATE catalog.model_configs SET secret_ref='owned-07b-key' WHERE id=%s", (model,)
            )
            conn.execute(
                "INSERT INTO ops.workspace_budgets "
                "(tenant_id,workspace_id,budget_limit_usd,period_start,period_end) "
                "VALUES (%s,%s,1,now()-interval '1 minute',now()+interval '1 day')",
                (tenant, workspace),
            )

        service = RunDataService(object_store=store, bucket=TEST_BUCKET)
        staged = await service.stage_run_input(
            principal=principal,
            run_id=run,
            agent_version_id=version,
            inputs={"message": "x" * 66000 if case == "input_oversize" else "owned input"},
            conversation_id=fx["conv_dev"],
        )
        key = os.urandom(32)
        _, _, lease = _create_test_run_and_job(
            migrated_database["owner_url"],
            tenant_id=tenant,
            workspace_id=workspace,
            initiated_by=user,
            exec_key=key,
            agent_version_id=version,
            conversation_id=fx["conv_dev"],
            session_id=sid,
            run_id=run,
            input_ref=staged.receipt.ref,
            input_sha256=staged.receipt.sha256,
            input_size_bytes=staged.receipt.size_bytes,
        )
        from platform_common.execution import ExecutionCommand

        adapter = ExecutionDataAdapter(service, scoped)
        if case in {"input_oversize", "unsupported_mode"}:
            with pytest.raises(ExecutionCapabilityError) as denied:
                await adapter.load(
                    ExecutionCommand(lease_identity=lease, payload_ref=staged.receipt.ref),
                    principal,
                )
            assert denied.value.error_code == (
                "invalid_execution_input"
                if case == "input_oversize"
                else "execution_capability_unsupported"
            )
            assert observed == []
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                assert conn.execute(
                    "SELECT count(*) FROM ops.model_reservations WHERE run_id=%s", (run,)
                ).fetchone() == (0,)
            return
        state = await adapter.load(
            ExecutionCommand(lease_identity=lease, payload_ref=staged.receipt.ref), principal
        )
        assert state["inputs"] == {"message": "owned input"}
        assert state["spec"] == spec
        if case == "model_drift":
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                conn.execute(
                    "UPDATE catalog.model_configs SET provider_model_id='changed-model' WHERE id=%s",
                    (model,),
                )

        profile = ModelProfile(
            provider="openai",
            modelId="gpt-4o-mini",
            capabilities={
                "supportsTools": False,
                "supportsJsonSchema": False,
                "supportsStream": False,
                "supportsEmbeddings": False,
            },
            contextLimits={"contextWindow": 8000, "maxOutputTokens": 1000},
            pricing={
                "pricingVersion": "owned-zero-tariff",
                "costPerPromptTokenUsd": "0",
                "costPerCompletionTokenUsd": "0",
            },
        )
        config_path = tmp_path / "owned-gateway.json"
        config_path.write_text(
            json.dumps(
                {
                    "routes": [
                        {
                            "model_config_id": str(model),
                            "adapter": "openai-chat",
                            "profile": profile.model_dump(mode="json"),
                            "endpoint_url": f"http://127.0.0.1:{server.server_port}/v1",
                            "utf8_bound_verified": case != "unknown_profile",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        env_name = f"MODEL_GATEWAY_SECRET_MODEL_GATEWAY_{tenant.replace('-', '_').upper()}_{workspace.replace('-', '_').upper()}_OWNED_07B_KEY"
        monkeypatch.setenv(env_name, "synthetic-fixture-key")

        async def live_check(candidate):
            return await revalidate_runtime_authorization(
                candidate,
                required_scope="run:start",
                session_factory=scoped,
                settings=RuntimeSettings(redis_url=redis_cluster["url"]),
            )

        async with model_gateway_resources(
            RuntimeSettings(
                environment="test",
                model_gateway_config_path=str(config_path),
                model_gateway_allow_local_endpoints=True,
            ),
            principal_check=live_check,
            response_store=EncryptedResponseStore(
                store=store,
                bucket=TEST_BUCKET,
                key_resolver=ScopedRuntimeKeyResolver(
                    {
                        (
                            "agent-runtime",
                            UUID(tenant),
                            UUID(workspace),
                            "runtime_execution",
                            "key-exec-v1",
                        ): key
                    }
                ),
                primary_key_id="key-exec-v1",
            ),
            session_factory=sessions,
        ) as gateway:
            model_call = bind_model_gateway(gateway, sessions, principal, lease)

            async def stage_result(current):
                return await adapter.stage(current, principal, lease)

            saver = PostgresCheckpointSaver(
                session_factory=scoped,
                keyring=CheckpointKeyring.from_primary(key),
                lease_identity=lease,
            )
            graph = compile_execution_graph(saver, model_call, stage_result)
            config = {
                "configurable": {
                    "thread_id": build_thread_id(
                        tenant_id=tenant, workspace_id=workspace, run_id=run
                    )
                }
            }
            result = await graph.ainvoke(state, config, durability="sync")
            if case == "success":
                assert result["status"] == "completed"
                assert result["finalization_intent"]["output_ref"].startswith("s3://")
                assert len(observed) == 1
                assert observed[0][0] == "/v1/chat/completions"
                assert (
                    0 < observed[0][1]["max_tokens"] < 1000
                )  # Remaining run allowance, not the model cap.
                assert (await graph.aget_state(config)).next == ()
            else:
                assert result["status"] == "failed"
                assert observed == []  # Denial happens before any real HTTP dispatch.
                if case == "budget_exhausted":
                    assert result["error_code"] == "context_budget_exceeded"
        with psycopg.connect(migrated_database["owner_url"]) as conn:
            attempts = conn.execute(
                "SELECT status FROM ops.model_reservations WHERE run_id=%s", (run,)
            ).fetchall()
            assert attempts == ([("settled",)] if case == "success" else [])
            assert conn.execute(
                "SELECT status FROM runtime.runs WHERE id=%s", (run,)
            ).fetchone() == ("running",)
    finally:
        await store.aclose()
        await engine.dispose()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
