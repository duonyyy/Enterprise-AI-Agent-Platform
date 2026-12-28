import test from "node:test";
import assert from "node:assert/strict";
import { RunEventParser, readRunEvent, advanceRunCursor, readEventCursor, RunStreamError,
  streamRetryDelay, SSE_FRAME_MAX_BYTES } from "../../src/run-events.ts";
import { RuntimeApiClient } from "../../src/runtime.ts";
import { ApiClientError } from "../../src/index.ts";

const run = "11111111-1111-4111-8111-111111111111";
const workspace = "22222222-2222-4222-8222-222222222222";
const event = { schemaVersion: "1.3", eventId: "33333333-3333-4333-8333-333333333333",
  runId: run, workspaceId: workspace, sequence: 1, type: "run.queued", timestamp: "2026-12-24T00:00:00Z", data: { status: "queued" } };
const wire = (value = event, id = String(value.sequence), type = value.type) => `id: ${id}\nevent: ${type}\ndata: ${JSON.stringify(value)}\n\n`;
const frame = () => ({ id: "1", event: event.type, data: JSON.stringify(event) });
const encoder = new TextEncoder();

test("SSE decodes UTF-8, CRLF/LF, comments and multiline data at every byte boundary", () => {
  // A comment can contain arbitrary UTF-8; data remains strictly canonical.
  const bytes = encoder.encode(`: Nghỉ 👩‍💻\r\n\r\nid: 1\r\nevent: run.queued\r\ndata: ${JSON.stringify(event).slice(0, -1)},\r\ndata: "traceId":"${"a".repeat(32)}"}\r\n\r\n`);
  for (let boundary = 0; boundary <= bytes.length; boundary++) {
    const parser = new RunEventParser();
    const frames = [...parser.push(bytes.slice(0, boundary)), ...parser.push(bytes.slice(boundary))];
    parser.finish(); assert.equal(frames.length, 1);
    assert.equal(readRunEvent(frames[0]!, workspace, run).sequence, 1);
  }
  const parser = new RunEventParser();
  assert.equal([...parser.push(encoder.encode(wire()))].length, 1);
});

test("Heartbeat and truncated frame never advance cursor; duplicate replay never regresses", () => {
  const parser = new RunEventParser();
  assert.deepEqual([...parser.push(encoder.encode(": keep-alive\n\nretry: 1500\n\n"))], []);
  assert.equal(parser.retryAfterMs, 1500);
  assert.deepEqual([...parser.push(encoder.encode(wire().slice(0, -1)))], []);
  parser.finish();
  const valid = readRunEvent(frame(), workspace, run);
  assert.equal(advanceRunCursor(0, valid), 1);
  assert.equal(advanceRunCursor(1, valid), 1);
  assert.equal(advanceRunCursor(2, valid), 2);
  assert.throws(() => advanceRunCursor(0, { ...valid, sequence: 2 }), /Run event connection stopped/);
});

test("Schema rejects mismatched framing, scope, hidden fields, data variants and unsafe sequences", () => {
  const invalid = [
    { ...frame(), id: event.eventId }, { ...frame(), id: "2" }, { ...frame(), event: "run.completed" },
    { ...frame(), data: "{" },
    ...[0, -1, 1.2, 9007199254740992, "1", null].map(sequence => ({ ...frame(), data: JSON.stringify({ ...event, sequence }) })),
    ...[{ runId: workspace }, { workspaceId: run }, { schemaVersion: "1.2" }, { eventId: "invalid" },
      { timestamp: "yesterday" }, { timestamp: "2026-02-30T00:00:00Z" }, { prompt: "must-not-render" }, { data: { status: "succeeded" } },
      { data: { status: "queued", text: "must-not-render" } }, { type: "run.unknown" }]
      .map(patch => ({ ...frame(), data: JSON.stringify({ ...event, ...patch }) })),
  ];
  for (const value of invalid) assert.throws(() => readRunEvent(value, workspace, run), RunStreamError);
  for (const cursor of ["01", "-1", "+1", "1.0", "1e3", " 1", event.eventId, "9007199254740992"]) {
    assert.throws(() => readEventCursor(cursor), RunStreamError);
  }
  assert.equal(readEventCursor("0"), 0); assert.equal(readEventCursor("9007199254740991"), Number.MAX_SAFE_INTEGER);
});

test("Transport error in HTTP 200 is distinct, has no id and cannot advance cursor", () => {
  const error = { event: "error", data: JSON.stringify({ code: "authorization_revoked", message: "private infrastructure canary" }) };
  assert.throws(() => readRunEvent(error, workspace, run), (failure: unknown) =>
    failure instanceof RunStreamError && failure.code === "authorization_revoked" && !failure.message.includes("canary"));
  assert.throws(() => readRunEvent({ ...error, id: "1" }, workspace, run), (failure: unknown) =>
    failure instanceof RunStreamError && failure.code === "event_invalid");
});

