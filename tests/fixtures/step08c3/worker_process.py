"""Trusted test composition for actual main --mode jobs --once and fresh pools."""

import asyncio
import base64
import json
import os
import shutil
import sys
from pathlib import Path
from uuid import UUID

from agent_contracts.knowledge_intake import canonical_intake
from jobs_worker.knowledge.office_consumer import OfficeProcessingConsumer
from jobs_worker.knowledge.office_sandbox import OfficeSandbox
from jobs_worker.knowledge.processing_artifacts import digest
from jobs_worker.knowledge.processing_repository import ProcessingRepository
from jobs_worker.knowledge.processing_storage import ProcessingObjects, ProcessingStorage
from jobs_worker.knowledge.text_adapters import LocalE5Tokenizer, UnicodeGraphemes
from jobs_worker.main import main
from jobs_worker.worker import JobWorker
from platform_common.e5_identity import EMBEDDING_REVISION
from platform_common.ingest_authority import IngestGrantCipher
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.runtime_keys import ScopedRuntimeKeyResolver
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.fixtures.docker_context import docker_context

ROOT = Path(__file__).resolve().parents[3]


def run():
    config = json.load(sys.stdin)
    tenant, workspace = UUID(config["tenant"]), UUID(config["workspace"])
    engine = create_async_engine(config["async_url"], poolclass=NullPool)
    sessions = RedisIngestSessionAuthority(config["redis_url"])
    store = S3SigV4ObjectStore(
        endpoint=config["object_url"],
        access_key="fixture_app",
        secret_key=config["object_secret"],
        bucket="knowledge-fixture",
    )
    keys = ScopedRuntimeKeyResolver(
        {
            (
                "knowledge-processing",
                tenant,
                workspace,
                "knowledge_parse_chunk",
                "fixture-key-ref",
            ): base64.b64decode(config["key"])
        }
    )
    profile = canonical_intake(config["profile"])
    repository = ProcessingRepository(
        async_sessionmaker(engine, expire_on_commit=False),
        tenant_id=tenant,
        workspace_id=workspace,
        cipher=IngestGrantCipher(keys),
        sessions=sessions,
        profile_sha256=digest(profile),
        enabled=True,
        backend_available=True,
        lease_seconds=6,
    )
    sandbox = OfficeSandbox(
        Path(shutil.which("docker")),
        image_id="sha256:" + config["profile"]["image_sha256"],
        context=docker_context(),
        journal_path=Path(config["journal"]),
    )

    class BarrierObjects(ProcessingObjects):
        async def put(self, key, data):
            await super().put(key, data)
            marker = config.get("pause_after_object")
            if marker:

                def mark():
                    with Path(marker).open("w", encoding="utf-8") as stream:
                        stream.write(json.dumps({"key": key, "sha256": digest(data)}))
                        stream.flush()
                        os.fsync(stream.fileno())

                await asyncio.to_thread(mark)
                await asyncio.Future()

    storage = ProcessingStorage(
        repository,
        BarrierObjects(store),
        LocalE5Tokenizer(ROOT / "artifacts/step08c2-assets" / EMBEDDING_REVISION),
        UnicodeGraphemes(),
        office_preparation=sandbox,
    )
    consumer = OfficeProcessingConsumer(
        repository, storage, sandbox, profile_bytes=profile, heartbeat_seconds=1
    )

    class OwnedWorker(JobWorker):
        async def aclose(self):
            try:
                await super().aclose()
            finally:
                await sessions.aclose()
                await store.aclose()
                await engine.dispose()
                keys.close()

    def factory():
        os.environ.update(
            DATABASE_URL=config["sync_url"],
            WORKER_TENANT_ID=str(tenant),
            WORKER_WORKSPACE_ID=str(workspace),
            KNOWLEDGE_TEXT_PROCESSING_ENABLED="false",
            KNOWLEDGE_OFFICE_PROCESSING_ENABLED="true",
            RUN_WORKER_EXECUTION_ENABLED="false",
            KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED="false",
        )
        return OwnedWorker.from_environment(office_processing=consumer)

    main(["--mode", "jobs", "--once"], job_worker_factory=factory)


if __name__ == "__main__":
    run()
