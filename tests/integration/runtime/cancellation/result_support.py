"""Owned TCP fixtures for 07-D; all model responses are controlled protocol data."""

import json
import os
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg

from tests.integration.runtime.events.test_streaming import _spawn_event_uvicorn
from tests.integration.runtime.execution.test_admission import (
    _mint_runtime_jwt,
    _register_redis_session,
    _stop_proc,
)
from tests.integration.runtime.recovery.receipt_commit_relay import CommitAckRelay
from tests.integration.runtime.recovery.test_worker_recovery import seed_worker


def record_owned(kind, phase, **metadata):
    target = os.environ.get("STEP07D_OWNERSHIP_FILE")
    if target:
        with Path(target).open("a", encoding="utf8") as stream:
            stream.write(json.dumps({"kind": kind, "phase": phase, **metadata}) + "\n")


class ControlledProvider:
    def __init__(self, outcome="answer", hold=False):
        self.calls = []
        self.received = threading.Event()
        self.release = threading.Event()
        if not hold:
            self.release.set()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.calls.append(body)
                outer.received.set()
                if not outer.release.wait(20):
                    return
                message = {"role": "assistant", "content": "Controlled answer."}
                reason = "stop"
                if outcome == "refusal":
                    message = {
                        "role": "assistant",
                        "content": None,
                        "refusal": "Controlled refusal.",
                    }
                elif outcome == "tool_calls":
                    reason = "tool_calls"
                    message["tool_calls"] = [
                        {
                            "id": "fixture",
                            "type": "function",
                            "function": {"name": "forbidden", "arguments": "{}"},
                        }
                    ]
                elif outcome in ("length", "error"):
                    reason = outcome
                payload = {
                    "model": body["model"],
                    "choices": [{"message": message, "finish_reason": reason}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                }
                if outcome == "unknown_usage":
                    payload.pop("usage")
                if outcome == "invalid_schema":
                    payload["choices"] = []
                raw = json.dumps(payload).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class TerminalCommitAckRelay(CommitAckRelay):
    """Drop ACK only on the connection that actually writes terminal success."""

    def __init__(self, host, port, *, hold_ack=False):
        self.terminals = set()
        self.guard = threading.Lock()
        self.commit_observed = threading.Event()
        self.release_ack = threading.Event()
        if not hold_ack:
            self.release_ack.set()
        super().__init__(host, port)

    def should_drop(self, source):
        with self.guard:
            selected = self.armed.is_set() and source in self.terminals
        if selected:
            self.commit_observed.set()
            if not self.release_ack.wait(10):
                raise TimeoutError("Owned terminal ACK barrier was not released")
        return selected

    def close(self):
        self.release_ack.set()
        super().close()

    def pipe(self, source, target):
        if source.getpeername() == self.target:
            return super().pipe(source, target)
        pending = b""
        try:
            while not self.stopped.is_set():
                data = source.recv(65536)
                if not data:
                    break
                pending = (pending + data)[-65536:]
                if b"UPDATE runtime.runs SET status='succeeded'" in pending:
                    with self.guard:
                        self.terminals.add(target)
                target.sendall(data)
        except OSError:
            return


@contextmanager
def journey(
    database,
    services,
    directory,
    *,
    outcome="answer",
    hold=False,
    inputs=None,
    execution_configured=False,
):
    provider = ControlledProvider(outcome, hold)
    proc = log = None
    try:
        packet, data = seed_worker(database, services, directory, provider)
        with psycopg.connect(database["owner_url"]) as conn:
            version, conversation = conn.execute(
                "SELECT agent_version_id,conversation_id FROM runtime.runs WHERE id=%s",
                (data["run"],),
            ).fetchone()
        sid = str(uuid4())
        _register_redis_session(data["redis"], session_id=sid, user_id=data["user"])
        token = _mint_runtime_jwt(
            user_id=data["user"],
            tenant_id=data["tenant"],
            workspace_id=data["workspace"],
            session_id=sid,
            roles=["developer"],
            scopes=["run:read", "run:start"],
        )
        proc, port, log = _spawn_event_uvicorn(
            app_url=database["app_url"],
            redis_url=data["redis"],
            log_path=directory / "api.log",
            extra_env={
                "S3_ENDPOINT": data["objects"]["endpoint"],
                "S3_ACCESS_KEY": data["objects"]["access_key"],
                "S3_SECRET_KEY": data["objects"]["secret_key"],
                "S3_BUCKET": data["objects"]["bucket"],
                "RUN_EXECUTION_GRANTS_ENABLED": "true",
                "RUN_EXECUTION_KEY": Path(data["key"]).read_bytes().hex(),
                "MODEL_GATEWAY_CONFIG_PATH": data["routes"],
                "MODEL_GATEWAY_ALLOW_LOCAL_ENDPOINTS": "true",
                "RUN_WORKER_EXECUTION_ENABLED": "true" if execution_configured else "false",
                "QDRANT_HEALTH_URL": "http://127.0.0.1:1/healthz",
            },
        )
        record_owned("runtime_api", "started", pid=proc.pid, port=port)
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            headers={"Authorization": "Bearer " + token},
            trust_env=False,
            timeout=10,
        ) as client:
            assert client.post(f"/v1/runs/{data['run']}/cancel", json={}).status_code == 200
            data["admission_key"] = str(uuid4())
            data["admission_request"] = {
                "workspace_id": data["workspace"],
                "agent_version_id": str(version),
                "conversation_id": str(conversation),
                "inputs": inputs if inputs is not None else {"prompt": "Controlled user data"},
            }
            response = client.post(
                "/v1/runs",
                headers={"Idempotency-Key": data["admission_key"]},
                json=data["admission_request"],
            )
            assert response.status_code == 202, response.status_code
            data["run"] = response.json()["run_id"]
            data["sid"] = sid
            with psycopg.connect(database["owner_url"]) as conn:
                data["job"] = str(
                    conn.execute(
                        "SELECT id FROM runtime.jobs WHERE run_id=%s", (data["run"],)
                    ).fetchone()[0]
                )
            packet.write_text(json.dumps(data))
            yield packet, data, client, provider
    finally:
        _stop_proc(proc, log)
        if proc is not None:
            record_owned("runtime_api", "closed", pid=proc.pid, exit_code=proc.poll())
        provider.close()


def assert_inactive_output(database, data, status):
    with psycopg.connect(database["owner_url"]) as conn:
        assert conn.execute(
            "SELECT status,output_ref,output_message_id FROM runtime.runs WHERE id=%s",
            (data["run"],),
        ).fetchone() == (status, None, None)
        assert conn.execute(
            "SELECT count(*) FROM runtime.messages WHERE run_id=%s", (data["run"],)
        ).fetchone() == (0,)
