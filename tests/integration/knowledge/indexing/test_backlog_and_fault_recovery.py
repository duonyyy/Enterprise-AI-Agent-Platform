"""Shared-workspace load and bounded faults using owned real 08-E fixtures."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from agent_contracts.knowledge_intake import canonical_intake
from agent_runtime.knowledge.embeddings import E5EmbeddingModel, EmbeddingUnavailable
from agent_runtime.knowledge_api import QdrantVectorIndex, RuntimeSettings, model_gateway_resources
from control_api.modules.knowledge.models.processing import ProcessingAdmission
from jobs_worker.knowledge.chunking import ChunkOptions, plan_chunks
from jobs_worker.knowledge.index_consumer import IndexConsumer
from jobs_worker.knowledge.index_repository import IndexRepository
from jobs_worker.knowledge.markdown_adapter import analyze_markdown
from jobs_worker.knowledge.processing_artifacts import build_artifacts, digest
from jobs_worker.knowledge.processing_storage import ProcessingObjects, ProcessingStorage
from jobs_worker.knowledge.text_adapters import UnicodeGraphemes
from jobs_worker.knowledge.text_core import decode_text
from jobs_worker.worker import JobWorker
from platform_common.e5_identity import EMBEDDING_MODEL
from platform_common.ingest_authority import SessionAuthorityUnavailable
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from psycopg import sql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from test_postgres_fixture import docker, verify_owned

from tests.integration.knowledge.indexing.e5_snapshot import provisioned_e5_snapshot
from tests.integration.knowledge.indexing.test_index_publication import (
    qdrant_resource as stage_qdrant,
)
from tests.integration.knowledge.intake.test_uploads import (
    app,
    connections,
    create,
    headers,
    send,
    settings,
)
from tests.integration.knowledge.intake.test_uploads import environment as intake_environment
from tests.integration.knowledge.intake.test_uploads import minio as intake_minio
from tests.integration.knowledge.processing.test_authority_and_persistence import owner
from tests.integration.knowledge.processing.test_authority_and_persistence import (
    processing_env as stage_env,
)
from tests.integration.knowledge.processing.test_authority_and_persistence import (
    real_counter as stage_counter,
)
from tests.integration.knowledge.processing.test_authority_and_persistence import (
    redis_resource as stage_redis,
)
from tests.integration.model_gateway.test_budget_ledger import _async_url, _profile

environment = intake_environment
minio = intake_minio
processing_env = stage_env
real_counter = stage_counter
redis_resource = stage_redis
qdrant_resource = stage_qdrant
pytestmark = pytest.mark.integration


def queue_state(env):
    with psycopg.connect(env["db"]["owner_url"]) as conn:
        return conn.execute(
            """SELECT v.id,v.status,j.id,j.status,j.attempt,j.closed_reason,i.error_code
            FROM knowledge.document_versions v JOIN knowledge.ingestion_jobs i
            ON i.document_version_id=v.id JOIN runtime.jobs j ON j.id=i.runtime_job_id
            ORDER BY v.id"""
        ).fetchall()


@asynccontextmanager
async def scenario(env, real_counter, qdrant_resource, tmp_path, monkeypatch, count, large):
    snapshot = provisioned_e5_snapshot()
    assert snapshot is not None, "Provision pinned E5 weights offline before reliability tests"
    import torch

    torch.set_num_threads(2)
    with connections(env) as (repo, _objects, store, engine):
        sessions = RedisIngestSessionAuthority(env["redis_url"])
        worker_engine = create_async_engine(
            _async_url(env["db"]["app_url"]),
            poolclass=NullPool,
            hide_parameters=True,
            connect_args={"timeout": 3},
        )
        workers = []
        try:
            repo.processing = ProcessingAdmission(
                canonical_intake(env["profile"]), "fixture-key-ref", env["cipher"], sessions
            )
            parser = owner(env, repo, sessions)
            storage = ProcessingStorage(
                parser, ProcessingObjects(store), real_counter, UnicodeGraphemes()
            )
            documents = []
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://fixture"
            ) as client:
                base = UUID((await create(client, env))["id"])
                for number in range(count):
                    marker = f"Zebraquartz{number}"
                    paragraphs = 260 if large and number == 0 else 12 if large else 1
                    data = (
                        "\n\n".join(f"Giới thiệu phần {j}" for j in range(paragraphs))
                        + f"\n\n{marker} policy.\n"
                    ).encode()
                    receipt = await send(
                        client,
                        env,
                        f"/v1/workspaces/{env['w']}/knowledge/bases/{base}/documents",
                        data=data,
                        key=f"reliability-key-{number:08d}",
                        meta={
                            "title": marker,
                            "filename": f"policy-{number}.md",
                            "declared_mime": "text/markdown",
                            "size_bytes": len(data),
                            "checksum_sha256": digest(data),
                        },
                    )
                    assert receipt.status_code == 202, receipt.text
                    version = UUID(receipt.json()["document_version_id"])
                    with psycopg.connect(env["db"]["owner_url"]) as conn:
                        job = conn.execute(
                            "SELECT runtime_job_id FROM knowledge.ingestion_jobs WHERE document_version_id=%s",
                            (version,),
                        ).fetchone()[0]
                    lease = await parser.claim(job, "fixture-parser")
                    assert lease is not None
                    document = analyze_markdown(decode_text(data))
                    artifacts = build_artifacts(
                        await parser.barrier(lease),
                        lease,
                        document,
                        plan_chunks(
                            document, real_counter, UnicodeGraphemes(), ChunkOptions(384, 48)
                        ),
                    )
                    await storage.activate(lease, artifacts.normalized, artifacts.manifest)
                    documents.append((version, job, marker, len(artifacts.chunks)))
            assert not large or documents[0][3] > 256
            model = uuid4()
            with psycopg.connect(env["db"]["owner_url"]) as conn:
                conn.execute(
                    "INSERT INTO catalog.model_configs(tenant_id,workspace_id,id,name,provider,provider_model_id) VALUES(%s,%s,%s,'local-e5','local',%s)",
                    (env["t"], env["w"], model, EMBEDDING_MODEL),
                )
                conn.execute(
                    "INSERT INTO ops.workspace_budgets(tenant_id,workspace_id,budget_limit_usd,period_start,period_end) VALUES(%s,%s,1,now()-interval '1 day',now()+interval '1 day')",
                    (env["t"], env["w"]),
                )
            profile = _profile()
            profile.provider = "local"
            profile.model_id = EMBEDDING_MODEL
            profile.capabilities.supports_embeddings = True
            profile.pricing.cost_per_prompt_token_usd = Decimal(0)
            profile.pricing.cost_per_completion_token_usd = Decimal(0)
            profile.pricing.pricing_version = "local-e5-explicit-zero-v1"
            config = tmp_path / "gateway.json"
            config.write_text(
                json.dumps(
                    {
                        "routes": [
                            {
                                "model_config_id": str(model),
                                "profile": profile.model_dump(mode="json"),
                                "adapter": "e5",
                            }
                        ]
                    }
                )
            )
            resource, url = qdrant_resource
            collection = "reliability_" + uuid4().hex
            monkeypatch.setattr(settings, "knowledge_publication_enabled", True)
            monkeypatch.setattr(settings, "knowledge_retrieval_enabled", True)
            monkeypatch.setattr(settings, "knowledge_qdrant_url", url)
            monkeypatch.setattr(settings, "redis_url", env["redis_url"])
            async with model_gateway_resources(
                RuntimeSettings(
                    environment="test",
                    model_gateway_config_path=str(config),
                    e5_model_snapshot=str(snapshot),
                )
            ) as gateway:
                monkeypatch.setattr(app.state, "knowledge_gateway", gateway, raising=False)
                index_repo = IndexRepository(
                    async_sessionmaker(worker_engine, expire_on_commit=False),
                    tenant_id=env["t"],
                    workspace_id=env["w"],
                    cipher=env["cipher"],
                    sessions=sessions,
                    profile_sha256=digest(canonical_intake(env["profile"])),
                    enabled=True,
                    backend_available=True,
                    index_stage=True,
                )
                for number in range(count):
                    index = QdrantVectorIndex(
                        url=url, collection=collection, timeout_seconds=2 if not large else 10
                    )
                    if number == 0:
                        await asyncio.to_thread(index.ensure_collection)
                    consumer = IndexConsumer(
                        index_repo,
                        ProcessingObjects(store),
                        gateway,
                        index,
                        model_config_id=model,
                        collection=collection,
                    )
                    workers.append(
                        JobWorker(
                            _async_url(env["db"]["app_url"]).replace("+asyncpg", "+psycopg"),
                            str(env["t"]),
                            str(env["w"]),
                            worker_id=f"reliability-{number}",
                            index_processing=consumer,
                        )
                    )
                try:
                    yield workers, documents, base, resource, url, collection, sessions, index_repo
                finally:
                    await asyncio.gather(*(worker.aclose() for worker in workers))
        finally:
            await sessions.aclose()
            await store.aclose()
            await worker_engine.dispose()
            await engine.dispose()


@asynccontextmanager
async def running(workers):
    tasks = [
        asyncio.create_task(worker.run_forever(poll_interval_seconds=0.25)) for worker in workers
    ]
    try:
        yield tasks
    finally:
        for worker in workers:
            worker.stop()
        # Stop polling first; allow any in-progress synchronous queue query
        # to return before disposing engines or dropping the fixture database.
        _, pending = await asyncio.wait(tasks, timeout=20)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def drain(env, tasks, limit=420):
    start = time.monotonic()
    high = 0
    async with asyncio.timeout(limit):
        while True:
            for task in tasks:
                if task.done():
                    task.result()
                    raise AssertionError("Worker exited before queue drained")
            rows = await asyncio.to_thread(queue_state, env)
            high = max(high, sum(row[3] == "leased" for row in rows))
            assert high <= 2, rows
            failed = [row for row in rows if row[1] == "failed" or row[3] == "dead"]
            assert not failed, failed
            if rows and all(row[1] == "ready" and row[3] == "done" for row in rows):
                return round(time.monotonic() - start, 2), high, rows
            await asyncio.sleep(0.25)


async def verify(env, documents, base, url, collection):
    with psycopg.connect(env["db"]["owner_url"]) as conn:
        for version, job, _, chunks in documents:
            assert conn.execute(
                "SELECT count(*) FROM knowledge.chunks WHERE document_version_id=%s", (version,)
            ).fetchone() == (chunks,)
            assert conn.execute(
                "SELECT count(*) FROM knowledge.vector_refs WHERE chunk_id IN (SELECT id FROM knowledge.chunks WHERE document_version_id=%s)",
                (version,),
            ).fetchone() == (chunks,)
            assert conn.execute(
                "SELECT count(*) FROM ops.model_usage WHERE job_id=%s AND run_id IS NULL", (job,)
            ).fetchone() == ((chunks + 31) // 32,)
    async with httpx.AsyncClient(base_url=url, timeout=10, trust_env=False) as qdrant:
        result = await qdrant.post(f"/collections/{collection}/points/count", json={"exact": True})
        result.raise_for_status()
        assert result.json()["result"]["count"] == sum(doc[3] for doc in documents)
    prefix = f"/v1/workspaces/{env['w']}/knowledge"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture", headers=headers(env)
    ) as client:
        search = f"{prefix}/bases/{base}/search"
        empty = await client.post(search, json={"query": documents[0][2]})
        assert empty.status_code == 200 and empty.json()["hits"] == [], empty.text
        for version, _, _, _ in documents:
            path = f"{prefix}/document-versions/{version}"
            preview = await client.get(path + "/preview")
            assert preview.status_code == 200, preview.text
            response = await client.post(
                path + "/publish", json={}, headers={"If-Match": preview.headers["etag"]}
            )
            assert response.status_code == 200, response.text
        for version, _, marker, _ in documents:
            result = await client.post(search, json={"query": marker, "top_k": 20})
            assert result.status_code == 200, result.text
            matching = [
                hit
                for hit in result.json()["hits"]
                if hit["source"]["document_version_id"] == str(version) and marker in hit["snippet"]
            ]
            assert matching, (marker, version)
            hit = matching[0]
            source = await client.get(
                f"{prefix}/document-versions/{version}/source",
                params={"chunk_id": hit["source"]["chunk_id"]},
            )
            assert source.status_code == 200, source.text
            assert source.json()["source"] == hit["source"] and marker in source.json()["text"]


@pytest.mark.parametrize("count", [2, 4, 8])
def test_shared_workspace_backlog(
    processing_env, real_counter, qdrant_resource, tmp_path, monkeypatch, count
):
    env = processing_env

    async def test():
        async with scenario(
            env, real_counter, qdrant_resource, tmp_path, monkeypatch, count, True
        ) as (workers, documents, base, _, url, collection, _, _):
            async with running(workers) as tasks:
                elapsed, high, rows = await drain(env, tasks)
            assert high == 2, high
            assert all(row[4] == 2 for row in rows), rows
            await verify(env, documents, base, url, collection)
            print(
                f"stress jobs={count} chunks={sum(doc[3] for doc in documents)} drain_s={elapsed} peak_leased={high} attempts={[row[4] for row in rows]}"
            )

    asyncio.run(test())


@pytest.mark.parametrize(
    "fault",
    [
        "redis",
        "postgres",
        "postgres_network",
        "e5",
        "qdrant",
        "redis_active",
        "postgres_active",
        "stale_evidence",
    ],
)
def test_dependency_fault_recovery(
    processing_env, real_counter, qdrant_resource, tmp_path, monkeypatch, fault
):
    env = processing_env

    async def test():
        async with scenario(
            env, real_counter, qdrant_resource, tmp_path, monkeypatch, 1, False
        ) as (workers, documents, base, qresource, url, collection, sessions, index_repo):
            before = queue_state(env)
            assert before[0][3:5] == ("queued", 1)
            event = asyncio.Event()
            start = time.monotonic()
            if fault == "redis":
                original = sessions.verify

                async def observe(binding):
                    try:
                        return await original(binding)
                    except SessionAuthorityUnavailable:
                        event.set()
                        raise

                monkeypatch.setattr(sessions, "verify", observe)
                resource = env["redis_resource"]
                verify_owned(resource)
                docker("pause", resource["container_id"])
                async with running(workers) as tasks:
                    try:
                        await asyncio.wait_for(event.wait(), timeout=20)
                        assert queue_state(env)[0][3:5] == ("queued", 1)
                    finally:
                        verify_owned(resource)
                        docker("unpause", resource["container_id"])
                    elapsed, _, rows = await drain(env, tasks, 100)
            elif fault == "postgres":
                original = index_repo.candidates

                async def observe(**kwargs):
                    try:
                        return await original(**kwargs)
                    except SQLAlchemyError:
                        event.set()
                        raise

                monkeypatch.setattr(index_repo, "candidates", observe)
                db = env["db"]
                verify_owned(db)
                name = db["primary_db"]
                with psycopg.connect(db["admin_url"], autocommit=True) as admin:
                    assert admin.execute(
                        "SELECT shobj_description(oid,'pg_database') FROM pg_database WHERE datname=%s",
                        (name,),
                    ).fetchone() == (db["run_id"],)
                    admin.execute(
                        sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(
                            sql.Identifier(name)
                        )
                    )
                    async with running(workers) as tasks:
                        try:
                            await asyncio.wait_for(event.wait(), timeout=20)
                        finally:
                            admin.execute(
                                sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(
                                    sql.Identifier(name)
                                )
                            )
                        elapsed, _, rows = await drain(env, tasks, 100)
            elif fault == "stale_evidence":
                original = index_repo.authorize
                delayed = False

                async def observe(job):
                    nonlocal delayed
                    result = await original(job)
                    if not delayed:
                        delayed = True
                        # Simulate a descheduled worker after a genuine Redis
                        # session read. Preserve the production freshness limit.
                        await asyncio.sleep(2.2)
                    return result

                monkeypatch.setattr(index_repo, "authorize", observe)
                async with running(workers) as tasks:
                    elapsed, _, rows = await drain(env, tasks, 100)
                assert delayed
            elif fault == "postgres_network":
                original = index_repo.candidates

                async def observe(**kwargs):
                    try:
                        return await original(**kwargs)
                    except (SQLAlchemyError, ConnectionError, TimeoutError):
                        event.set()
                        raise

                monkeypatch.setattr(index_repo, "candidates", observe)
                db = env["db"]
                assert not db.get("local_mode"), "Network outage requires owned Docker database"
                verify_owned(db)
                docker("pause", db["container_id"])
                async with running(workers) as tasks:
                    try:
                        await asyncio.wait_for(event.wait(), timeout=20)
                    finally:
                        verify_owned(db)
                        docker("unpause", db["container_id"])
                    elapsed, _, rows = await drain(env, tasks, 100)
            elif fault in {"redis_active", "postgres_active"}:
                original = index_repo.activate
                original_heartbeat = index_repo.heartbeat
                injected = False
                resource = env["redis_resource"]
                db = env["db"]
                name = db["primary_db"]
                with psycopg.connect(db["admin_url"], autocommit=True) as admin:
                    assert admin.execute(
                        "SELECT shobj_description(oid,'pg_database') FROM pg_database WHERE datname=%s",
                        (name,),
                    ).fetchone() == (db["run_id"],)

                    async def activate(*args):
                        nonlocal injected
                        if injected:
                            return await original(*args)
                        state = queue_state(env)[0]
                        assert state[1] == "ingesting" and state[3] == "leased", state
                        injected = True
                        if fault == "redis_active":
                            verify_owned(resource)
                            docker("pause", resource["container_id"])
                        else:
                            verify_owned(db)
                            admin.execute(
                                sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS false").format(
                                    sql.Identifier(name)
                                )
                            )
                        try:
                            return await original(*args)
                        except (SessionAuthorityUnavailable, SQLAlchemyError):
                            event.set()
                            raise
                        finally:
                            if fault == "redis_active":
                                verify_owned(resource)
                                docker("unpause", resource["container_id"])
                            else:
                                admin.execute(
                                    sql.SQL("ALTER DATABASE {} ALLOW_CONNECTIONS true").format(
                                        sql.Identifier(name)
                                    )
                                )

                    async def observe_heartbeat(lease):
                        try:
                            return await original_heartbeat(lease)
                        except (SessionAuthorityUnavailable, SQLAlchemyError):
                            if injected:
                                event.set()
                            raise

                    monkeypatch.setattr(index_repo, "activate", activate)
                    monkeypatch.setattr(index_repo, "heartbeat", observe_heartbeat)
                    async with running(workers) as tasks:
                        elapsed, _, rows = await drain(env, tasks, 120)
                    assert injected and event.is_set()
            elif fault == "e5":
                original = E5EmbeddingModel.embed_passages
                failed = False

                def unavailable(self, texts):
                    nonlocal failed
                    if not failed:
                        failed = True
                        raise EmbeddingUnavailable("fixture inference failure")
                    return original(self, texts)

                monkeypatch.setattr(E5EmbeddingModel, "embed_passages", unavailable)
                async with running(workers) as tasks:
                    elapsed, _, rows = await drain(env, tasks, 100)
                assert failed and rows[0][4] == 3, rows
            else:
                verify_owned(qresource)
                docker("pause", qresource["container_id"])
                async with running(workers) as tasks:
                    try:
                        async with asyncio.timeout(35):
                            while True:
                                for task in tasks:
                                    if task.done():
                                        task.result()
                                        raise AssertionError("Worker exited during Qdrant outage")
                                state = await asyncio.to_thread(queue_state, env)
                                if state[0][3:5] == ("queued", 2):
                                    assert state[0][1] == "ingesting"
                                    break
                                await asyncio.sleep(0.25)
                    finally:
                        verify_owned(qresource)
                        docker("unpause", qresource["container_id"])
                    elapsed, _, rows = await drain(env, tasks, 100)
                assert rows[0][4] == 3, rows
            assert rows[0][4] == (
                2 if fault in {"redis", "postgres", "postgres_network", "stale_evidence"} else 3
            ), rows
            await verify(env, documents, base, url, collection)
            print(
                f"fault={fault} total_s={time.monotonic() - start:.2f} drain_s={elapsed} attempt={rows[0][4]}"
            )

    asyncio.run(test())
