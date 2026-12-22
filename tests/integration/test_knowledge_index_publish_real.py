"""08-D: real PG/RLS, Redis, MinIO, E5 weights and Qdrant, synthetic documents only."""

import asyncio
import base64
import json
import os
import secrets
import shutil
import sys
import time
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
from agent_contracts.knowledge_intake import canonical_intake
from agent_runtime.knowledge_api import (
    QdrantVectorIndex,
    RuntimeSettings,
    model_gateway_resources,
)
from jobs_worker.knowledge.chunking import ChunkOptions, plan_chunks
from jobs_worker.knowledge.index_consumer import IndexConsumer
from jobs_worker.knowledge.index_repository import IndexRepository
from jobs_worker.knowledge.processing_artifacts import build_artifacts, digest
from jobs_worker.knowledge.processing_storage import ProcessingObjects, ProcessingStorage
from jobs_worker.knowledge.text_adapters import UnicodeGraphemes
from jobs_worker.knowledge.text_core import decode_text
from jobs_worker.worker import JobWorker
from platform_common.e5_identity import EMBEDDING_MODEL
from platform_common.ingest_authority import IngestGrantCipher
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.knowledge_types import RetrievalUnavailable
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from sqlalchemy.exc import OperationalError
from test_postgres_fixture import docker

from tests.integration.e5_snapshot import provisioned_e5_snapshot
from tests.integration.test_knowledge_intake import app, connections, headers, settings
from tests.integration.test_model_budget_ledger_real_postgres import _async_url, _profile
from tests.integration.test_object_vector_durability import owned_service
from tests.integration.test_step08c2_authority_persistence import (
    admitted,
    owner,
)
from tests.integration.test_step08c2_authority_persistence import (
    environment as intake_environment,
)
from tests.integration.test_step08c2_authority_persistence import (
    minio as intake_minio,
)
from tests.integration.test_step08c2_authority_persistence import (
    processing_env as stage_processing_env,
)
from tests.integration.test_step08c2_authority_persistence import (
    real_counter as stage_real_counter,
)
from tests.integration.test_step08c2_authority_persistence import (
    redis_resource as stage_redis_resource,
)

