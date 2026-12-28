"""09-A: real Chromium, Control/session, Runtime, worker, PG/RLS, Redis and MinIO.

Only the generation provider is controlled HTTP. No paid/live-model acceptance.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import psycopg
import pytest
from agent_runtime.application.execution.context_adapter import SYSTEM_POLICY
from control_api.core.settings import settings
from control_api.modules.identity.repositories.session_repository import RedisRevocationStore
from control_api.modules.identity.services.session_service import SessionManager
from test_postgres_fixture import docker, verify_owned

from tests.integration.runtime.cancellation.result_support import ControlledProvider
from tests.integration.runtime.events.test_streaming import _spawn_event_uvicorn
from tests.integration.runtime.execution.test_admission import (
    RUNTIME_JWT_AUDIENCE,
    RUNTIME_JWT_ISSUER,
    RUNTIME_JWT_SECRET,
    _stop_proc,
    _to_async_pg_url,
    _to_psycopg_url,
    owned_minio_cluster,
    owned_redis_cluster,
)
from tests.integration.runtime.recovery.test_worker_recovery import seed_worker
from tests.integration.workspaces.test_rbac_browser import (
    _find_free_port,
    _find_playwright_python,
    _wait_http_ready,
)

ROOT = Path(__file__).resolve().parents[4]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("STEP09A_BROWSER_EVIDENCE"),
        reason="Opt-in owned Studio browser acceptance",
    ),
]


def test_studio_single_turn_lost_ack_reload_cancel_and_logout(migrated_database, tmp_path):
    playwright_python = _find_playwright_python()
    evidence = Path(os.environ["STEP09A_BROWSER_EVIDENCE"]).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    processes = []
    redis_paused = False

    def spawn(command, env, name, cwd=ROOT):
        log_path = evidence / f"{name}.log"
        stream = log_path.open("w", encoding="utf-8")
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdout=stream,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        processes.append((process, stream))
        return process, log_path

    with owned_redis_cluster() as redis_fixture, owned_minio_cluster() as minio:
        provider = ControlledProvider()
        try:
            _, data = seed_worker(migrated_database, (redis_fixture, minio), tmp_path, provider)
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                version, agent = conn.execute(
                    "SELECT v.id,v.agent_id FROM catalog.agent_versions v JOIN runtime.runs r "
                    "ON r.agent_version_id=v.id WHERE r.id=%s",
                    (data["run"],),
                ).fetchone()
                issuer, subject = conn.execute(
                    "SELECT issuer,subject FROM iam.users WHERE id=%s", (data["user"],)
                ).fetchone()
                peer_user, peer_issuer, peer_subject = conn.execute(
                    "SELECT u.id,u.issuer,u.subject FROM iam.users u JOIN iam.memberships m "
                    "ON m.user_id=u.id WHERE m.workspace_id=%s AND m.role='developer' "
                    "AND m.user_id<>%s AND m.status='active' LIMIT 1",
                    (data["workspace"], data["user"]),
                ).fetchone()
                conn.execute(
                    "INSERT INTO catalog.agent_publications "
                    "(tenant_id,workspace_id,agent_id,agent_version_id,environment) "
                    "VALUES (%s,%s,%s,%s,'development') ON CONFLICT "
                    "(tenant_id,workspace_id,agent_id,environment) DO UPDATE "
                    "SET agent_version_id=EXCLUDED.agent_version_id,revision=catalog.agent_publications.revision+1",
                    (data["tenant"], data["workspace"], agent, version),
                )
            # Use the normal session implementation, with an owned Redis store.
            _session, cookie = SessionManager(
                RedisRevocationStore(redis_url=data["redis"])
            ).create_session(user_id=data["user"], issuer=issuer, subject=subject)
            _, peer_cookie = SessionManager(
                RedisRevocationStore(redis_url=data["redis"])
            ).create_session(user_id=str(peer_user), issuer=peer_issuer, subject=peer_subject)
            runtime_env = {
                "S3_ENDPOINT": minio["url"],
                "S3_ACCESS_KEY": minio["app_user"],
                "S3_SECRET_KEY": minio["app_secret"],
                "S3_BUCKET": data["objects"]["bucket"],
                "RUN_EXECUTION_GRANTS_ENABLED": "true",
                "RUN_EXECUTION_KEY": Path(data["key"]).read_bytes().hex(),
                "MODEL_GATEWAY_CONFIG_PATH": data["routes"],
                "MODEL_GATEWAY_ALLOW_LOCAL_ENDPOINTS": "true",
                "RUN_ADMISSION_EXECUTION_ENABLED": "true",
                "QDRANT_HEALTH_URL": "http://127.0.0.1:1/healthz",
            }
            runtime_proc, runtime_port, runtime_log = _spawn_event_uvicorn(
                app_url=migrated_database["app_url"],
                redis_url=data["redis"],
                log_path=evidence / "runtime.log",
                extra_env=runtime_env,
            )
            processes.append((runtime_proc, runtime_log))
            control_port, web_port = _find_free_port(), _find_free_port()
            origin = f"http://127.0.0.1:{web_port}"
            control_url = f"http://127.0.0.1:{control_port}"
            env = {
                **os.environ,
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
                "DATABASE_URL": _to_async_pg_url(migrated_database["app_url"]),
                "REDIS_URL": data["redis"],
                "AUTH_STORE_TYPE": "redis",
                "JWT_SECRET_KEY": settings.jwt_secret_key.get_secret_value(),
                "JWT_ISSUER": settings.jwt_issuer,
                "JWT_AUDIENCE": settings.jwt_audience,
                "RUNTIME_JWT_SECRET": RUNTIME_JWT_SECRET,
                "RUNTIME_JWT_ISSUER": RUNTIME_JWT_ISSUER,
                "RUNTIME_JWT_AUDIENCE": RUNTIME_JWT_AUDIENCE,
                "ALLOWED_ORIGINS": json.dumps([origin]),
                "SESSION_COOKIE_SECURE": "false",
                "KNOWLEDGE_INTAKE_ENABLED": "false",
                "KNOWLEDGE_RETRIEVAL_ENABLED": "false",
                "ENVIRONMENT": "development",
            }
            control, control_log = spawn(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "control_api.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(control_port),
                ],
                env,
                "control",
            )
            _wait_http_ready(f"{control_url}/health/live", proc=control, log_path=control_log)
            with httpx.Client(
                base_url=control_url,
                cookies={settings.session_cookie_name: cookie},
                headers={"Origin": origin},
                trust_env=False,
            ) as client:
                token_response = client.post(
                    "/v1/auth/token", json={"workspace_id": data["workspace"]}
                )
                assert token_response.status_code == 200, token_response.status_code
                bearer = token_response.json()["access_token"]
            # Close the older seeded job through the real API before accepting browser work.
            response = httpx.post(
                f"http://127.0.0.1:{runtime_port}/v1/runs/{data['run']}/cancel",
                headers={"Authorization": f"Bearer {bearer}"},
                json={},
                trust_env=False,
            )
            assert response.status_code == 200, response.status_code
            web_env = {
                **env,
                "CONTROL_API_INTERNAL_URL": control_url,
                "RUNTIME_API_URL": f"http://127.0.0.1:{runtime_port}",
                "NEXT_TELEMETRY_DISABLED": "1",
            }
            web, web_log = spawn(
                [
                    "node",
                    str(ROOT / "apps/studio-web/node_modules/next/dist/bin/next"),
                    "dev",
                    "-H",
                    "127.0.0.1",
                    "-p",
                    str(web_port),
                ],
                web_env,
                "studio",
                ROOT / "apps/studio-web",
            )
            _wait_http_ready(
                f"{origin}/login", proc=web, log_path=web_log, timeout=90, accepted_statuses=(200,)
            )
            browser = subprocess.Popen(
                [playwright_python, str(ROOT / "tests/e2e/run_playwright_run_e2e.py")],
                cwd=ROOT,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            processes.append((browser, None))
            config = {
                "origin": origin,
                "workspace": data["workspace"],
                "agent": str(agent),
                "version": str(version),
                "cookie_name": settings.session_cookie_name,
                "cookie": cookie,
                "peer_cookie": peer_cookie,
                "peer_user": str(peer_user),
                "evidence": str(evidence),
            }
            browser.stdin.write(json.dumps(config) + "\n")
            browser.stdin.flush()
            # Start one worker per accepted question in the isolated test workspace.
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=1) as pool:
                line = pool.submit(browser.stdout.readline).result(timeout=150)
            if not line:
                raise AssertionError(
                    "Browser failed before acceptance: " + browser.stderr.read()[-2000:]
                )
            accepted = json.loads(line)
            worker_env = {
                **env,
                **runtime_env,
                "DATABASE_URL": _to_psycopg_url(migrated_database["app_url"]),
                "WORKER_TENANT_ID": data["tenant"],
                "WORKER_WORKSPACE_ID": data["workspace"],
                "RUN_WORKER_EXECUTION_ENABLED": "true",
                "ENVIRONMENT": "test",
            }

            def process_question(name):
                worker, _ = spawn(
                    [sys.executable, "-m", "jobs_worker.main", "--mode", "jobs", "--once"],
                    worker_env,
                    name,
                )
                assert worker.wait(timeout=60) == 0

            process_question("worker")
            assert len(provider.calls) == 1
            assert provider.calls[0]["model"] == "gpt-4o-mini"
            assert provider.calls[0]["messages"][0]["content"].startswith(SYSTEM_POLICY)
            # Explicit browser/fixture barriers: mutate only the membership seeded by this test.
            revoked_run = None
            for phase in (
                "long_question",
                "terminal_revoke",
                "restore",
                "stream_revoke",
                "restore",
                "auth_outage",
                "auth_restore",
                "relogin",
            ):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    line = pool.submit(browser.stdout.readline).result(timeout=120)
                if not line:
                    raise AssertionError(browser.stderr.read()[-3000:])
                barrier = json.loads(line)
                assert barrier["phase"] == phase
                if phase == "stream_revoke":
                    revoked_run = barrier["run_id"]
                reply = {"ready": True}
                if phase == "long_question":
                    process_question("worker-long-question")
                    assert len(provider.calls) == 1
                    with psycopg.connect(migrated_database["owner_url"]) as conn:
                        assert conn.execute(
                            "SELECT status,error_code FROM runtime.runs WHERE id=%s",
                            (barrier["run_id"],),
                        ).fetchone() == ("failed", "context_budget_exceeded")
                elif phase in {"auth_outage", "auth_restore"}:
                    verify_owned(redis_fixture)
                    docker(
                        "pause" if phase == "auth_outage" else "unpause",
                        redis_fixture["container_id"],
                    )
                    redis_paused = phase == "auth_outage"
                elif phase == "relogin":
                    _, new_cookie = SessionManager(
                        RedisRevocationStore(redis_url=data["redis"])
                    ).create_session(user_id=data["user"], issuer=issuer, subject=subject)
                    reply["cookie"] = new_cookie
                else:
                    with psycopg.connect(migrated_database["owner_url"]) as conn:
                        conn.execute(
                            "UPDATE iam.memberships SET status=%s WHERE tenant_id=%s AND workspace_id=%s AND user_id=%s",
                            (
                                "active" if phase == "restore" else "revoked",
                                data["tenant"],
                                data["workspace"],
                                data["user"],
                            ),
                        )
                browser.stdin.write(json.dumps(reply) + "\n")
                browser.stdin.flush()
            stdout, stderr = browser.communicate(timeout=150)
            assert browser.returncode == 0, stderr[-3000:]
            checks = json.loads(stdout)
            assert len(provider.calls) == 1
            with psycopg.connect(migrated_database["owner_url"]) as conn:
                status, output, owner = conn.execute(
                    "SELECT status,output_ref IS NOT NULL,initiated_by FROM runtime.runs WHERE id=%s",
                    (accepted["run_id"],),
                ).fetchone()
                assert (status, output, str(owner)) == ("succeeded", True, data["user"])
                assert conn.execute(
                    "SELECT count(*) FROM runtime.runs WHERE external_request_key=%s",
                    (accepted["operation_key"],),
                ).fetchone() == (1,)
                assert conn.execute(
                    "SELECT count(*) FROM ops.model_usage WHERE run_id=%s", (accepted["run_id"],)
                ).fetchone() == (1,)
                assert conn.execute(
                    "SELECT status FROM runtime.runs WHERE id=%s", (revoked_run,)
                ).fetchone() == ("queued",)  # Disconnect/revocation never cancels the run.
            (evidence / "browser-summary.json").write_text(
                json.dumps(
                    {
                        "provider": "CONTROLLED_HTTP_FIXTURE",
                        "provider_calls": 1,
                        "checks": checks,
                        "durable_status": status,
                        "deduplicated_runs": 1,
                        "usage_rows": 1,
                        "real_session": True,
                        "session_id_recorded": False,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        finally:
            if redis_paused:
                verify_owned(redis_fixture)
                docker("unpause", redis_fixture["container_id"])
            for process, stream in reversed(processes):
                _stop_proc(process, stream)
            provider.close()
