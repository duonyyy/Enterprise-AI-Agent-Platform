"""Retrieval requires the current sealed agent binding and actor read grant."""

import asyncio
from dataclasses import replace
from uuid import UUID

import httpx
import pytest
from control_api.main import app
from control_api.modules.knowledge.models.contracts import Actor, KnowledgeError

from tests.fixtures.agent_spec_factory import make_agent_spec as _make_spec
from tests.integration.agents.repository_fixture import repo_test_env
from tests.integration.knowledge.intake.test_uploads import headers

__all__ = ["repo_test_env"]
pytestmark = pytest.mark.integration


def test_retrieval_intersects_sealed_current_agent_binding_and_actor_read(repo_test_env):
    from control_api.core.database import get_db_session
    from control_api.modules.knowledge.repositories.repository import KnowledgeRepository
    from control_api.modules.knowledge.repositories.retrieval import (
        AgentBinding,
        RetrievalRepository,
    )
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    env = repo_test_env
    seeded = env["seeded"]
    workspace = seeded["ws_1a"]
    base = env["deps"]["kb_id"]
    reader = Actor(seeded["tenant_1"], workspace, seeded["dev_1a"])
    denied = replace(reader, user_id=seeded["viewer_1a"])

    async def scenario():
        engine = create_async_engine(env["sa_url"])
        factory = async_sessionmaker(engine, expire_on_commit=False)
        repo = RetrievalRepository(KnowledgeRepository(factory))

        async def db():
            async with factory() as session:
                yield session

        app.dependency_overrides[get_db_session] = db
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver"
            ) as client:
                path = f"/v1/workspaces/{workspace}/agents"
                draft = await client.post(
                    path,
                    headers=headers(env, "dev_1a"),
                    json={
                        "slug": "agent-read",
                        "display_name": "Read",
                        "spec": _make_spec("agent-read", env["deps"]),
                    },
                )
                assert draft.status_code == 201
                path += "/" + draft.json()["agent_id"]
                for revision in (0, 1):
                    pub = await client.post(
                        path + "/publish",
                        headers={
                            **headers(env, "dev_1a"),
                            "Idempotency-Key": f"query-publish-{revision}",
                        },
                        json={"expected_revision": 1},
                    )
                    assert pub.status_code == 200
                    binding = AgentBinding(UUID(pub.json()["agent_version_id"]), "development")
                    with pytest.raises(KnowledgeError, match="not_found"):
                        await repo.pins(reader, base, binding)
                    promoted = await client.post(
                        path + "/promotions",
                        headers=headers(env, "owner_1a"),
                        json={
                            "agent_version_id": str(binding.version),
                            "environment": "development",
                            "expected_publication_revision": revision,
                        },
                    )
                    assert promoted.status_code == 200
                    assert await repo.pins(reader, base, binding) == ()
                    with pytest.raises(KnowledgeError, match="not_found"):
                        await repo.pins(denied, base, binding)
                    if revision == 0:
                        original = binding
                with pytest.raises(KnowledgeError, match="not_found"):
                    await repo.pins(reader, base, original)
        finally:
            app.dependency_overrides.pop(get_db_session, None)
            await engine.dispose()

    asyncio.run(scenario())