environment = intake_environment
minio = intake_minio
processing_env = stage_processing_env
real_counter = stage_real_counter
redis_resource = stage_redis_resource

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "mode", ["full", "index_only", "revoked", "cli_docx", "cli_pdf_text", "cli_pdf_scan"]
)
def test_default_cli_composes_real_ingest_without_factory_injection(
    processing_env, real_counter, qdrant_resource, tmp_path, mode
):
    snapshot = provisioned_e5_snapshot()
    if snapshot is None:
        pytest.skip("NOT_RUN: provision pinned E5 weights offline")
    from tests.fixtures.docker_context import docker_context

    root = Path(__file__).resolve().parents[2]
    env = processing_env
    if mode == "cli_docx":
        from tests.integration import test_step08c3_office_worker as native_parser

        native_parser.office_env.__wrapped__(env)
    elif mode == "cli_pdf_text":
        from tests.integration import test_step08c4_worker_sql as native_parser

        native_parser.pdf_env.__wrapped__(env)
    elif mode == "cli_pdf_scan":
        from tests.integration import test_step08c6_ocr_worker as native_parser

        native_parser.ocr_env.__wrapped__(env)
    else:
        from tests.integration import test_step08c2_text_worker as parser

        parser.text_env.__wrapped__(env)
    key = secrets.token_bytes(32)
    env["cipher"] = IngestGrantCipher(
        ScopedRuntimeKeyResolver(
            {
                (
                    "knowledge-processing",
                    env["t"],
                    env["w"],
                    "knowledge_parse_chunk",
                    "fixture-key-ref",
                ): key
            }
        )
    )
    with connections(env) as (repo, _objects, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                if mode == "cli_docx":
                    from tests.fixtures.step08c3.office_gold import gold

                    version, job, _ = await native_parser.admit(
                        env, repo, sessions, gold("docx"), "docx"
                    )
                elif mode == "cli_pdf_text":
                    from tests.fixtures.step08c4.pdf_gold import pdf

                    version, job, _ = await native_parser.admit(env, repo, sessions, pdf())
                elif mode == "cli_pdf_scan":
                    from tests.fixtures.step08c5.pdf_gold import scanned_pdf
                    from tests.integration.test_step08c6_pdf_ocr import gold

                    _case, png = gold("vi", "clean")
                    version, job, _ = await native_parser.admit(
                        env, repo, sessions, scanned_pdf(png)
                    )
                else:
                    version, job, _ = await admitted(
                        env, repo, sessions, data="Quy trình nghỉ phép cho CLI thật.\n".encode()
                    )
                if mode == "index_only":
                    _repository, _storage, consumer = parser.composed(
                        env, repo, store, sessions, real_counter, tmp_path / "prior-parse.json"
                    )
                    try:
                        assert await consumer.run_once("prior-parse")
                    finally:
                        await consumer.aclose()
                model = uuid4()
                with psycopg.connect(env["db"]["owner_url"]) as conn:
                    conn.execute(
                        "INSERT INTO catalog.model_configs(tenant_id,workspace_id,id,name,provider,provider_model_id) VALUES(%s,%s,%s,'cli-e5','local',%s)",
                        (env["t"], env["w"], model, EMBEDDING_MODEL),
                    )
                    conn.execute(
                        "INSERT INTO ops.workspace_budgets(tenant_id,workspace_id,budget_limit_usd,period_start,period_end) VALUES(%s,%s,1,now()-interval '1 day',now()+interval '1 day')",
                        (env["t"], env["w"]),
                    )
                    if mode == "revoked":
                        conn.execute(
                            "DELETE FROM knowledge.base_grants WHERE tenant_id=%s AND workspace_id=%s AND permission='write'",
                            (env["t"], env["w"]),
                        )
                profile = _profile()
                profile.provider, profile.model_id = "local", EMBEDDING_MODEL
                profile.capabilities.supports_embeddings = True
                profile.pricing.cost_per_prompt_token_usd = Decimal(0)
                profile.pricing.cost_per_completion_token_usd = Decimal(0)
                profile.pricing.pricing_version = "local-e5-explicit-zero-v1"
                gateway_file = tmp_path / "gateway.json"
                gateway_file.write_text(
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
                    ),
                    encoding="utf-8",
                )
                profile_file = tmp_path / "profile.json"
                profile_file.write_bytes(canonical_intake(env["profile"]))
                journal = tmp_path / "cli-journal"
                journal.mkdir()
                collection = "cli_" + uuid4().hex
                qresource, _ = qdrant_resource
                ports = json.loads(
                    docker(
                        "inspect",
                        "--format",
                        "{{json .NetworkSettings.Ports}}",
                        qresource["container_id"],
                    )
                )
                url = "http://127.0.0.1:" + ports["6333/tcp"][0]["HostPort"]
                with QdrantVectorIndex(url=url, collection=collection) as index:
                    await asyncio.to_thread(index.ensure_collection)  # Fixture provisioning only.
                config_file = tmp_path / "worker.json"
                config_file.write_text(
                    json.dumps(
                        {
                            "schema_version": "1.0",
                            "profile_path": str(profile_file),
                            "profile_sha256": digest(profile_file.read_bytes()),
                            "grant_key_env": {"fixture-key-ref": "KNOWLEDGE_INGEST_KEY_FIXTURE"},
                            "model_config_id": str(model),
                            "collection": collection,
                            "docker_executable": shutil.which("docker"),
                            "docker_context": docker_context(),
                            "journal_directory": str(journal),
                            "ocr_config_path": str(
                                root / "infra/knowledge-ocr/qualified-resources.json"
                            )
                            if mode == "cli_pdf_scan"
                            else None,
                        }
                    ),
                    encoding="utf-8",
                )
                _resource, s3_url, s3_secret = env["minio"]
                child_env = {
                    **os.environ,
                    "DATABASE_URL": _async_url(env["db"]["app_url"]).replace(
                        "+asyncpg", "+psycopg"
                    ),
                    "WORKER_TENANT_ID": str(env["t"]),
                    "WORKER_WORKSPACE_ID": str(env["w"]),
                    "REDIS_URL": env["redis_url"],
                    "S3_ENDPOINT": s3_url,
                    "S3_ACCESS_KEY": "fixture_app",
                    "S3_SECRET_KEY": s3_secret,
                    "S3_BUCKET": "knowledge-fixture",
                    "MODEL_GATEWAY_CONFIG_PATH": str(gateway_file),
                    "E5_MODEL_SNAPSHOT": str(snapshot),
                    "KNOWLEDGE_WORKER_CONFIG_PATH": str(config_file),
                    "KNOWLEDGE_INGEST_KEY_FIXTURE": base64.b64encode(key).decode(),
                    "KNOWLEDGE_QDRANT_URL": url,
                    "KNOWLEDGE_QDRANT_API_KEY": "",
                    "KNOWLEDGE_TEXT_PROCESSING_ENABLED": "true"
                    if mode in {"full", "revoked"}
                    else "false",
                    "KNOWLEDGE_OFFICE_PROCESSING_ENABLED": "true"
                    if mode == "cli_docx"
                    else "false",
                    "KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED": "true"
                    if mode == "cli_pdf_text"
                    else "false",
                    "KNOWLEDGE_PDF_OCR_PROCESSING_ENABLED": "true"
                    if mode == "cli_pdf_scan"
                    else "false",
                    "KNOWLEDGE_INDEX_PROCESSING_ENABLED": "true",
                    "RUN_WORKER_EXECUTION_ENABLED": "false",
                    "INVITATIONS_ENABLED": "false",
                    "HF_HUB_OFFLINE": "1",
                    "TRANSFORMERS_OFFLINE": "1",
                    "OMP_NUM_THREADS": "2",
                    "MKL_NUM_THREADS": "2",
                }
                child_env["PYTHONPATH"] = os.pathsep.join(
                    str(root / path)
                    for path in (
                        ".",
                        "apps/jobs-worker/src",
                        "apps/agent-runtime/src",
                        "libs/python/platform-common/src",
                        "libs/python/agent-contracts/src",
                    )
                )

                async def launch():
                    child = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-u",
                        "-m",
                        "jobs_worker.main",
                        "--mode",
                        "jobs",
                        "--once",
                        cwd=root,
                        env=child_env,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    try:
                        async with asyncio.timeout(180):
                            stdout, stderr = await child.communicate()
                        assert child.returncode == 0, (stdout, stderr)
                    finally:
                        if child.returncode is None:
                            child.kill()
                            await child.wait()

                await launch()
                with psycopg.connect(env["db"]["owner_url"]) as conn:
                    state = conn.execute(
                        "SELECT v.status,i.status,j.status FROM knowledge.document_versions v JOIN knowledge.ingestion_jobs i ON i.id=v.initial_ingestion_job_id JOIN runtime.jobs j ON j.id=i.runtime_job_id WHERE v.id=%s",
                        (version,),
                    ).fetchone()
                    usage = conn.execute(
                        "SELECT run_id,input_tokens FROM ops.model_usage WHERE job_id=%s", (job,)
                    ).fetchall()
                    if mode == "revoked":
                        assert state == ("failed", "failed", "dead") and not usage
                        assert (
                            conn.execute(
                                "SELECT count(*) FROM knowledge.vector_refs r JOIN knowledge.chunks c ON c.id=r.chunk_id WHERE c.document_version_id=%s",
                                (version,),
                            ).fetchone()[0]
                            == 0
                        )
                        return
                    assert state == ("ready", "succeeded", "done")
                    assert len(usage) == 1 and usage[0][0] is None and usage[0][1] > 0
                    assert conn.execute(
                        "SELECT index_proof IS NOT NULL FROM knowledge.document_versions WHERE id=%s",
                        (version,),
                    ).fetchone()[0]
                    text = "".join(
                        row[0]
                        for row in conn.execute(
                            "SELECT content FROM knowledge.chunks WHERE document_version_id=%s ORDER BY ordinal",
                            (version,),
                        ).fetchall()
                    )
                    marker = {
                        "cli_docx": "Tiếng Việt",
                        "cli_pdf_text": "Alpha page 1",
                        "cli_pdf_scan": "HOLD-2026-018",
                    }.get(mode, "CLI thật")
                    assert marker in text
                if mode.startswith("cli_"):
                    return
                await launch()  # A fresh default process must not recompute a finished job.
                with psycopg.connect(env["db"]["owner_url"]) as conn:
                    assert (
                        conn.execute(
                            "SELECT count(*) FROM ops.model_usage WHERE job_id=%s", (job,)
                        ).fetchone()[0]
                        == 1
                    )
                    assert (
                        conn.execute(
                            "SELECT status FROM knowledge.document_versions WHERE id=%s", (version,)
                        ).fetchone()[0]
                        == "ready"
                    )
            finally:
                await sessions.aclose()
                await store.aclose()
                await engine.dispose()

        asyncio.run(scenario())


