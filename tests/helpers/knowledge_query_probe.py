"""Fresh Control lifespan against only caller-owned fixture endpoints."""

import asyncio
import hashlib
import os

import httpx
from control_api.core.database import engine
from control_api.main import app


async def main() -> None:
    headers = {"Authorization": "Bearer " + os.environ["KN_FIXTURE_TOKEN"]}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture", headers=headers
        ) as client,
    ):
        opened = await client.get(os.environ["KN_SOURCE"])
        print("source", opened.status_code, flush=True)
        assert (
            hashlib.sha256(opened.json()["text"].encode()).hexdigest()
            == os.environ["KN_FIXTURE_DIGEST"]
        )
        found = await client.post(os.environ["KN_SEARCH"], json={"query": "nghỉ phép", "top_k": 1})
        print("search", found.status_code, flush=True)
        assert found.json()["hits"][0]["source"] == opened.json()["source"]
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
