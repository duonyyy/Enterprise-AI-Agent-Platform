import test from "node:test";
import assert from "node:assert/strict";
import { RuntimeApiClient, isRunTerminal, runPath } from "../../src/runtime.ts";
import { ApiClientError } from "../../src/index.ts";

const run = "11111111-1111-4111-8111-111111111111";
const version = "22222222-2222-4222-8222-222222222222";
const intent = { workspace_id: "workspace-A", agent_version_id: version, inputs: { question: "Nghỉ phép?" } };
const acceptance = { run_id: run, agent_version_id: version, conversation_id: null, status: "queued", replayed: false, execution_available: true };

test("Runtime sends exchanged bearer only to the fixed proxy, omits cookies and projects the request", async (t) => {
  const exchanges: string[] = [];
  const client = new RuntimeApiClient({ async exchangeWorkspaceToken(workspace) {
    exchanges.push(workspace); return { access_token: "fixture-runtime", token_type: "bearer", expires_in: 60 };
  } });
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json(acceptance, { status: 202 }));
  await client.startRun({ ...intent, hidden: "never-forward" } as typeof intent, "same-key", new AbortController().signal);
  assert.deepEqual(exchanges, [intent.workspace_id]);
  const [url, init] = fetch.mock.calls[0]?.arguments as unknown as [string, RequestInit];
  assert.equal(url, "/runtime-api/v1/runs");
  assert.equal(init.credentials, "omit"); assert.equal(init.redirect, "error"); assert.equal(init.cache, "no-store");
  assert.equal(new Headers(init.headers).get("Authorization"), "Bearer fixture-runtime");
  assert.equal(new Headers(init.headers).get("Idempotency-Key"), "same-key");
  assert.deepEqual(JSON.parse(String(init.body)), intent);
});

test("Lost acceptance can be replayed with the exact key/body and a fresh token", async (t) => {
  let exchanges = 0;
  const client = new RuntimeApiClient({ async exchangeWorkspaceToken() {
    exchanges++; return { access_token: `fixture-${exchanges}`, token_type: "Bearer", expires_in: 60 };
  } });
  const seen: RequestInit[] = [];
  t.mock.method(globalThis, "fetch", async (_url: string, init: RequestInit) => {
    seen.push(init);
    if (seen.length === 1) throw new TypeError("Owned lost ACK");
    return Response.json({ ...acceptance, replayed: true }, { status: 202 });
  });
  const signal = new AbortController().signal;
  await assert.rejects(client.startRun(intent, "unchanged", signal));
  assert.equal((await client.startRun(intent, "unchanged", signal)).replayed, true);
  assert.equal(seen.length, 2); assert.equal(exchanges, 2);
  assert.equal(seen[0]?.body, seen[1]?.body);
  for (const init of seen) assert.equal(new Headers(init.headers).get("Idempotency-Key"), "unchanged");
});

test("Scope abort during token exchange prevents Runtime dispatch", async (t) => {
  const controller = new AbortController();
  const client = new RuntimeApiClient({ async exchangeWorkspaceToken() {
    controller.abort(); return { access_token: "must-not-dispatch", token_type: "bearer", expires_in: 60 };
  } });
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json(acceptance));
  await assert.rejects(client.startRun(intent, "key", controller.signal));
  assert.equal(fetch.mock.callCount(), 0);
});

test("Result projection rejects wrong run and strips uncontracted source/prompt fields", async (t) => {
  const client = new RuntimeApiClient({ async exchangeWorkspaceToken() {
    return { access_token: "fixture", token_type: "bearer", expires_in: 60 };
  } });
  const value = { run_id: run, status: "succeeded", outcome: "answer", finished_at: "2026-12-23T00:00:00Z",
    output: { text: "<script>untrusted()</script>", hidden_prompt: "hidden", citations: ["invented"] }, checkpoint: "hidden" };
  t.mock.method(globalThis, "fetch", async () => Response.json(value));
  const result = await client.getResult("workspace-A", run, new AbortController().signal);
  assert.deepEqual(result.output, { text: value.output.text });
  assert.equal("checkpoint" in result, false);
  await assert.rejects(client.getResult("workspace-A", version, new AbortController().signal), /Invalid run result/);
});

test("Cancellation reports the server outcome, including a success that won the race", async (t) => {
  const client = new RuntimeApiClient({ async exchangeWorkspaceToken() {
    return { access_token: "fixture", token_type: "bearer", expires_in: 60 };
  } });
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({ run_id: run, status: "succeeded", changed: false, disposition: "already_terminal" }));
  assert.equal((await client.cancelRun("ws", run, new AbortController().signal)).status, "succeeded");
  const [url, init] = fetch.mock.calls[0]?.arguments as unknown as [string, RequestInit];
  assert.equal(url, `/runtime-api/v1/runs/${run}/cancel`); assert.equal(init.body, "{}");
});

test("Content denial is surfaced; there is no stale result fallback or automatic resubmit", async (t) => {
  const client = new RuntimeApiClient({ async exchangeWorkspaceToken() {
    return { access_token: "fixture", token_type: "bearer", expires_in: 60 };
  } });
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({ detail: { code: "run_not_found" } }, { status: 404 }));
  await assert.rejects(client.getResult("ws", run, new AbortController().signal),
    (error: unknown) => error instanceof ApiClientError && error.status === 404);
  assert.equal(fetch.mock.callCount(), 1);
  assert.throws(() => runPath("https://foreign.example/path"));
  assert.equal(isRunTerminal("queued"), false); assert.equal(isRunTerminal("cancelled"), true);
});

test("Backend source descriptors round trip exact version/hash/Unicode locators; fabricated descriptors fail", async (t) => {
  const client = new RuntimeApiClient({ async exchangeWorkspaceToken() {
    return { access_token: "fixture", token_type: "bearer", expires_in: 60 };
  } });
  const source = { base_id: run, document_id: version, document_version_id: run, chunk_id: version,
    content_sha256: "a".repeat(64), normalized_sha256: "b".repeat(64), normalized_text_sha256: "c".repeat(64),
    source_trust: "untrusted", locators: [{ kind: "normalized_span", start: 5, end: 12, artifact_sha256: "c".repeat(64) }] };
  const payload = { run_id: run, status: "succeeded", outcome: "answer", output: { text: "Nghỉ phép 👩‍💻", sources: [source] }, finished_at: "2026-12-23T00:00:00Z" };
  t.mock.method(globalThis, "fetch", async () => Response.json(payload));
  const result = await client.getResult("ws", run, new AbortController().signal);
  assert.deepEqual(result.output.sources, [source]);
  payload.output.sources[0] = { ...source, document_version_id: "model-invented-version" };
  await assert.rejects(client.getResult("ws", run, new AbortController().signal), /Invalid run ID/);
});
