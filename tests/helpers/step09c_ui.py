"""Single-context OIDC/producer/RAG orchestration on owned resources only."""

import asyncio
import hashlib
import json
import os
import socket
import sys
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import uvicorn
from agent_contracts.knowledge_intake import canonical_intake
from agent_runtime.knowledge_api import QdrantVectorIndex, RuntimeSettings, model_gateway_resources
from control_api.core import database
from control_api.core.database import get_db_session
from control_api.core.settings import settings
from control_api.main import app
from control_api.modules.identity.providers.oidc_client import oidc_client
from control_api.modules.identity.repositories.auth_transaction_repository import (
    RedisAuthTransactionStore,
)
from control_api.modules.knowledge.models.processing import ProcessingAdmission
from jobs_worker.knowledge.index_consumer import IndexConsumer
from jobs_worker.knowledge.index_repository import IndexRepository
from jobs_worker.knowledge.processing_artifacts import digest
from jobs_worker.knowledge.processing_storage import ProcessingObjects
from platform_common.e5_identity import EMBEDDING_MODEL
from platform_common.ingest_sessions import RedisIngestSessionAuthority

from evals.document_qa import load_dataset
from tests.fixtures.oidc_http_server import run_oidc_http_server
from tests.integration.knowledge.intake.test_uploads import create
from tests.integration.knowledge.processing.text import test_worker as parser
from tests.integration.model_gateway.test_budget_ledger import _async_url, _profile
from tests.integration.runtime.cancellation.result_support import ControlledProvider
from tests.integration.runtime.events.test_streaming import _spawn_event_uvicorn
from tests.integration.workspaces.test_rbac_browser import (
    _find_free_port,
    _find_playwright_python,
)

ROOT = Path(__file__).resolve().parents[2]


