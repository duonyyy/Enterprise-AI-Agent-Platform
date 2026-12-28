"""Persistent, localhost-only Gemini development host; independent of acceptance fixtures."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import httpx
import psycopg
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / "artifacts/local-gemini"
ISSUER = "http://127.0.0.1:18080/realms/enterprise-local"
ORIGIN = "http://127.0.0.1:3000"
MODEL = "gemini-3.5-flash-lite"


def read_json(name: str) -> dict:
    return json.loads((DIRECTORY / name).read_text(encoding="utf8"))


def write_json(name: str, value: dict) -> None:
    (DIRECTORY / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf8")


def prepare() -> None:
    """Prepare reviewable local files; no DB, account creation or provider request."""
    values = dotenv_values(ROOT / ".env")
    if not values.get("MODEL_LIVE_API_KEY") or values.get("MODEL_LIVE_MODEL") != MODEL:
        raise RuntimeError("Provision the approved Gemini model/key locally first")
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    if not (DIRECTORY / "secrets.json").exists():
        write_json(
            "secrets.json",
            {
                "execution_key": secrets.token_hex(32),
                "oidc_client_secret": secrets.token_urlsafe(36),
                "login_password": secrets.token_urlsafe(24),
                "keycloak_admin_password": secrets.token_urlsafe(36),
            },
        )
    if not (DIRECTORY / "state.json").exists():
        write_json(
            "state.json",
            {
                "owner_marker": "enterprise-gemini-local-v1",
                "realm_user_id": str(uuid4()),
                "model": MODEL,
                "approved_budget_usd": "0.10",
                "max_output_tokens": 2048,
            },
        )
    state, private = read_json("state.json"), read_json("secrets.json")
    if state.get("owner_marker") != "enterprise-gemini-local-v1":
        raise RuntimeError("Local state ownership mismatch")
    write_json(
        "realm.json",
        {
            "realm": "enterprise-local",
            "enabled": True,
            "sslRequired": "none",
            "registrationAllowed": False,
            "resetPasswordAllowed": False,
            "clients": [
                {
                    "clientId": "enterprise-studio-local",
                    "enabled": True,
                    "protocol": "openid-connect",
                    "publicClient": False,
                    "secret": private["oidc_client_secret"],
                    "standardFlowEnabled": True,
                    "directAccessGrantsEnabled": False,
                    "serviceAccountsEnabled": False,
                    "redirectUris": [ORIGIN + "/v1/auth/callback"],
                    "webOrigins": [ORIGIN],
                    "attributes": {"pkce.code.challenge.method": "S256"},
                }
            ],
            "users": [
                {
                    "id": state["realm_user_id"],
                    "username": "local-owner",
                    "enabled": True,
                    "emailVerified": True,
                    "email": "local-owner@example.invalid",
                    "firstName": "Local",
                    "lastName": "Owner",
                    "requiredActions": [],
                    "credentials": [
                        {"type": "password", "value": private["login_password"], "temporary": False}
                    ],
                }
            ],
        },
    )
    names = (
        "POSTGRES_PASSWORD",
        "PLATFORM_APP_DB_PASSWORD",
        "MINIO_ROOT_USER",
        "MINIO_ROOT_PASSWORD",
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
    )
    lines = []
    for name in names:
        value = values.get(name)
        if not value or any(c in value for c in "\r\n'"):
            raise RuntimeError(f"Invalid local infrastructure setting: {name}")
        lines.append(f"{name}='{value}'")
    lines.append("KEYCLOAK_ADMIN_PASSWORD='" + private["keycloak_admin_password"] + "'")
    (DIRECTORY / "compose.env").write_text("\n".join(lines) + "\n", encoding="utf8")
    (DIRECTORY / "LOGIN.txt").write_text(
        "Local development only\nURL: "
        + ORIGIN
        + "/login\nUsername: local-owner\nPassword: "
        + private["login_password"]
        + "\n",
        encoding="utf8",
    )
    print("Prepared ignored local configuration; no services/accounts/provider calls started")


def compose(*arguments: str) -> None:
    subprocess.run(
        [
            "docker",
            "--context",
            "desktop-linux",
            "compose",
            "--env-file",
            str(DIRECTORY / "compose.env"),
            "-f",
            str(ROOT / "infra/compose/docker-compose.gemini-local.yml"),
            *arguments,
        ],
        cwd=ROOT,
        check=True,
    )


def profile(model_id: str) -> dict:
    return {
        "routes": [
            {
                "model_config_id": model_id,
                "adapter": "openai-chat",
                "endpoint_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
                "token_policy": "gemini_count_tokens_estimate",
                "profile": {
                    "provider": "gemini",
                    "modelId": MODEL,
                    "capabilities": {
                        "supportsTools": False,
                        "supportsJsonSchema": False,
                        "supportsStream": False,
                        "supportsEmbeddings": False,
                    },
                    "contextLimits": {
                        "contextWindow": 16384,
                        "maxInputTokens": 14336,
                        "maxOutputTokens": 2048,
                    },
                    "pricing": {
                        "pricingVersion": "google-standard-local-20261224",
                        "costPerPromptTokenUsd": "0.00000030",
                        "costPerCompletionTokenUsd": "0.00000250",
                    },
                },
            }
        ]
    }


def worker_routes(state: dict, configured: dict | None = None) -> dict:
    """Preserve every trusted route, adding the local trial only when absent."""
    routes = {"routes": list(configured["routes"])} if configured is not None else profile(state["model_id"])
    pins = state.get("r1c_once")
    if pins is not None:
        if pins["model_id"] == state["model_id"]:
            raise ValueError("Unexpected R1-C model binding")
        if any(r["model_config_id"] == pins["model_id"] for r in routes["routes"]):
            return routes
        if pins["model"] != "gemini-3.6-flash":
            raise ValueError("Provision pricing in routes.json for additional models")
        flash = profile(pins["model_id"])["routes"][0]
        flash["profile"]["modelId"] = pins["model"]
        flash["profile"]["pricing"] = {
            "pricingVersion": "google-standard-local-20261227",
            "costPerPromptTokenUsd": "0.00000075",
            "costPerCompletionTokenUsd": "0.00000375",
        }
        routes["routes"].append(flash)
    return routes


def app_environment() -> dict[str, str]:
    values, private, state = (
        dotenv_values(ROOT / ".env"),
        read_json("secrets.json"),
        read_json("state.json"),
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not (
            k.startswith("MODEL_GATEWAY_SECRET_")
            or k
            in {
                "MODEL_LIVE_API_KEY",
                "GEMINI_API_KEY",
                "OPENAI_API_KEY",
                "DATABASE_URL",
            }
        )
    }
    password = quote(values["PLATFORM_APP_DB_PASSWORD"], safe="")
    env.update(
        {
            "ENVIRONMENT": "development",
            "ENV": "development",
            "AUTH_STORE_TYPE": "redis",
            "DATABASE_URL": f"postgresql+asyncpg://platform_app:{password}@127.0.0.1:15432/enterprise_agent_platform",
            "REDIS_URL": "redis://127.0.0.1:16379/0",
            "JWT_SECRET_KEY": values["JWT_SECRET_KEY"],
            "JWT_ISSUER": ISSUER,
            "JWT_AUDIENCE": "enterprise-control-api",
            "RUNTIME_JWT_SECRET": values["RUNTIME_JWT_SECRET"],
            "RUNTIME_JWT_ISSUER": ISSUER,
            "RUNTIME_JWT_AUDIENCE": "agent-runtime",
            "OIDC_ISSUER": ISSUER,
            "OIDC_CLIENT_ID": "enterprise-studio-local",
            "OIDC_CLIENT_SECRET": private["oidc_client_secret"],
            "OIDC_REDIRECT_URI": ORIGIN + "/v1/auth/callback",
            "ALLOWED_ORIGINS": json.dumps([ORIGIN]),
            "OIDC_REDIRECT_ALLOWLIST": json.dumps([ORIGIN]),
            "BOOTSTRAP_OPERATOR_SUBJECTS": json.dumps([ISSUER + "|" + state["realm_user_id"]]),
            "SESSION_COOKIE_SECURE": "false",
            "OIDC_CORRELATION_COOKIE_SECURE": "false",
            "S3_ENDPOINT": "http://127.0.0.1:19000",
            "S3_ACCESS_KEY": values["S3_ACCESS_KEY"],
            "S3_SECRET_KEY": values["S3_SECRET_KEY"],
            "S3_BUCKET": "agent-platform-docs",
            "RUN_EXECUTION_KEY": private["execution_key"],
            "RUN_EXECUTION_GRANTS_ENABLED": "true",
            "RUN_ADMISSION_EXECUTION_ENABLED": "true",
            "RUN_WORKER_EXECUTION_ENABLED": "true",
            "RUN_KNOWLEDGE_ENABLED": "false",
            "RUN_MAX_CLAIM_ATTEMPTS": "1",
            "KNOWLEDGE_INTAKE_ENABLED": "false",
            "KNOWLEDGE_RETRIEVAL_ENABLED": "false",
            "KNOWLEDGE_INDEX_PROCESSING_ENABLED": "false",
            "KNOWLEDGE_REBUILD_ENABLED": "false",
            "KNOWLEDGE_PURGE_ENABLED": "false",
            "KNOWLEDGE_TEXT_PROCESSING_ENABLED": "false",
            "KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED": "false",
            "KNOWLEDGE_OFFICE_PROCESSING_ENABLED": "false",
            "KNOWLEDGE_PDF_OCR_PROCESSING_ENABLED": "false",
            "INVITATIONS_ENABLED": "false",
            "MODEL_GATEWAY_ALLOW_LOCAL_ENDPOINTS": "false",
            "MODEL_GATEWAY_CONFIG_PATH": str(DIRECTORY / "routes.json"),
            "QDRANT_HEALTH_URL": "http://127.0.0.1:16333/healthz",
            "CONTROL_API_INTERNAL_URL": "http://127.0.0.1:8000",
            "RUNTIME_API_URL": "http://127.0.0.1:8001",
            "NEXT_TELEMETRY_DISABLED": "1",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
        }
    )
    return env


def wait_ready(url: str, process: subprocess.Popen, timeout: int = 90) -> None:
    end = time.monotonic() + timeout
    with httpx.Client(trust_env=False, timeout=3) as client:
        while time.monotonic() < end:
            if process.poll() is not None:
                raise RuntimeError("Local process exited; inspect its ignored log")
            try:
                if client.get(url).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
    raise RuntimeError("Local readiness timed out; inspect ignored logs")


def serve() -> None:
    """Supervise only child handles created here; stop marker never kills unrelated PIDs."""
    for port in (3000, 8000, 8001):
        with socket.socket() as check:
            check.bind(("127.0.0.1", port))
    (DIRECTORY / "stop").unlink(missing_ok=True)
    base = app_environment()
    children = []

    def spawn(name, command, env, cwd=ROOT):
        stream = (DIRECTORY / (name + ".log")).open("ab")
        child = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        children.append((child, stream))
        return child

    try:
        control_env = {**base, "MODEL_GATEWAY_CONFIG_PATH": ""}
        control = spawn(
            "control",
            [
                sys.executable,
                "-m",
                "uvicorn",
                "control_api.main:app",
                "--no-access-log",
                "--host",
                "127.0.0.1",
                "--port",
                "8000",
            ],
            control_env,
        )
        wait_ready("http://127.0.0.1:8000/health/ready", control)
        # Browser-facing process receives only routing/public options, never app/model credentials.
        web_env = {
            k: v
            for k, v in os.environ.items()
            if not any(name in k for name in ("SECRET", "PASSWORD", "API_KEY", "EXECUTION_KEY"))
        }
        web_env.update(
            {
                "CONTROL_API_INTERNAL_URL": "http://127.0.0.1:8000",
                "RUNTIME_API_URL": "http://127.0.0.1:8001",
                "NEXT_TELEMETRY_DISABLED": "1",
            }
        )
        web = spawn(
            "studio",
            [
                "node",
                str(ROOT / "apps/studio-web/node_modules/next/dist/bin/next"),
                "dev",
                "-H",
                "127.0.0.1",
                "-p",
                "3000",
            ],
            web_env,
            ROOT / "apps/studio-web",
        )
        wait_ready(ORIGIN + "/login", web, 120)
        write_json(
            "host-status.json", {"phase": "waiting_for_provision", "supervisor_pid": os.getpid()}
        )
        started = False
        while not (DIRECTORY / "stop").exists():
            if any(p.poll() is not None for p, _ in children):
                raise RuntimeError("A local component exited; inspect its ignored log")
            state = read_json("state.json")
            if os.environ.get("LOCAL_R1C_OFFLINE") == "1" and "r1c_offline" not in state:
                time.sleep(1)
                continue
            if state.get("provisioned") and not started:
                runtime = spawn(
                    "runtime",
                    [
                        sys.executable,
                        "-m",
                        "uvicorn",
                        "agent_runtime.main:app",
                        "--no-access-log",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        "8001",
                    ],
                    base,
                )
                wait_ready("http://127.0.0.1:8001/health/ready", runtime)
                worker_env = {
                    **base,
                    "DATABASE_URL": base["DATABASE_URL"].replace(
                        "postgresql+asyncpg://", "postgresql+psycopg://", 1
                    ),
                    "WORKER_TENANT_ID": state["tenant_id"],
                    "WORKER_WORKSPACE_ID": state["workspace_id"],
                }
                key_name = (
                    "MODEL_GATEWAY_SECRET_MODEL_GATEWAY_"
                    + state["tenant_id"].replace("-", "_").upper()
                    + "_"
                    + state["workspace_id"].replace("-", "_").upper()
                    + "_GEMINI_LOCAL_KEY"
                )
                if "r1c_once" in state and os.environ.get("LOCAL_R1C_OFFLINE") != "1":
                    write_json("worker-routes.json", worker_routes(state, read_json("routes.json")))
                    worker_env.update(
                        RUN_R1C_TOKENIZER_DIR="",
                        MODEL_GATEWAY_CONFIG_PATH=str(DIRECTORY / "worker-routes.json"),
                    )
                elif "r1c_offline" in state:
                    pins = state["r1c_offline"]
                    if pins["model"] != "gemini-3.5-flash":
                        raise ValueError("Unexpected offline model")
                    worker_env.update(
                        RUN_R1C_AGENT_VERSION_ID=pins["agent_version_id"],
                        RUN_R1C_MODEL_CONFIG_ID=pins["model_id"],
                        RUN_R1C_TOKENIZER_DIR=str(DIRECTORY / "r1c-tokenizer"),
                    )
                worker_env[key_name] = dotenv_values(ROOT / ".env")["MODEL_LIVE_API_KEY"]
                spawn(
                    "worker",
                    [sys.executable, "-m", "jobs_worker.main", "--mode", "jobs"],
                    worker_env,
                )
                started = True
                write_json(
                    "host-status.json",
                    {
                        "phase": "ready",
                        "supervisor_pid": os.getpid(),
                        "url": ORIGIN
                        + f"/w/{state['workspace_id']}/runs?agent={state.get('r1c_once', state.get('r1c_offline', state))['agent_id']}",
                    },
                )
            time.sleep(1)
    finally:
        for child, stream in reversed(children):
            if child.poll() is None:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(child.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                else:
                    child.terminate()
                child.wait(timeout=15)
            stream.close()
        write_json("host-status.json", {"phase": "stopped"})


def finish_provision() -> None:
    """Set a new owned workspace's approved budget; never reset spent/reserved on restart."""
    state, values = read_json("state.json"), dotenv_values(ROOT / ".env")
    if state.get("owner_marker") != "enterprise-gemini-local-v1" or not state.get("workspace_id"):
        raise RuntimeError("Authenticated local workspace must be provisioned first")
    owner_url = (
        "postgresql://platform_owner:"
        + quote(values["POSTGRES_PASSWORD"], safe="")
        + "@127.0.0.1:15432/enterprise_agent_platform"
    )
    with psycopg.connect(owner_url) as conn:
        owner = conn.execute(
            "SELECT w.id FROM iam.workspaces w JOIN iam.memberships m ON (m.tenant_id,m.workspace_id)=(w.tenant_id,w.id) JOIN iam.users u ON u.id=m.user_id WHERE w.id=%s AND w.tenant_id=%s AND w.slug='gemini-local' AND m.role='owner' AND m.status='active' AND u.issuer=%s AND u.subject=%s",
            (state["workspace_id"], state["tenant_id"], ISSUER, state["realm_user_id"]),
        ).fetchone()
        if owner is None:
            raise RuntimeError("Local workspace ownership did not match the approved account")
        rows = conn.execute(
            "SELECT budget_limit_usd FROM ops.workspace_budgets WHERE tenant_id=%s AND workspace_id=%s",
            (state["tenant_id"], state["workspace_id"]),
        ).fetchall()
        if not rows:
            conn.execute(
                "INSERT INTO ops.workspace_budgets(tenant_id,workspace_id,budget_limit_usd,period_start,period_end) VALUES (%s,%s,0.10,now(),now()+interval '30 days')",
                (state["tenant_id"], state["workspace_id"]),
            )
        elif len(rows) != 1 or str(rows[0][0]) not in {"0.10", "0.10000000"}:
            raise RuntimeError("Existing local budget differs; refusing automatic reset/top-up")
    write_json("routes.json", profile(state["model_id"]))
    state["provisioned"] = True
    write_json("state.json", state)
    print("Provisioned local route and one 0.10 USD budget period; no provider call")


def provision() -> None:
    """Use the installed real browser for the OIDC/PKCE login flow."""
    browser_python = Path.home() / "AppData/Local/Programs/Python/Python313/python.exe"
    subprocess.run(
        [str(browser_python), str(ROOT / "scripts/local_gemini_browser.py"), "provision"],
        check=True,
    )
    finish_provision()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=["prepare", "infra", "status", "serve", "provision", "finish-provision", "stop"],
    )
    command = parser.parse_args().command
    if command == "prepare":
        prepare()
    elif command == "infra":
        compose("up", "-d")
    elif command == "serve":
        serve()
    elif command == "finish-provision":
        finish_provision()
    elif command == "provision":
        provision()
    elif command == "stop":
        (DIRECTORY / "stop").touch()
    else:
        compose("ps")


if __name__ == "__main__":
    main()
