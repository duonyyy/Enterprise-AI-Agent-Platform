"""Owned Studio/Control API processes for the opt-in Knowledge browser case."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol

import httpx
import uvicorn
from control_api.core import database
from control_api.core.settings import settings

from tests.integration.test_workspace_rbac_browser_e2e import (
    _find_free_port,
    _find_playwright_python,
)

ROOT = Path(__file__).resolve().parents[2]


class BrowserJourney(Protocol):
    async def __call__(self, phase: str, suffix: str = "") -> dict[str, object]: ...


@asynccontextmanager
async def studio_knowledge_browser(
    app, env, repo, base_id, text, tmp_path, monkeypatch
) -> AsyncIterator[BrowserJourney]:
    """Serve existing route and repository composition with the owned SQL/storage fixtures."""
    python = _find_playwright_python()
    port = _find_free_port()
    origin = f"http://127.0.0.1:{port}"
    evidence = Path(os.environ["STEP08F_BROWSER_EVIDENCE"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(database, "AsyncSessionLocal", repo.factory)
    monkeypatch.setattr(settings, "allowed_origins", [origin])
    monkeypatch.setattr(settings, "redis_url", env["redis_url"])
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        api_port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False))
        api = asyncio.create_task(server.serve(sockets=[listener]))
        web_path = ROOT / "apps/studio-web"
        log_path = evidence / "studio-browser.log"
        with log_path.open("wb") as log:
            web = await asyncio.create_subprocess_exec(
                "node",
                str(web_path / "node_modules/next/dist/bin/next"),
                "dev",
                "-H",
                "127.0.0.1",
                "-p",
                str(port),
                cwd=web_path,
                env={
                    **os.environ,
                    "CONTROL_API_INTERNAL_URL": f"http://127.0.0.1:{api_port}",
                    "NEXT_TELEMETRY_DISABLED": "1",
                },
                stdout=log,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                url = f"{origin}/w/{env['w']}/knowledge"
                # The helper probes the Studio process from a thread while the ASGI server runs.
                # A cookie-free login readiness probe also compiles the shell once.
                async with asyncio.timeout(90), httpx.AsyncClient(trust_env=False) as probe:
                    while web.returncode is None:
                        try:
                            if (await probe.get(f"{origin}/login", timeout=10)).status_code == 200:
                                break
                        except httpx.HTTPError:
                            pass
                        await asyncio.sleep(0.4)
                    else:
                        raise RuntimeError(f"Studio exited with {web.returncode}; see {log_path}")

                async def browser(phase: str, suffix: str = "") -> dict[str, object]:
                    proc = await asyncio.create_subprocess_exec(
                        python,
                        str(ROOT / "tests/e2e/run_playwright_knowledge_e2e.py"),
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    config = {
                        "phase": phase,
                        "origin": origin,
                        "url": url + suffix,
                        "cookie_name": settings.session_cookie_name,
                        "token": env["tokens"]["owner"],
                        "base_id": str(base_id),
                        "workspace_id": str(env["w"]),
                        "other_workspace_id": str(env["other_w"]),
                        "text": text,
                        "evidence": str(evidence),
                    }
                    try:
                        stdout, stderr = await asyncio.wait_for(
                            proc.communicate(json.dumps(config).encode()),
                            timeout=180,
                        )
                    finally:
                        if proc.returncode is None:
                            proc.terminate()
                            await proc.wait()
                    assert proc.returncode == 0, stderr.decode(errors="replace")
                    return json.loads(stdout)

                yield browser
            finally:
                if web.returncode is None:
                    web.terminate()
                    await web.wait()
                server.should_exit = True
                await asyncio.wait_for(api, timeout=15)