async def continuous_ui(env, repo, store, snapshot, counter, qdrant, directory, monkeypatch):
    evidence = Path(os.environ["STEP09C_UI_EVIDENCE"])
    live = os.environ.get("STEP09C_UI_LIVE") == "1"
    if live:
        from tests.helpers.live_gemini_acceptance import INPUT_RATE, MODEL, OUTPUT_RATE
        from tests.helpers.step09c_ui_live import Step09cUiLiveProvider

        provider = Step09cUiLiveProvider(evidence)
        vendor, model_name, output_tokens = "gemini", MODEL, 2048
        input_rate, output_rate = str(INPUT_RATE), str(OUTPUT_RATE)
    else:
        provider = ControlledProvider()
        vendor, model_name, output_tokens = "openai", "gpt-4o-mini", 64
        input_rate, output_rate = "0.00001", "0.00002"
    sessions = RedisIngestSessionAuthority(env["redis_url"])
    children = []
    browser = None
    server = None
    api_task = None
    listener = None
    parser.text_env.__wrapped__(env)
    repo.processing = ProcessingAdmission(
        canonical_intake(env["profile"]), "fixture-key-ref", env["cipher"], sessions
    )

    async def db():
        async with repo.factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = db
    monkeypatch.setattr(database, "AsyncSessionLocal", repo.factory)
    monkeypatch.setattr(settings, "redis_url", env["redis_url"])
    monkeypatch.setattr(settings, "knowledge_publication_enabled", True)
    monkeypatch.setattr(settings, "knowledge_retrieval_enabled", True)
    monkeypatch.setattr(settings, "knowledge_qdrant_url", qdrant)
    embedding, generation = uuid4(), uuid4()
    profile = _profile()
    profile.provider, profile.model_id = "local", EMBEDDING_MODEL
    profile.capabilities.supports_embeddings = True
    profile.pricing.cost_per_prompt_token_usd = profile.pricing.cost_per_completion_token_usd = (
        Decimal(0)
    )
    profile.pricing.pricing_version = "local-e5-explicit-zero-v1"
    gen_profile = _profile().model_dump(mode="json", by_alias=True)
    gen_profile.update(provider=vendor, modelId=model_name)
    gen_profile["capabilities"] = {
        "supportsTools": False,
        "supportsJsonSchema": False,
        "supportsStream": False,
        "supportsEmbeddings": False,
    }
    gen_profile["contextLimits"] = {"contextWindow": 16384, "maxOutputTokens": output_tokens}
    gen_profile["pricing"] = {
        "pricingVersion": "google-standard-20261223" if live else "qa-fixture",
        "costPerPromptTokenUsd": input_rate,
        "costPerCompletionTokenUsd": output_rate,
    }
    routes = {
        "routes": [
            {
                "model_config_id": str(embedding),
                "profile": profile.model_dump(mode="json"),
                "adapter": "e5",
            },
            {
                "model_config_id": str(generation),
                "profile": gen_profile,
                "adapter": "openai-chat",
                "endpoint_url": provider.endpoint,
                "utf8_bound_verified": not live,
                "token_policy": "gemini_count_tokens_estimate" if live else "utf8_bound",
            },
        ]
    }
    config = directory / "continuous-routes.json"
    config.write_text(json.dumps(routes), encoding="utf8")
    index_config = directory / "continuous-index-routes.json"
    index_config.write_text(json.dumps({"routes": [routes["routes"][0]]}), encoding="utf8")
    (evidence / "configuration.json").write_text(
        json.dumps(
            {
                "routes": routes["routes"],
                "processing_profile": env["profile"],
                "provider": "GEMINI_LIVE" if live else "CONTROLLED_HTTP",
                "paid_requests_before_start": 0,
                "prerequisites": [
                    "test IdP/identity",
                    "workspace memberships",
                    "empty Knowledge base",
                    "model routes and budget",
                    "pinned processing resources",
                ],
                "not_preprovisioned": ["document", "Agent", "binding", "publication", "result"],
                "fixture_sessions": "Inherited administrative fixture sessions are used only to create the empty base. Browser receives none.",
            },
            indent=2,
        ),
        encoding="utf8",
    )
    with psycopg.connect(env["db"]["owner_url"]) as conn:
        for model, name, route_vendor, model_id in [
            (embedding, "ui-e5", "local", EMBEDDING_MODEL),
            (generation, "ui-generation", vendor, model_name),
        ]:
            conn.execute(
                "INSERT INTO catalog.model_configs(tenant_id,workspace_id,id,name,provider,provider_model_id,settings) VALUES(%s,%s,%s,%s,%s,%s,%s::jsonb)",
                (
                    env["t"],
                    env["w"],
                    model,
                    name,
                    route_vendor,
                    model_id,
                    json.dumps({"max_output_tokens": output_tokens})
                    if model == generation
                    else "{}",
                ),
            )
        conn.execute(
            "INSERT INTO ops.workspace_budgets(tenant_id,workspace_id,budget_limit_usd,period_start,period_end) VALUES(%s,%s,1,now()-interval '1 day',now()+interval '1 day')",
            (env["t"], env["w"]),
        )
        if live:
            conn.execute(
                "UPDATE catalog.model_configs SET secret_ref='ui-live-key' WHERE tenant_id=%s AND workspace_id=%s AND id=%s",
                (env["t"], env["w"], generation),
            )
            conn.execute(
                "UPDATE ops.workspace_budgets SET budget_limit_usd=%s WHERE tenant_id=%s AND workspace_id=%s",
                (provider.limit, env["t"], env["w"]),
            )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            base = await create(client, env, "continuous-ui")
        origin = f"http://127.0.0.1:{_find_free_port()}"
        monkeypatch.setattr(settings, "allowed_origins", [origin, "http://test"])
        monkeypatch.setattr(settings, "session_cookie_secure", False)
        runtime_env = {
            "MODEL_LIVE_API_KEY": "",
            "S3_ENDPOINT": env["minio"][1],
            "S3_ACCESS_KEY": "fixture_app",
            "S3_SECRET_KEY": env["minio"][2],
            "S3_BUCKET": "knowledge-fixture",
            "RUN_EXECUTION_GRANTS_ENABLED": "true",
            "RUN_EXECUTION_KEY": os.urandom(32).hex(),
            "RUN_KNOWLEDGE_ENABLED": "true",
            "KNOWLEDGE_QDRANT_URL": qdrant,
            "RUN_ADMISSION_EXECUTION_ENABLED": "true",
            "MODEL_GATEWAY_CONFIG_PATH": "",
            "MODEL_GATEWAY_ALLOW_LOCAL_ENDPOINTS": "true",
            "E5_MODEL_SNAPSHOT": str(snapshot),
            "RUNTIME_JWT_SECRET": settings.runtime_jwt_secret.get_secret_value(),
            "RUNTIME_JWT_ISSUER": settings.runtime_jwt_issuer,
            "RUNTIME_JWT_AUDIENCE": settings.runtime_jwt_audience,
            "QDRANT_HEALTH_URL": "http://127.0.0.1:1/healthz",
        }
        runtime_proc, runtime_port, runtime_log = await asyncio.to_thread(
            _spawn_event_uvicorn,
            app_url=env["db"]["app_url"],
            redis_url=env["redis_url"],
            log_path=evidence / "runtime.log",
            extra_env=runtime_env,
        )
        children.append((runtime_proc, runtime_log))
        with run_oidc_http_server() as (idp, issuer):
            listener = socket.socket()
            idp.interactive_login_profile = {
                "subject": str(env["users"]["owner"]),
                "name": "Continuous QA Reviewer",
                "email": "qa@example.invalid",
            }
            idp.observed_auth_queries = []
            with psycopg.connect(env["db"]["owner_url"]) as conn:
                conn.execute(
                    "UPDATE iam.users SET issuer=%s WHERE id=%s", (issuer, env["users"]["owner"])
                )
            transaction_store = RedisAuthTransactionStore(env["redis_url"])
            monkeypatch.setattr(oidc_client, "store", transaction_store)
            monkeypatch.setattr(oidc_client, "_jwks_cache", None)
            monkeypatch.setattr(oidc_client, "_jwks_fetched_at", 0.0)
            monkeypatch.setattr(settings, "oidc_issuer", issuer)
            monkeypatch.setattr(settings, "oidc_redirect_uri", origin + "/v1/auth/callback")
            listener.bind(("127.0.0.1", 0))
            control_port = listener.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False))
            api_task = asyncio.create_task(server.serve(sockets=[listener]))
            web_log = (evidence / "studio.log").open("wb")
            web = await asyncio.create_subprocess_exec(
                "node",
                str(ROOT / "apps/studio-web/node_modules/next/dist/bin/next"),
                "dev",
                "-H",
                "127.0.0.1",
                "-p",
                origin.rsplit(":", 1)[1],
                cwd=ROOT / "apps/studio-web",
                env={
                    **os.environ,
                    "MODEL_LIVE_API_KEY": "",
                    "NEXT_TELEMETRY_DISABLED": "1",
                    "CONTROL_API_INTERNAL_URL": f"http://127.0.0.1:{control_port}",
                    "RUNTIME_API_URL": f"http://127.0.0.1:{runtime_port}",
                },
                stdout=web_log,
                stderr=asyncio.subprocess.STDOUT,
            )
            children.append((web, web_log))
            async with asyncio.timeout(90), httpx.AsyncClient(trust_env=False) as probe:
                while web.returncode is None:
                    try:
                        if (await probe.get(origin + "/login", timeout=10)).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.3)
                else:
                    raise AssertionError("Owned Studio exited")
            browser = await asyncio.create_subprocess_exec(
                _find_playwright_python(),
                str(ROOT / "tests/e2e/run_playwright_document_qa_ui.py"),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=(evidence / "browser-errors.log").open("wb"),
            )
            packet = {
                "origin": origin,
                "workspace": str(env["w"]),
                "tenant": str(env["t"]),
                "user": str(env["users"]["owner"]),
                "base": base["id"],
                "model": str(generation),
                "text": load_dataset()["corpus"]["text"],
                "evidence": str(evidence),
                "live": live,
            }
            browser.stdin.write((json.dumps(packet) + "\n").encode())
            await browser.stdin.drain()

            async def receive():
                line = await asyncio.wait_for(browser.stdout.readline(), 180)
                assert line, "Browser exited; see browser-errors.log"
                return json.loads(line)

            uploaded = await receive()
            assert uploaded["phase"] == "uploaded", uploaded
            version = uploaded["receipt"]["document_version_id"]
            _, _, parse_consumer = parser.composed(
                env, repo, store, sessions, counter, directory / "parse-journal.json"
            )
            try:
                assert await parse_consumer.run_once("continuous-ui-parse")
            finally:
                await parse_consumer.aclose()
            collection = "ui_" + uuid4().hex
            index = QdrantVectorIndex(url=qdrant, collection=collection)
            await asyncio.to_thread(index.ensure_collection)
            async with model_gateway_resources(
                RuntimeSettings(
                    environment="test",
                    model_gateway_config_path=str(index_config),
                    e5_model_snapshot=str(snapshot),
                )
            ) as gateway:
                index_repo = IndexRepository(
                    repo.factory,
                    tenant_id=env["t"],
                    workspace_id=env["w"],
                    cipher=env["cipher"],
                    sessions=sessions,
                    profile_sha256=digest(canonical_intake(env["profile"])),
                    enabled=True,
                    backend_available=True,
                    index_stage=True,
                )
                consumer = IndexConsumer(
                    index_repo,
                    ProcessingObjects(store),
                    gateway,
                    index,
                    model_config_id=embedding,
                    collection=collection,
                )
                try:
                    assert await consumer.run_once("continuous-ui-index")
                finally:
                    await consumer.aclose()
            browser.stdin.write(b'{"processed":true}\n')
            await browser.stdin.drain()
            accepted = await receive()
            assert accepted["phase"] == "accepted", accepted
            worker_log = (evidence / "worker.log").open("wb")
            scoped_secret = {}
            if live:
                secret_name = (
                    "MODEL_GATEWAY_SECRET_MODEL_GATEWAY_"
                    + str(env["t"]).replace("-", "_").upper()
                    + "_"
                    + str(env["w"]).replace("-", "_").upper()
                    + "_UI_LIVE_KEY"
                )
                scoped_secret[secret_name] = os.environ["MODEL_LIVE_API_KEY"]
            worker = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "jobs_worker.main",
                "--mode",
                "jobs",
                "--once",
                cwd=ROOT,
                env={
                    **os.environ,
                    **runtime_env,
                    **scoped_secret,
                    "ENVIRONMENT": "test",
                    "MODEL_GATEWAY_CONFIG_PATH": str(config),
                    "DATABASE_URL": _async_url(env["db"]["app_url"]).replace(
                        "+asyncpg", "+psycopg"
                    ),
                    "REDIS_URL": env["redis_url"],
                    "WORKER_TENANT_ID": str(env["t"]),
                    "WORKER_WORKSPACE_ID": str(env["w"]),
                    "RUN_WORKER_EXECUTION_ENABLED": "true",
                    **{
                        f"KNOWLEDGE_{stage}_ENABLED": "false"
                        for stage in [
                            "INDEX_PROCESSING",
                            "REBUILD",
                            "PURGE",
                            "TEXT_PROCESSING",
                            "OFFICE_PROCESSING",
                            "PDF_TEXT_PROCESSING",
                            "PDF_OCR_PROCESSING",
                        ]
                    },
                },
                stdout=worker_log,
                stderr=asyncio.subprocess.STDOUT,
            )
            children.append((worker, worker_log))
            assert await asyncio.wait_for(worker.wait(), 120) == 0
            finished = await receive()
            assert finished["phase"] == "finished", finished
            (evidence / "browser-output.json").write_text(
                json.dumps(finished, indent=2, ensure_ascii=False), encoding="utf8"
            )
            assert await asyncio.wait_for(browser.wait(), 15) == 0
            assert len(provider.calls) == 1
            assert len(idp.observed_auth_queries) == 1 and not idp.issued_codes
            body = provider.calls[0]
            envelope = json.loads(body["messages"][1]["content"].rsplit("\n", 1)[-1])
            assert [item["source"] for item in envelope["untrusted_document_evidence"]] == finished[
                "result"
            ]["output"]["sources"]
            assert finished["source"]["source"] in finished["result"]["output"]["sources"]
            assert (
                hashlib.sha256(finished["source"]["text"].encode()).hexdigest()
                == finished["source"]["source"]["content_sha256"]
            )
            (evidence / "dispatch-identities.json").write_text(
                json.dumps(
                    {
                        "request_sha256": hashlib.sha256(
                            json.dumps(body, sort_keys=True).encode()
                        ).hexdigest(),
                        "prompt_sha256": hashlib.sha256(
                            body["messages"][0]["content"].encode()
                        ).hexdigest(),
                        "context_sha256": digest(canonical_intake(envelope)),
                        "evidence": envelope,
                        "publication": accepted["publication"],
                        "run": accepted["run"],
                        "generation_calls": 1,
                        "paid_calls": len(provider.calls) if live else 0,
                    },
                    indent=2,
                ),
                encoding="utf8",
            )
            authoritative_checks(env, accepted, version, evidence, provider, live)
            (evidence / "journey-summary.json").write_text(
                json.dumps(
                    {
                        "status": "PASS",
                        "browser_contexts": 1,
                        "oidc_redirect_callback": True,
                        "controlled_generation": not live,
                        "generation_calls": 1,
                        "paid_calls": len(provider.calls) if live else 0,
                        "reload_no_new_generation": True,
                    },
                    indent=2,
                ),
                encoding="utf8",
            )
    finally:
        (evidence / "provider-requests.json").write_text(
            json.dumps(
                {
                    "provider": "GEMINI_LIVE" if live else "CONTROLLED_HTTP",
                    "generation_dispatches": len(provider.calls),
                    "outbound_paid_generation_dispatches": len(provider.calls) if live else 0,
                    "outbound_count_requests": getattr(provider, "count_calls", 0),
                    "no_automatic_generation_retry": True,
                },
                indent=2,
            ),
            encoding="utf8",
        )
        if browser and browser.returncode is None:
            browser.kill()
            await browser.wait()
        for process, log in reversed(children):
            if os.name == "nt" and (
                process.returncode is None
                if isinstance(process, asyncio.subprocess.Process)
                else process.poll() is None
            ):
                # Next/Python launch child servers on Windows. Stop only this owned tree.
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await killer.wait()
            if isinstance(process, asyncio.subprocess.Process):
                if process.returncode is None:
                    process.terminate()
                    await process.wait()
            else:
                if process.poll() is None:
                    process.terminate()
                    await asyncio.to_thread(process.wait, 15)
            log.close()
        if server:
            server.should_exit = True
        if api_task:
            await asyncio.wait_for(api_task, 15)
        if listener:
            listener.close()
        if "transaction_store" in locals():
            transaction_store._client.close()
        app.dependency_overrides.pop(get_db_session, None)
        await sessions.aclose()
        provider.close()


