"""Synthetic execution-host composition for the real --mode jobs --once entry.

Only test process stdin supplies fixture credentials; never log/store them.
This harness is not a new production secret backend or a parser replacement.
"""

import base64
import json
import shutil
import sys
from pathlib import Path
from uuid import UUID

from agent_contracts.knowledge_intake import canonical_intake
from jobs_worker.knowledge.pdf_consumer import PdfProcessingConsumer
from jobs_worker.knowledge.pdf_sandbox import PdfSandbox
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
    sandbox = PdfSandbox(
        Path(shutil.which("docker")),
        image_id="sha256:" + config["profile"]["image_sha256"],
        context=docker_context(),
        journal_path=Path(config["journal"]),
    )
    storage = ProcessingStorage(
        repository,
        ProcessingObjects(store),
        LocalE5Tokenizer(ROOT / "artifacts/step08c2-assets" / EMBEDDING_REVISION),
        UnicodeGraphemes(),
        sandbox,
    )
    consumer = PdfProcessingConsumer(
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
        return OwnedWorker(
            config["sync_url"],
            str(tenant),
            str(workspace),
            worker_id="physical-pdf-worker",
            pdf_processing=consumer,
        )

    main(["--mode", "jobs", "--once"], job_worker_factory=factory)


if __name__ == "__main__":
    run()