test("Oversized lines/comments/data and invalid UTF-8 fail boundedly", () => {
  for (const prefix of [":", "data:", "id:"]) {
    assert.throws(() => [...new RunEventParser().push(encoder.encode(prefix + "x".repeat(SSE_FRAME_MAX_BYTES)))], RunStreamError);
  }
  assert.throws(() => [...new RunEventParser().push(new Uint8Array([0xff]))], RunStreamError);
  const parser = new RunEventParser(); [...parser.push(new Uint8Array([0xf0]))];
  assert.throws(() => parser.finish(), RunStreamError);
  // The library's character-buffer cap alone cannot enforce the UTF-8 wire-byte cap.
  for (const bytes of [encoder.encode("data: " + "👩".repeat(5000)),
    encoder.encode(": small comment\r\n".repeat(1100) + wire())]) {
    assert.throws(() => [...new RunEventParser().push(bytes)], RunStreamError);
  }
});

test("The parse-only library never promotes ID-only blocks or retry hints to the run cursor", () => {
  const parser = new RunEventParser();
  assert.deepEqual([...parser.push(encoder.encode(`id: 999\n\nretry: invalid\n\n: comment\n\n`))], []);
  assert.equal(parser.retryAfterMs, undefined);
  const frames = [...parser.push(encoder.encode(wire()))];
  assert.equal(readRunEvent(frames[0]!, workspace, run).sequence, 1);
});

function client() {
  return new RuntimeApiClient({ async exchangeWorkspaceToken() {
    return { access_token: "owned-fixture-token", token_type: "bearer", expires_in: 60 };
  } });
}

test("Fetch stream uses only fixed proxy bearer/cursor and aborts while reading body", async (t) => {
  const scope = new AbortController(); let cancelled = false;
  const fetch = t.mock.method(globalThis, "fetch", async () => new Response(new ReadableStream({
    start(controller) { controller.enqueue(encoder.encode(wire())); }, cancel() { cancelled = true; },
  }), { headers: { "content-type": "text/event-stream" } }));
  let seen = 0;
  await assert.rejects(client().streamRunEvents(workspace, run, "0", scope.signal, async () => {
    seen++; scope.abort();
  }));
  assert.equal(seen, 1); assert.equal(cancelled, true);
  const [url, init] = fetch.mock.calls[0]!.arguments as unknown as [string, RequestInit];
  assert.equal(url, `/runtime-api/v1/runs/${run}/events`);
  assert.equal(new Headers(init.headers).get("last-event-id"), "0");
  assert.equal(new Headers(init.headers).get("authorization"), "Bearer owned-fixture-token");
  assert.equal(init.credentials, "omit"); assert.equal(init.cache, "no-store"); assert.equal(init.redirect, "error");
});

test("HTTP 200 terminal errors are surfaced and network EOF preserves incomplete frame", async (t) => {
  t.mock.method(globalThis, "fetch", async () => new Response('event: error\ndata: {"code":"backend_unavailable","message":"canary"}\n\n',
    { headers: { "Content-Type": "text/event-stream" } }));
  await assert.rejects(client().streamRunEvents(workspace, run, "0", new AbortController().signal, async () => assert.fail()),
    (failure: unknown) => failure instanceof RunStreamError && failure.code === "backend_unavailable");
});

test("Capacity response preserves bounded retry guidance without exposing server text", async (t) => {
  t.mock.method(globalThis, "fetch", async () => Response.json({ detail: { code: "stream_limit_reached", message: "canary" } },
    { status: 429, headers: { "retry-after": "5" } }));
  await assert.rejects(client().streamRunEvents(workspace, run, "0", new AbortController().signal, async () => assert.fail()),
    (failure: unknown) => failure instanceof ApiClientError && failure.status === 429
      && JSON.stringify(failure.body).includes('5000') && !JSON.stringify(failure).includes("canary"));
  assert.equal(streamRetryDelay(0, 5000, () => 0), 5000);
  assert.equal(streamRetryDelay(99, 0, () => 0), 16000);
});

test("A body idle deadline cancels the reader; 15-second JSON timeout is not the stream lifetime", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let cancelled = false;
  t.mock.method(globalThis, "fetch", async () => new Response(new ReadableStream({ cancel() { cancelled = true; } }),
    { headers: { "Content-Type": "text/event-stream" } }));
  const scope = new AbortController();
  const running = client().streamRunEvents(workspace, run, "0", scope.signal, async () => {});
  await Promise.resolve(); await Promise.resolve(); await Promise.resolve();
  t.mock.timers.tick(15_001);
  assert.equal(cancelled, false);
  const failed = assert.rejects(running, (failure: unknown) => failure instanceof RunStreamError && failure.code === "idle_timeout");
  t.mock.timers.tick(30_001);
  await failed;
  assert.equal(cancelled, true);
});
