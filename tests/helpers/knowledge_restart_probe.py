"""Fresh-process HTTP replay probe, only for the owned 08-B integration fixture."""

import asyncio
import hashlib
import json
import os

import httpx
from control_api.core.database import engine
from control_api.main import app
from control_api.modules.identity.models.session import StoredSessionState
from control_api.modules.identity.repositories.session_repository import InMemoryRevocationStore
from control_api.modules.identity.services.session_service import session_manager


async def main() -> None:
    # Reconstitute the test-only session-store seam; this is not Redis recovery proof.
    session_manager.denylist = InMemoryRevocationStore()
    session_manager.denylist.create_session_state(
        StoredSessionState(**json.loads(os.environ["KN_FIXTURE_SESSION_STATE"]))
    )
    expected = json.loads(os.environ["KN_FIXTURE_RECEIPT"])
    data = b"Knowledge fixture\n"
    metadata = {
        "title": "Synthetic document",
        "filename": "fixture.txt",
        "declared_mime": "text/plain",
        "checksum_sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        prefix = os.environ["KN_FIXTURE_PREFIX"]
        headers = {
            "Authorization": "Bearer " + os.environ["KN_FIXTURE_TOKEN"],
            "Idempotency-Key": "fixture-key-00000001",
        }
        lookup = await client.get(prefix + "/upload-receipt", headers=headers)
        assert lookup.status_code == 200 and lookup.json() == expected, (
            "Fresh-process receipt mismatch"
        )
        response = await client.post(
            prefix + "/documents",
            headers=headers,
            files={
                "metadata": (None, json.dumps(metadata), "application/json"),
                "file": ("fixture.txt", data, "text/plain"),
            },
        )
        assert response.status_code == 202 and response.json() == expected, (
            "Fresh-process replay mismatch"
        )
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
    print("PASS fresh-process HTTP receipt and replay; no duplicate admission")
