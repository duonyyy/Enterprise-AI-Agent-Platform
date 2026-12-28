"""Real HTTP/PG/MinIO producer compatibility, never a fixture authority issuer."""

import asyncio
import hashlib
import json
from uuid import UUID

import httpx
import psycopg
import pytest
from agent_contracts.knowledge_intake import (
    IntakeBinding,
    canonical_intake,
    validate_intake_binding,
)
from control_api.main import app
from jobs_worker.worker import JobType, JobWorker
from sqlalchemy import URL

from tests.integration.knowledge.intake import test_uploads as intake_fixture
from tests.integration.knowledge.intake.test_uploads import (
    connections,
    create,
    send,
)

pytestmark = pytest.mark.integration
environment = intake_fixture.environment
minio = intake_fixture.minio


def test_real_upload_matches_consumer_and_stays_unauthorized(environment):
    env = environment

    async def scenario():
        with connections(env) as (_repo, objects, store, engine):
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://fixture"
                ) as client:
                    base = await create(client, env)
                    response = await send(
                        client,
                        env,
                        f"/v1/workspaces/{env['w']}/knowledge/bases/{base['id']}/documents",
                    )
                    assert response.status_code == 202
                    receipt = response.json()
                with psycopg.connect(env["db"]["owner_url"]) as conn:
                    row = conn.execute(
                        """SELECT v.intake_ref,v.intake_sha256,v.intake_size_bytes,v.checksum_sha256,
                        v.profile_sha256,v.uploader_id,i.runtime_job_id,j.payload_ref
                        FROM knowledge.document_versions v JOIN knowledge.ingestion_jobs i
                          ON i.id=v.initial_ingestion_job_id JOIN runtime.jobs j ON j.id=i.runtime_job_id
                        WHERE v.id=%s""",
                        (UUID(receipt["document_version_id"]),),
                    ).fetchone()
                intake = json.loads(await objects.get(row[0], row[1], row[2]))
                payload = {
                    name: intake[name]
                    for name in (
                        "schema_version",
                        "tenant_id",
                        "workspace_id",
                        "base_id",
                        "document_id",
                        "document_version_id",
                        "runtime_job_id",
                        "ingestion_job_id",
                        "uploader_id",
                        "profile_sha256",
                        "authority_ref",
                    )
                }
                payload.update(
                    intake={"key": row[0], "sha256": row[1], "size_bytes": row[2]},
                    original_sha256=row[3].strip(),
                )
                expected_bytes = canonical_intake(payload)
                actual = json.loads(
                    await objects.get(
                        row[7], hashlib.sha256(expected_bytes).hexdigest(), len(expected_bytes)
                    )
                )
                binding = IntakeBinding(
                    env["t"],
                    env["w"],
                    UUID(base["id"]),
                    UUID(receipt["document_id"]),
                    UUID(receipt["document_version_id"]),
                    row[6],
                    UUID(receipt["ingestion_job_id"]),
                    row[5],
                    row[3].strip(),
                    row[4],
                    row[1],
                    row[2],
                )
                validate_intake_binding(actual, intake, binding)
                assert actual["authority_ref"] is None
                info = psycopg.conninfo.conninfo_to_dict(env["db"]["app_url"])
                url = URL.create(
                    "postgresql+psycopg",
                    username=info["user"],
                    password=info["password"],
                    host=info["host"],
                    port=int(info["port"]),
                    database=info["dbname"],
                )

                class NeverCalled:
                    async def execute(self, command):
                        pytest.fail("NULL-authority upload must never execute")

                worker = JobWorker(
                    url.render_as_string(hide_password=False),
                    str(env["t"]),
                    str(env["w"]),
                    async_handlers={JobType.INGEST: NeverCalled()},
                )
                try:
                    assert await asyncio.to_thread(worker.lease_next_job) is None
                finally:
                    worker._engine.dispose()
                with psycopg.connect(env["db"]["owner_url"]) as conn:
                    assert conn.execute(
                        "SELECT status,attempt,lease_token FROM runtime.jobs WHERE id=%s", (row[6],)
                    ).fetchone() == ("queued", 0, None)
                    assert conn.execute(
                        "SELECT status,attempt FROM knowledge.ingestion_jobs WHERE id=%s",
                        (binding.ingestion_job_id,),
                    ).fetchone() == ("queued", 0)
                    assert conn.execute(
                        "SELECT receipt_phase,status,intake_ref,intake_sha256 FROM knowledge.document_versions WHERE id=%s",
                        (binding.document_version_id,),
                    ).fetchone() == ("accepted", "draft", row[0], row[1])
            finally:
                await store.aclose()
                await engine.dispose()

    asyncio.run(scenario())
