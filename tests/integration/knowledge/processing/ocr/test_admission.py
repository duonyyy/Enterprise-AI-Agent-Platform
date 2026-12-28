"""Actual OCR API composition and unavailable-worker attempt protection."""

import asyncio
from uuid import UUID

import httpx
import pytest
from agent_contracts.knowledge_intake import canonical_intake
from control_api.core.settings import settings
from control_api.modules.knowledge.api import dependencies
from control_api.modules.knowledge.models.processing import ProcessingAdmission
from jobs_worker.worker import JobWorker
from platform_common.ingest_sessions import RedisIngestSessionAuthority

from tests.fixtures.step08c5.pdf_gold import scanned_pdf
from tests.integration.knowledge.intake.test_uploads import app, connections, create, metadata, send
from tests.integration.knowledge.processing.ocr import test_worker as support
from tests.integration.knowledge.processing.ocr.test_pdf_renderer import gold
from tests.integration.knowledge.processing.pdf.test_worker import child_configuration
from tests.integration.knowledge.processing.test_authority_and_persistence import rows

environment = support.environment
minio = support.minio
processing_env = support.processing_env
real_counter = support.real_counter
redis_resource = support.redis_resource
ocr_env = support.ocr_env
pytestmark = pytest.mark.integration


def test_ocr_api_trusted_composition_flag_rollback_and_null_backlog(ocr_env, monkeypatch):
    env = ocr_env
    absent = object()
    previous_config = app.state._state.get("knowledge_pdf_ocr_processing_admission", absent)
    with connections(env) as (repo, _, _store, engine):
        previous = app.dependency_overrides.pop(dependencies.get_repository)
        monkeypatch.setattr(dependencies, "AsyncSessionLocal", repo.factory)
        for name in (
            "knowledge_text_processing_enabled",
            "knowledge_office_processing_enabled",
            "knowledge_pdf_text_processing_enabled",
            "knowledge_pdf_ocr_processing_enabled",
        ):
            monkeypatch.setattr(settings, name, False)

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            try:
                app.state.knowledge_pdf_ocr_processing_admission = ProcessingAdmission(
                    canonical_intake(env["profile"]),
                    "fixture-key-ref",
                    env["cipher"],
                    sessions,
                    (".pdf",),
                )
                _, png = gold("en", "clean")
                data = scanned_pdf(png)
                meta = metadata(data, "fixture.pdf", "application/pdf")
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture"
                ) as client:
                    base = await create(client, env, slug="ocr-flags")
                    path = f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents"
                    legacy = await send(client, env, path, data, meta=meta, key="ocr-legacy-000001")
                    assert legacy.status_code == 202
                    legacy_version = UUID(legacy.json()["document_version_id"])
                    assert rows(env, legacy_version)[9] is None
                    monkeypatch.setattr(settings, "knowledge_pdf_ocr_processing_enabled", True)
                    accepted = await send(
                        client, env, path, data, meta=meta, key="ocr-enabled-00001"
                    )
                    assert accepted.status_code == 202, accepted.text
                    version = UUID(accepted.json()["document_version_id"])
                    grant = rows(env, version)[9:11]
                    assert grant[0] is not None
                    assert (
                        await send(client, env, path, data, meta=meta, key="ocr-legacy-000001")
                    ).json() == legacy.json()
                    assert (
                        rows(env, legacy_version)[9] is None and rows(env, legacy_version)[7] == 0
                    )
                    monkeypatch.setattr(settings, "knowledge_pdf_ocr_processing_enabled", False)
                    assert (
                        await send(client, env, path, data, meta=meta, key="ocr-enabled-00001")
                    ).json() == accepted.json()
                    assert rows(env, version)[9:11] == grant
                    monkeypatch.setattr(settings, "knowledge_pdf_ocr_processing_enabled", True)
                    monkeypatch.setattr(settings, "knowledge_pdf_text_processing_enabled", True)
                    assert (
                        await send(client, env, path, data, meta=meta, key="ocr-conflicting-01")
                    ).status_code == 503
                    monkeypatch.setattr(settings, "knowledge_pdf_text_processing_enabled", False)
                    del app.state.knowledge_pdf_ocr_processing_admission
                    assert (
                        await send(client, env, path, data, meta=meta, key="ocr-missing-00001")
                    ).status_code == 503
            finally:
                if previous_config is absent:
                    app.state._state.pop("knowledge_pdf_ocr_processing_admission", None)
                else:
                    app.state.knowledge_pdf_ocr_processing_admission = previous_config
                app.dependency_overrides[dependencies.get_repository] = previous
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())


@pytest.mark.parametrize("mode", ["handler_missing", "flag_off", "backend_off", "image_missing"])
def test_ocr_unavailable_handler_does_not_consume_attempt(
    ocr_env, real_counter, tmp_path, monkeypatch, mode
):
    env = ocr_env
    _, png = gold("en", "clean")
    with connections(env) as (repo, _, store, engine):

        async def run():
            sessions = RedisIngestSessionAuthority(env["redis_url"])
            consumer = worker = None
            try:
                version, _job, _ = await support.admit(env, repo, sessions, scanned_pdf(png))
                repository, _storage, consumer = support.composed(
                    env,
                    repo,
                    store,
                    sessions,
                    real_counter,
                    (tmp_path / "unavailable.json").resolve(),
                )
                config = child_configuration(env, tmp_path / "unused.json")
                if mode == "handler_missing":
                    worker = JobWorker(config["sync_url"], str(env["t"]), str(env["w"]))
                    assert not await worker.process_ingest_once()
                elif mode == "flag_off":
                    for name, value in {
                        "DATABASE_URL": config["sync_url"],
                        "WORKER_TENANT_ID": str(env["t"]),
                        "WORKER_WORKSPACE_ID": str(env["w"]),
                        "RUN_WORKER_EXECUTION_ENABLED": "false",
                        "KNOWLEDGE_TEXT_PROCESSING_ENABLED": "false",
                        "KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED": "false",
                        "KNOWLEDGE_OFFICE_PROCESSING_ENABLED": "false",
                        "KNOWLEDGE_PDF_OCR_PROCESSING_ENABLED": "false",
                    }.items():
                        monkeypatch.setenv(name, value)
                    worker = JobWorker.from_environment(pdf_ocr_processing=consumer)
                    assert not await worker.process_ingest_once()
                elif mode == "backend_off":
                    repository.backend_available = False
                    assert not await consumer.run_once("worker")
                else:
                    consumer.sandbox.ocr._vietnamese._image_id = "sha256:" + "0" * 64
                    assert not await consumer.run_once("worker")
                assert rows(env, version)[7] == 0 and rows(env, version)[2:4] == (None, None)
            finally:
                if worker:
                    await worker.aclose()
                if consumer:
                    await consumer.aclose()
                await sessions.aclose()
                await engine.dispose()

        asyncio.run(run())