def authoritative_checks(env, accepted, version, evidence, provider, live):
    run = accepted["run"]["run_id"]
    with psycopg.connect(env["db"]["app_url"]) as conn:
        conn.execute(
            "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
            (str(env["t"]), str(env["w"])),
        )
        scope = (env["t"], env["w"])
        counts = {}
        for name, query in {
            "runs": "SELECT count(*) FROM runtime.runs WHERE tenant_id=%s AND workspace_id=%s",
            "generation_usage": "SELECT count(*) FROM ops.model_usage WHERE tenant_id=%s AND workspace_id=%s AND run_id=%s AND usage_source='provider'",
            "receipts": "SELECT count(*) FROM ops.model_attempts a JOIN ops.model_reservations r ON (r.tenant_id,r.workspace_id,r.id)=(a.tenant_id,a.workspace_id,a.reservation_id) WHERE r.tenant_id=%s AND r.workspace_id=%s AND r.run_id=%s AND a.response_ref IS NOT NULL",
            "tool_operations": "SELECT count(*) FROM runtime.tool_operations WHERE tenant_id=%s AND workspace_id=%s AND run_id=%s",
        }.items():
            counts[name] = conn.execute(
                query, scope if name == "runs" else (*scope, run)
            ).fetchone()[0]
        assert counts == {"runs": 1, "generation_usage": 1, "receipts": 1, "tool_operations": 0}, (
            counts
        )
        state = conn.execute(
            "SELECT status,agent_version_id,initiated_by FROM runtime.runs WHERE tenant_id=%s AND workspace_id=%s AND id=%s",
            (*scope, run),
        ).fetchone()
        assert (
            state[0] == "succeeded"
            and str(state[1]) == accepted["publication"]["agent_version_id"]
            and state[2] == env["users"]["owner"]
        ), state
        document = conn.execute(
            "SELECT status FROM knowledge.document_versions WHERE tenant_id=%s AND workspace_id=%s AND id=%s",
            (*scope, version),
        ).fetchone()
        assert document[0] == "published", document
        publication = accepted["publication"]
        pointer = conn.execute(
            "SELECT agent_version_id,environment,revision FROM catalog.agent_publications WHERE tenant_id=%s AND workspace_id=%s AND id=%s",
            (*scope, publication["publication_id"]),
        ).fetchone()
        assert (str(pointer[0]), pointer[1], pointer[2]) == (
            publication["agent_version_id"],
            "development",
            publication["revision"],
        )
        frozen = conn.execute(
            "SELECT frozen_spec,bundle_sha256,bindings_sealed_at,model_config_id FROM catalog.agent_versions WHERE tenant_id=%s AND workspace_id=%s AND id=%s",
            (*scope, publication["agent_version_id"]),
        ).fetchone()
        bindings = conn.execute(
            "SELECT base_id FROM catalog.agent_knowledge_bindings WHERE tenant_id=%s AND workspace_id=%s AND agent_version_id=%s",
            (*scope, publication["agent_version_id"]),
        ).fetchall()
        assert [str(b[0]) for b in bindings] == frozen[0]["knowledgeRefs"]
        assert frozen[2] is not None and frozen[1] == publication["bundle_sha256"]
        assert str(frozen[3]) == frozen[0]["modelRef"]
        model = conn.execute(
            "SELECT provider,provider_model_id,settings FROM catalog.model_configs WHERE tenant_id=%s AND workspace_id=%s AND id=%s",
            (*scope, frozen[3]),
        ).fetchone()
        configured = json.loads((evidence / "configuration.json").read_bytes())["routes"][1][
            "profile"
        ]
        assert model[0] == configured["provider"] and model[1] == configured["modelId"]
        assert model[2]["max_output_tokens"] == configured["contextLimits"]["maxOutputTokens"]
        operation = conn.execute(
            "SELECT external_request_key,request_sha256,input_sha256 FROM runtime.runs WHERE tenant_id=%s AND workspace_id=%s AND id=%s",
            (*scope, run),
        ).fetchone()
        assert operation[0] and len(operation[1]) == len(operation[2]) == 64
        events = conn.execute(
            "SELECT sequence,event_type FROM runtime.run_events WHERE tenant_id=%s AND workspace_id=%s AND run_id=%s ORDER BY sequence",
            (*scope, run),
        ).fetchall()
        assert sum(event[1] == "run.completed" for event in events) == 1
        attempts = conn.execute(
            "SELECT a.id,r.id,r.operation_key,r.request_hash,a.response_sha256,u.input_tokens,u.output_tokens,u.cost_usd FROM ops.model_attempts a JOIN ops.model_reservations r ON (r.tenant_id,r.workspace_id,r.id)=(a.tenant_id,a.workspace_id,a.reservation_id) JOIN ops.model_usage u ON (u.tenant_id,u.workspace_id,u.reservation_id)=(r.tenant_id,r.workspace_id,r.id) WHERE r.tenant_id=%s AND r.workspace_id=%s AND r.run_id=%s AND a.response_ref IS NOT NULL",
            (*scope, run),
        ).fetchall()
        assert len(attempts) == 1
        accounting = {
            "generation_dispatches": len(provider.calls),
            "paid_generation_dispatches": 1 if live else 0,
            "count_requests": getattr(provider, "count_calls", 0),
            "ledger_input_tokens": attempts[0][5],
            "ledger_output_tokens": attempts[0][6],
            "ledger_cost_usd": str(attempts[0][7]),
            "cost_basis": "pinned tariff ledger; not an invoice cap",
        }
        if live:
            reported = provider.summary["usage"]
            assert attempts[0][5] == reported["prompt_tokens"]
            assert attempts[0][6] == reported["total_tokens"] - reported["prompt_tokens"]
            assert Decimal(0) <= attempts[0][7] <= provider.limit
            accounting["provider_usage"] = reported
            accounting["tariff_cap_usd"] = str(provider.limit)
        else:
            assert (attempts[0][5], attempts[0][6]) == (5, 2)
        (evidence / "accounting.json").write_text(json.dumps(accounting, indent=2), encoding="utf8")
        chunks = conn.execute(
            "SELECT c.id,c.ordinal,encode(sha256(convert_to(c.content,'UTF8')),'hex') FROM knowledge.chunks c WHERE c.tenant_id=%s AND c.workspace_id=%s AND c.document_version_id=%s ORDER BY c.ordinal",
            (*scope, version),
        ).fetchall()
        assert chunks
        jobs = conn.execute(
            "SELECT i.id,i.status,j.id,j.status FROM knowledge.ingestion_jobs i JOIN runtime.jobs j ON (j.tenant_id,j.workspace_id,j.id)=(i.tenant_id,i.workspace_id,i.runtime_job_id) WHERE i.tenant_id=%s AND i.workspace_id=%s AND i.document_version_id=%s",
            (*scope, version),
        ).fetchall()
        assert len(jobs) == 1 and jobs[0][1] == "succeeded" and jobs[0][3] == "done"
        role = conn.execute(
            "SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ).fetchone()
        assert role == (False, False)
        conn.execute("SELECT set_config('app.workspace_id',%s,true)", (str(env["other_w"]),))
        assert conn.execute(
            "SELECT count(*) FROM runtime.runs WHERE tenant_id=%s AND workspace_id=%s AND id=%s",
            (*scope, run),
        ).fetchone() == (0,)
        (evidence / "authoritative-state.json").write_text(
            json.dumps(
                {
                    "counts": counts,
                    "run_state": [str(x) for x in state],
                    "document_status": document[0],
                    "publication": publication,
                    "bindings": [str(b[0]) for b in bindings],
                    "binding_sealed_at": str(frozen[2]),
                    "model_settings": {
                        "provider": model[0],
                        "model": model[1],
                        "settings": model[2],
                    },
                    "operation_identity": list(operation),
                    "events": events,
                    "generation_attempt_and_usage": [[str(x) for x in a] for a in attempts],
                    "chunks": [[str(x) for x in c] for c in chunks],
                    "ingestion_jobs": [[str(x) for x in j] for j in jobs],
                    "app_role_no_superuser_no_bypassrls": True,
                    "wrong_workspace_rls_denied": True,
                },
                indent=2,
            ),
            encoding="utf8",
        )
