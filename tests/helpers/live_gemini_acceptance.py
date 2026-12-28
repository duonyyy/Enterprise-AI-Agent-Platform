"""Opt-in one-shot relay for synthetic acceptance, never a production gateway.

No SDK retries, redirects, fallback, raw headers or credentials in evidence.
An exclusive durable marker consumes the generation permission BEFORE network I/O.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from agent_contracts.model_contracts import ModelMessage
from agent_runtime.llm.adapters.egress import PinnedEgressTransport
from agent_runtime.llm.adapters.gemini_tokens import (
    TEXT_FRAMING_RESERVE,
    count_tokens_url,
    text_count_payload,
)

MODEL = "gemini-3.5-flash-lite"
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/openai"
INPUT_RATE = Decimal("0.00000030")
OUTPUT_RATE = Decimal("0.00000250")
MAX_OUTPUT_TOKENS = 2048


def fingerprint(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class LiveGeminiProvider:
    COUNT_CALL_LIMIT = 12

    def __init__(self, evidence: Path, *, journal: Path | None = None):
        if os.environ.get("RUN_LIVE_MODEL_TESTS") != "1":
            raise RuntimeError("Live generation is not enabled for this invocation")
        if (
            os.environ.get("MODEL_LIVE_PROVIDER") != "gemini"
            or os.environ.get("MODEL_LIVE_MODEL") != MODEL
            or os.environ.get("MODEL_LIVE_BASE_URL", "").rstrip("/") != ENDPOINT
            or os.environ.get("MODEL_LIVE_MAX_CALLS") != "1"
        ):
            raise RuntimeError("Live provider does not match the approved Gemini scope")
        self.limit = Decimal(os.environ.get("MODEL_LIVE_MAX_USD", "0"))
        if not self.limit.is_finite() or not 0 < self.limit <= Decimal("0.10"):
            raise RuntimeError("Approved live budget must be positive and <=0.10 USD")
        self._key = os.environ.get("MODEL_LIVE_API_KEY", "")
        if not self._key:
            raise RuntimeError("Missing locally provisioned Gemini key")
        # Fixed across reruns of this authorization. Never delete/reset automatically.
        self.journal = (
            journal if journal is not None else Path(os.environ["STEP09A_LIVE_CALL_JOURNAL"])
        ).resolve()
        if self.journal.exists():
            raise RuntimeError("Generation permission already consumed; inspect its durable marker")
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        self.evidence = evidence
        self.calls = []
        self.counts = {}
        self.count_calls = 0
        self.summary = {"provider": "GEMINI_LIVE", "generation_calls": 0}
        self.guard = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size <= 65536:
                        raise ValueError()
                    body = json.loads(self.rfile.read(size))
                    auth = self.headers.get("Authorization", "").removeprefix("Bearer ")
                    auth = auth or self.headers.get("x-goog-api-key", "")
                    if not hmac.compare_digest(auth, outer._key):
                        raise ValueError()
                    status, response = outer.forward(self.path, body)
                except Exception:  # noqa: BLE001 -- never expose credential-bearing request objects
                    # Deliberately no repr/traceback: request objects contain secrets.
                    status, response = 502, b'{"error":{"code":"live_acceptance_denied"}}'
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                try:
                    self.wfile.write(response)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1beta/openai"

    def forward(self, path, body):
        is_count = path == f"/v1beta/models/{MODEL}:countTokens"
        if not is_count and path != "/v1beta/openai/chat/completions":
            raise ValueError("Unapproved live path")
        if is_count:
            with self.guard:
                if self.count_calls >= self.COUNT_CALL_LIMIT:
                    raise ValueError("Token counting limit exhausted")
                self.count_calls += 1
            if body.get("generateContentRequest", {}).get("model") != f"models/{MODEL}":
                raise ValueError("Counting model mismatch")
        else:
            if (
                body.get("model") != MODEL
                or body.get("stream") is not False
                or type(body.get("max_tokens")) is not int
                or not 1 <= body["max_tokens"] <= MAX_OUTPUT_TOKENS
                or set(body) - {"model", "stream", "messages", "max_tokens"}
            ):
                raise ValueError("Generation payload outside approved scope")
            messages = [ModelMessage.model_validate(m) for m in body["messages"]]
            measured = self.counts.get(fingerprint(text_count_payload(messages, MODEL)))
            if measured is None or measured > 8192:
                raise ValueError("Exact generation input has not been counted")
            worst = measured * INPUT_RATE + body["max_tokens"] * OUTPUT_RATE
            if worst > self.limit:
                raise ValueError("Generation would exceed approved budget")
            with self.guard:
                with self.journal.open("x", encoding="utf8") as marker:
                    json.dump(
                        {
                            "generation_permission_consumed": True,
                            "model": MODEL,
                            "request_sha256": fingerprint(body),
                            "reserved_max_usd": str(worst),
                        },
                        marker,
                    )
                    marker.flush()
                    os.fsync(marker.fileno())
                self.calls.append(body)
                self.summary.update(generation_calls=1, reserved_max_usd=str(worst))
                self.write_summary()

        async def request():
            count_url = count_tokens_url(ENDPOINT, MODEL)
            async with httpx.AsyncClient(
                transport=PinnedEgressTransport([ENDPOINT], exact_endpoints=[count_url]),
                follow_redirects=False,
                trust_env=False,
                timeout=45,
            ) as client:
                response = await client.post(
                    count_url if is_count else ENDPOINT + "/chat/completions",
                    json=body,
                    headers={"x-goog-api-key": self._key}
                    if is_count
                    else {"Authorization": "Bearer " + self._key},
                )
                return response

        try:
            response = asyncio.run(request())
        except Exception:
            self.summary["transport_outcome"] = "unknown_no_retry"
            self.write_summary()
            raise
        if is_count and response.status_code == 200:
            count = response.json().get("totalTokens")
            if type(count) is not int or count < 0:
                raise ValueError("Invalid token count")
            self.counts[fingerprint(body)] = count + TEXT_FRAMING_RESERVE
        elif not is_count:
            self.summary["http_status"] = response.status_code
            if response.status_code == 200:
                data = response.json()
                self.summary.update(returned_model=data.get("model"), usage=data.get("usage"))
                self.summary["answer"] = (
                    data.get("choices", [{}])[0].get("message", {}).get("content")
                )
                self.summary["finish_reason"] = data.get("choices", [{}])[0].get("finish_reason")
                # Synthetic fixture response only; deliberately exclude HTTP headers.
                (self.evidence / "provider-response.json").write_text(
                    json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8"
                )
            self.write_summary()
        return response.status_code, response.content

    def write_summary(self):
        self.summary["count_tokens_calls"] = self.count_calls
        (self.evidence / "live-provider-summary.json").write_text(
            json.dumps(self.summary, ensure_ascii=False, indent=2), encoding="utf8"
        )

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.write_summary()
        self._key = ""