@pytest.fixture(scope="module")
def qdrant_resource():
    with owned_service("qdrant/qdrant:v1.9.0", 6333, "/qdrant/storage") as resource:
        ports = json.loads(
            docker(
                "inspect", "--format", "{{json .NetworkSettings.Ports}}", resource["container_id"]
            )
        )
        url = "http://127.0.0.1:" + ports["6333/tcp"][0]["HostPort"]
        deadline = time.monotonic() + 20
        while True:
            try:
                response = httpx.get(url + "/readyz", timeout=1, trust_env=False)
                response.raise_for_status()
                break
            except httpx.HTTPError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
        yield resource, url


@pytest.mark.parametrize(
    "case",
    [
        "happy",
        "markdown",
        "docx",
        "pptx",
        "pdf_text",
        "pdf_scan",
        "audit_failure",
        "outbox_failure",
        "disabled_model",
        "revoked_before_index",
        "missing_point",
        "missing_original",
        "missing_manifest",
        "missing_normalized",
        "missing_index_artifact",
        "wrong_hash",
        "wrong_vector",
        "extra_point",
        "revoke",
        "deleted",
        "publish_race",
        "sql_crash",
        "commit_ack_loss",
        "new_version",
        "lost_write_ack",
        "restart",
        "db_guards",
        "two_workers",
        "cross_scope",
        "revoke_during_index",
        "stale_index_worker",
        "revoke_during_publish",
        "delete_during_publish",
    ],
)
def test_real_c_handoff_to_index_review_and_publish(
    processing_env, real_counter, qdrant_resource, tmp_path, monkeypatch, case
):
    snapshot = provisioned_e5_snapshot()
    if snapshot is None:
        pytest.skip("NOT_RUN: provision pinned E5 weights offline")
    import torch

    torch.set_num_threads(2)
    env = processing_env
    with connections(env) as (repo, _objects, store, engine):

        async def scenario():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            worker = None
            try:
                if case in {"docx", "pptx", "pdf_text", "pdf_scan"}:
                    if case in {"docx", "pptx"}:
                        from tests.fixtures.step08c3.office_gold import gold
                        from tests.integration import test_step08c3_office_worker as parser

                        parser.office_env.__wrapped__(env)
                        version, job, _receipt = await parser.admit(
                            env, repo, sessions, gold(case), case
                        )
                        parse, storage, parse_consumer = parser.composed(
                            env,
                            repo,
                            store,
                            sessions,
                            real_counter,
                            tmp_path / "parse-native-journal.json",
                        )
                        expected_marker = "Tiếng Việt"
                    elif case == "pdf_text":
                        from tests.fixtures.step08c4.pdf_gold import pdf
                        from tests.integration import test_step08c4_worker_sql as parser

                        parser.pdf_env.__wrapped__(env)
                        version, job, _receipt = await parser.admit(env, repo, sessions, pdf())
                        import shutil
                        from pathlib import Path

                        from jobs_worker.knowledge.pdf_sandbox import PdfSandbox

                        from tests.fixtures.docker_context import docker_context

                        sandbox = PdfSandbox(
                            Path(shutil.which("docker")),
                            image_id=env["pdf_image"],
                            context=docker_context(),
                            journal_path=tmp_path / "parse-native-journal.json",
                        )
                        parse, storage, parse_consumer = parser.composed(
                            env, repo, store, sessions, real_counter, sandbox=sandbox
                        )
                        expected_marker = "Alpha page 1"
                    else:
                        from tests.fixtures.step08c5.pdf_gold import scanned_pdf
                        from tests.integration import test_step08c6_ocr_worker as parser
                        from tests.integration.test_step08c6_pdf_ocr import gold

                        parser.ocr_env.__wrapped__(env)
                        _case, png = gold("vi", "clean")
                        version, job, _receipt = await parser.admit(
                            env, repo, sessions, scanned_pdf(png)
                        )
                        parse, storage, parse_consumer = parser.composed(
                            env,
                            repo,
                            store,
                            sessions,
                            real_counter,
                            tmp_path / "parse-native-journal.json",
                        )
                        expected_marker = "HOLD-2026-018"
                    try:
                        assert await parse_consumer.run_once("parse-format-owner")
                    finally:
                        await parse_consumer.aclose()
                    with psycopg.connect(env["db"]["owner_url"]) as conn:
                        source_rows = conn.execute(
                            "SELECT content FROM knowledge.chunks WHERE document_version_id=%s ORDER BY ordinal",
                            (version,),
                        ).fetchall()
                        assert source_rows, "Native parser did not activate chunks"
                        expected_preview = source_rows[0][0]
                    # OCR can legitimately produce one chunk per source block.
                    # Verify the independent marker across the full source set, then
                    # compare the first returned preview chunk separately below.
                    assert expected_marker in "".join(row[0] for row in source_rows)
                else:
                    version, job, data = await admitted(
                        env,
                        repo,
                        sessions,
                        data=(
                            "# Nghỉ phép\n\nGửi đơn cho quản lý.\n"
                            if case == "markdown"
                            else "Quy định nghỉ phép: gửi đơn cho quản lý.\n"
                        ).encode(),
                        markdown=case == "markdown",
                    )
                    parse = owner(env, repo, sessions)
                    storage = ProcessingStorage(
                        parse, ProcessingObjects(store), real_counter, UnicodeGraphemes()
                    )
                    lease = await parse.claim(job, "parse-owner")
                    assert lease is not None
                    document = decode_text(data)
                    if case == "markdown":
                        from jobs_worker.knowledge.markdown_adapter import analyze_markdown

                        document = analyze_markdown(document)
                    artifacts = build_artifacts(
                        await parse.barrier(lease),
                        lease,
                        document,
                        plan_chunks(
                            document, real_counter, UnicodeGraphemes(), ChunkOptions(384, 48)
                        ),
                    )
                    await storage.activate(lease, artifacts.normalized, artifacts.manifest)
                    assert await parse.claim(job, "cannot-repeat-C") is None
                    expected_preview = artifacts.chunks[0].content
                model_id = uuid4()
                with psycopg.connect(env["db"]["owner_url"]) as conn:
                    conn.execute(
                        "INSERT INTO catalog.model_configs(tenant_id,workspace_id,id,name,provider,provider_model_id) VALUES(%s,%s,%s,'local-e5','local',%s)",
                        (env["t"], env["w"], model_id, EMBEDDING_MODEL),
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
                                    "model_config_id": str(model_id),
                                    "profile": profile.model_dump(mode="json"),
                                    "adapter": "e5",
                                }
                            ]
                        }
                    )
                )
                qresource, _ = qdrant_resource
                qports = json.loads(
                    docker(
                        "inspect",
                        "--format",
                        "{{json .NetworkSettings.Ports}}",
                        qresource["container_id"],
                    )
                )
                url = "http://127.0.0.1:" + qports["6333/tcp"][0]["HostPort"]
                collection = "index_test_" + uuid4().hex
                monkeypatch.setattr(settings, "knowledge_publication_enabled", True)
                monkeypatch.setattr(settings, "knowledge_qdrant_url", url)
                monkeypatch.setattr(settings, "redis_url", env["redis_url"])
                monkeypatch.setenv("KNOWLEDGE_INDEX_PROCESSING_ENABLED", "true")
                monkeypatch.setenv(
                    "DATABASE_URL", _async_url(env["db"]["app_url"]).replace("+asyncpg", "+psycopg")
                )
                monkeypatch.setenv("WORKER_TENANT_ID", str(env["t"]))
                monkeypatch.setenv("WORKER_WORKSPACE_ID", str(env["w"]))
                async with model_gateway_resources(
                    RuntimeSettings(
                        environment="test",
                        model_gateway_config_path=str(config),
                        e5_model_snapshot=str(snapshot),
                    )
                ) as gateway:

                    class FaultIndex(QdrantVectorIndex):
                        failed = False
                        write_count = 0

                        def upsert_verified(self, chunk, vector):
                            self.write_count += 1
                            result = super().upsert_verified(chunk, vector)
                            if case == "lost_write_ack" and not self.failed:
                                self.failed = True
                                raise RetrievalUnavailable("qdrant_request_unconfirmed")
                            if case == "stale_index_worker":
                                with psycopg.connect(env["db"]["owner_url"]) as conn:
                                    conn.execute(
                                        "UPDATE runtime.jobs SET lease_token=gen_random_uuid() WHERE id=%s",
                                        (job,),
                                    )
                            if case == "revoke_during_index":
                                with psycopg.connect(env["db"]["owner_url"]) as conn:
                                    conn.execute(
                                        "DELETE FROM knowledge.base_grants WHERE tenant_id=%s AND workspace_id=%s AND permission='write'",
                                        (env["t"], env["w"]),
                                    )
                            return result

                    index = FaultIndex(url=url, collection=collection)
                    await asyncio.to_thread(index.ensure_collection)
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
                        model_config_id=model_id,
                        collection=collection,
                    )
                    worker = JobWorker.from_environment(index_processing=consumer)
                    if case in {"audit_failure", "outbox_failure"}:
                        from psycopg import sql

                        schema, table = {
                            "audit_failure": ("governance", "audit_events"),
                            "outbox_failure": ("integration", "outbox_events"),
                        }[case]
                        with psycopg.connect(env["db"]["owner_url"]) as conn:
                            conn.execute(
                                "CREATE FUNCTION public.reject_fixture_index_write() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'Injected fixture index write failure'; END $$"
                            )
                            conn.execute(
                                sql.SQL(
                                    "CREATE TRIGGER reject_fixture_index_write BEFORE INSERT ON {} FOR EACH ROW EXECUTE FUNCTION public.reject_fixture_index_write()"
                                ).format(sql.Identifier(schema, table))
                            )
                    if case == "revoked_before_index":
                        with psycopg.connect(env["db"]["owner_url"]) as conn:
                            conn.execute(
                                "DELETE FROM knowledge.base_grants WHERE tenant_id=%s AND workspace_id=%s AND permission='write'",
                                (env["t"], env["w"]),
                            )
                        assert not await worker.process_ingest_once()
                        with psycopg.connect(env["db"]["owner_url"]) as conn:
                            assert (
                                conn.execute(
                                    "SELECT status FROM knowledge.document_versions WHERE id=%s",
                                    (version,),
                                ).fetchone()[0]
                                == "failed"
                            )
                            assert (
                                conn.execute(
                                    "SELECT count(*) FROM ops.model_usage WHERE job_id=%s", (job,)
                                ).fetchone()[0]
                                == 0
                            )
                        return

                    if case in {"sql_crash", "commit_ack_loss"}:
                        activate = index_repo.activate
                        failed = False

                        async def crash_once(*args):
                            nonlocal failed
                            if not failed:
                                failed = True
                                if case == "commit_ack_loss":
                                    await activate(*args)
                                raise OperationalError(
                                    "synthetic pre-activation DB fault",
                                    None,
                                    RuntimeError("fixture"),
                                )
                            await activate(*args)

                        monkeypatch.setattr(index_repo, "activate", crash_once)
                    if case == "two_workers":
                        rival = IndexConsumer(
                            index_repo,
                            ProcessingObjects(store),
                            gateway,
                            index,
                            model_config_id=model_id,
                            collection=collection,
                        )
                        outcomes = await asyncio.gather(
                            worker.process_ingest_once(), rival.run_once("rival-index-worker")
                        )
                        assert sorted(outcomes) == [False, True], outcomes
                    else:
                        assert await worker.process_ingest_once()
                    if case in {"sql_crash", "lost_write_ack", "audit_failure", "outbox_failure"}:
                        with psycopg.connect(env["db"]["owner_url"]) as conn:
                            assert (
                                conn.execute(
                                    "SELECT status FROM knowledge.document_versions WHERE id=%s",
                                    (version,),
                                ).fetchone()[0]
                                == "ingesting"
                            )
                            conn.execute(
                                "UPDATE runtime.jobs SET leased_until=CASE WHEN status='leased' THEN clock_timestamp()-interval '1 second' ELSE NULL END,available_at=clock_timestamp() WHERE id=%s",
                                (job,),
                            )
                        if case in {"audit_failure", "outbox_failure"}:
                            from psycopg import sql

                            with psycopg.connect(env["db"]["owner_url"]) as conn:
                                assert (
                                    conn.execute(
                                        "SELECT count(*) FROM knowledge.vector_refs WHERE chunk_id IN (SELECT id FROM knowledge.chunks WHERE document_version_id=%s)",
                                        (version,),
                                    ).fetchone()[0]
                                    == 0
                                )
                                conn.execute(
                                    sql.SQL("DROP TRIGGER reject_fixture_index_write ON {}").format(
                                        sql.Identifier(schema, table)
                                    )
                                )
                                conn.execute("DROP FUNCTION public.reject_fixture_index_write()")
                        assert await worker.process_ingest_once()
                    with psycopg.connect(env["db"]["owner_url"]) as conn:
                        actual = conn.execute(
                            "SELECT status,index_verified_sha256 FROM knowledge.document_versions WHERE id=%s",
                            (version,),
                        ).fetchone()
                        if case == "stale_index_worker":
                            assert actual[0] == "ingesting", actual
                            assert (
                                conn.execute(
                                    "SELECT count(*) FROM knowledge.vector_refs WHERE chunk_id IN (SELECT id FROM knowledge.chunks WHERE document_version_id=%s)",
                                    (version,),
                                ).fetchone()[0]
                                == 0
                            )
                            return
                        if case == "revoke_during_index":
                            assert actual[0] == "failed", actual
                            assert (
                                conn.execute(
                                    "SELECT error_code FROM knowledge.ingestion_jobs WHERE runtime_job_id=%s",
                                    (job,),
                                ).fetchone()[0]
                                == "authority_denied"
                            )
                            return
                        assert actual[0] == "ready", actual
                        usage = conn.execute(
                            "SELECT run_id,job_id,count(*) FROM ops.model_usage WHERE job_id=%s GROUP BY run_id,job_id",
                            (job,),
                        ).fetchone()
                        assert usage == (None, job, 1)
                    if case == "lost_write_ack":
                        assert index.write_count == 1
                    assert not await worker.process_ingest_once()
                    if case == "restart":
                        resource, _ = qdrant_resource
                        docker("restart", resource["container_id"])
                        ports = json.loads(
                            docker(
                                "inspect",
                                "--format",
                                "{{json .NetworkSettings.Ports}}",
                                resource["container_id"],
                            )
                        )
                        url = "http://127.0.0.1:" + ports["6333/tcp"][0]["HostPort"]
                        monkeypatch.setattr(settings, "knowledge_qdrant_url", url)
                        for _ in range(100):
                            try:
                                r = await asyncio.to_thread(
                                    httpx.get, url + "/readyz", timeout=1, trust_env=False
                                )
                                r.raise_for_status()
                                break
                            except httpx.HTTPError:
                                await asyncio.sleep(0.1)
                        else:
                            raise AssertionError("Owned Qdrant did not restart")
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url="http://test"
                    ) as client:
                        base = f"/v1/workspaces/{env['w']}/knowledge/document-versions/{version}"
                        preview = await client.get(base + "/preview", headers=headers(env))
                        assert preview.status_code == 200, preview.text
                        assert preview.json()["chunks"][0]["text"] == expected_preview
                        if case == "happy":
                            with psycopg.connect(env["db"]["owner_url"]) as conn:
                                conn.execute(
                                    "INSERT INTO knowledge.base_grants(tenant_id,workspace_id,base_id,principal_kind,principal_key,permission) SELECT tenant_id,workspace_id,base_id,'user',%s,'write' FROM knowledge.document_versions WHERE id=%s",
                                    (str(env["users"]["writer"]), version),
                                )
                            hidden = await client.get(
                                base + "/preview", headers=headers(env, "writer")
                            )
                            assert hidden.status_code == 403, hidden.text
                        denied = await client.post(
                            base + "/publish",
                            json={},
                            headers={**headers(env, "writer"), "If-Match": preview.headers["etag"]},
                        )
                        assert denied.status_code in (403, 404), denied.text
                        if case in {"missing_point", "wrong_hash", "wrong_vector", "extra_point"}:
                            points = await asyncio.to_thread(
                                httpx.post,
                                f"{url}/collections/{collection}/points/scroll",
                                json={"with_vector": True, "with_payload": True, "limit": 100},
                                timeout=10,
                                trust_env=False,
                            )
                            points.raise_for_status()
                            point = points.json()["result"]["points"][0]
                            if case == "missing_point":
                                r = await asyncio.to_thread(
                                    httpx.post,
                                    f"{url}/collections/{collection}/points/delete?wait=true",
                                    json={"points": [point["id"]]},
                                    timeout=10,
                                    trust_env=False,
                                )
                            else:
                                if case == "wrong_hash":
                                    point["payload"]["content_hash"] = "f" * 64
                                if case == "wrong_vector":
                                    point["vector"] = [-v for v in point["vector"]]
                                if case == "extra_point":
                                    point["id"] = str(uuid4())
                                r = await asyncio.to_thread(
                                    httpx.put,
                                    f"{url}/collections/{collection}/points?wait=true",
                                    json={"points": [point]},
                                    timeout=10,
                                    trust_env=False,
                                )
                            r.raise_for_status()
                        if case == "disabled_model":
                            with psycopg.connect(env["db"]["owner_url"]) as conn:
                                conn.execute(
                                    "UPDATE catalog.model_configs SET status='disabled' WHERE id=%s",
                                    (model_id,),
                                )
                        if case in {"revoke", "deleted"}:
                            with psycopg.connect(env["db"]["owner_url"]) as conn:
                                if case == "revoke":
                                    conn.execute(
                                        "DELETE FROM knowledge.base_grants WHERE tenant_id=%s AND workspace_id=%s AND permission='manage'",
                                        (env["t"], env["w"]),
                                    )
                                else:
                                    conn.execute(
                                        "UPDATE knowledge.documents SET deleted_at=clock_timestamp(),deletion_epoch=deletion_epoch+1 WHERE id=(SELECT document_id FROM knowledge.document_versions WHERE id=%s)",
                                        (version,),
                                    )
                        if case == "cross_scope":
                            response = await client.post(
                                base.replace(str(env["w"]), str(env["other_w"])) + "/publish",
                                json={},
                                headers={**headers(env), "If-Match": preview.headers["etag"]},
                            )
                            assert response.status_code in (403, 404), response.text
                        if case == "db_guards":
                            statements = [
                                (
                                    "UPDATE knowledge.document_versions SET status='ingesting' WHERE id=%s",
                                    (version,),
                                ),
                                (
                                    "UPDATE knowledge.document_versions SET index_verified_sha256=%s WHERE id=%s",
                                    ("a" * 64, version),
                                ),
                                (
                                    "DELETE FROM knowledge.vector_refs WHERE chunk_id IN (SELECT id FROM knowledge.chunks WHERE document_version_id=%s)",
                                    (version,),
                                ),
                            ]
                            for sql, args in statements:
                                with pytest.raises(psycopg.errors.CheckViolation):  # noqa: SIM117 - exception covers connection commit too
                                    with psycopg.connect(env["db"]["app_url"]) as conn:
                                        conn.execute(
                                            "SELECT set_config('app.tenant_id',%s,true),set_config('app.workspace_id',%s,true)",
                                            (str(env["t"]), str(env["w"])),
                                        )
                                        conn.execute(sql, args)
                        if case in {"revoke_during_publish", "delete_during_publish"}:
                            from control_api.modules.knowledge.repositories.index_verifier import (
                                PublicationIndexVerifier,
                            )

                            verify = PublicationIndexVerifier.verify

                            async def mutate_after_verification(self, artifact, chunks):
                                await verify(self, artifact, chunks)
                                with psycopg.connect(env["db"]["owner_url"]) as conn:
                                    if case == "revoke_during_publish":
                                        conn.execute(
                                            "DELETE FROM knowledge.base_grants WHERE tenant_id=%s AND workspace_id=%s AND permission='manage'",
                                            (env["t"], env["w"]),
                                        )
                                    else:
                                        conn.execute(
                                            "UPDATE knowledge.documents SET deleted_at=clock_timestamp(),deletion_epoch=deletion_epoch+1 WHERE id=(SELECT document_id FROM knowledge.document_versions WHERE id=%s)",
                                            (version,),
                                        )

                            monkeypatch.setattr(
                                PublicationIndexVerifier, "verify", mutate_after_verification
                            )
                        if case == "publish_race":
                            outcomes = await asyncio.gather(
                                *[
                                    client.post(
                                        base + "/publish",
                                        json={},
                                        headers={
                                            **headers(env),
                                            "If-Match": preview.headers["etag"],
                                        },
                                    )
                                    for _ in range(2)
                                ]
                            )
                            assert sorted(r.status_code for r in outcomes) == [200, 412], [
                                (r.status_code, r.text) for r in outcomes
                            ]
                            return
                        if case in {
                            "missing_original",
                            "missing_manifest",
                            "missing_normalized",
                            "missing_index_artifact",
                        }:
                            with psycopg.connect(env["db"]["owner_url"]) as conn:
                                refs = conn.execute(
                                    "SELECT object_key,parse_manifest_ref,normalized_ref,index_artifact_ref FROM knowledge.document_versions WHERE id=%s",
                                    (version,),
                                ).fetchone()
                            position = {
                                "missing_original": 0,
                                "missing_manifest": 1,
                                "missing_normalized": 2,
                                "missing_index_artifact": 3,
                            }[case]
                            assert await store.delete_object(
                                bucket=store.default_bucket, key=refs[position]
                            )
                        published = await client.post(
                            base + "/publish",
                            json={},
                            headers={**headers(env), "If-Match": preview.headers["etag"]},
                        )
                        if case in {
                            "missing_point",
                            "missing_original",
                            "missing_manifest",
                            "missing_normalized",
                            "missing_index_artifact",
                            "wrong_hash",
                            "wrong_vector",
                            "extra_point",
                            "revoke",
                            "deleted",
                            "revoke_during_publish",
                            "delete_during_publish",
                            "disabled_model",
                        }:
                            expected = {
                                "revoke": 403,
                                "deleted": 404,
                                "revoke_during_publish": 403,
                                "delete_during_publish": 404,
                                "disabled_model": 409,
                                "missing_original": 409,
                                "missing_manifest": 409,
                                "missing_normalized": 409,
                                "missing_index_artifact": 409,
                            }.get(case, 503)
                            assert published.status_code == expected, published.text
                            with psycopg.connect(env["db"]["owner_url"]) as conn:
                                assert (
                                    conn.execute(
                                        "SELECT status FROM knowledge.document_versions WHERE id=%s",
                                        (version,),
                                    ).fetchone()[0]
                                    == "ready"
                                )
                            return
                        assert published.status_code == 200, published.text
                        stale = await client.post(
                            base + "/publish",
                            json={},
                            headers={**headers(env), "If-Match": preview.headers["etag"]},
                        )
                        assert stale.status_code == 412, stale.text
                    if case == "new_version":
                        from uuid import UUID

                        from tests.integration.test_knowledge_intake import send

                        with psycopg.connect(env["db"]["owner_url"]) as conn:
                            document_id = conn.execute(
                                "SELECT document_id FROM knowledge.document_versions WHERE id=%s",
                                (version,),
                            ).fetchone()[0]
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app), base_url="http://test"
                        ) as client:
                            response = await send(
                                client,
                                env,
                                f"/v1/workspaces/{env['w']}/knowledge/documents/{document_id}/versions",
                                data=b"New published policy.\n",
                                key="second-version-key-00001",
                            )
                            assert response.status_code == 202, response.text
                            second = UUID(response.json()["document_version_id"])
                            with psycopg.connect(env["db"]["owner_url"]) as conn:
                                second_job = conn.execute(
                                    "SELECT runtime_job_id FROM knowledge.ingestion_jobs WHERE document_version_id=%s",
                                    (second,),
                                ).fetchone()[0]
                            second_lease = await parse.claim(second_job, "parse-second")
                            assert second_lease is not None
                            second_doc = decode_text(b"New published policy.\n")
                            second_artifacts = build_artifacts(
                                await parse.barrier(second_lease),
                                second_lease,
                                second_doc,
                                plan_chunks(
                                    second_doc,
                                    real_counter,
                                    UnicodeGraphemes(),
                                    ChunkOptions(384, 48),
                                ),
                            )
                            await storage.activate(
                                second_lease, second_artifacts.normalized, second_artifacts.manifest
                            )
                            assert await worker.process_ingest_once()
                            second_path = (
                                f"/v1/workspaces/{env['w']}/knowledge/document-versions/{second}"
                            )
                            review = await client.get(
                                second_path + "/preview", headers=headers(env)
                            )
                            assert review.status_code == 200, review.text
                            publish = await client.post(
                                second_path + "/publish",
                                json={},
                                headers={**headers(env), "If-Match": review.headers["etag"]},
                            )
                            assert publish.status_code == 200, publish.text
                        with psycopg.connect(env["db"]["owner_url"]) as conn:
                            states = conn.execute(
                                "SELECT id,status,index_verified_sha256 FROM knowledge.document_versions WHERE document_id=%s ORDER BY version",
                                (document_id,),
                            ).fetchall()
                            assert [(r[0], r[1]) for r in states] == [
                                (version, "superseded"),
                                (second, "published"),
                            ], states
                            assert all(r[2] for r in states)
                        return
                    with psycopg.connect(env["db"]["owner_url"]) as conn:
                        assert (
                            conn.execute(
                                "SELECT status FROM knowledge.document_versions WHERE id=%s",
                                (version,),
                            ).fetchone()[0]
                            == "published"
                        )
                        assert (
                            conn.execute(
                                "SELECT count(*) FROM runtime.runs WHERE tenant_id=%s AND workspace_id=%s",
                                (env["t"], env["w"]),
                            ).fetchone()[0]
                            == 0
                        )
            finally:
                if worker is not None:
                    await worker.aclose()
                await sessions.aclose()
                await store.aclose()
                await engine.dispose()

        asyncio.run(scenario())
