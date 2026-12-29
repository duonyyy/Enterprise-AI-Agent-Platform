import test from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { once } from "node:events";
import { GET } from "../../src/app/runtime-api/v1/runs/[runId]/events/route.ts";

const runId = "11111111-1111-4111-8111-111111111111";

test("Stream proxy forwards bytes before upstream completes and destroys upstream on client cancel", async (t) => {
  let upstreamClosed: Promise<unknown> = Promise.resolve();
  const server = createServer((request, response) => {
    assert.equal(request.url, `/v1/runs/${runId}/events?last_event_id=7`);
    assert.equal(request.headers.authorization, "Bearer synthetic-only");
    assert.equal(request.headers.cookie, undefined);
    assert.equal(request.headers["accept-encoding"], "identity");
    upstreamClosed = once(response, "close");
    response.writeHead(200, { "Content-Type": "text/event-stream" });
    response.write(": connected\n\n");
  });
  server.listen(0, "127.0.0.1"); await once(server, "listening");
  t.after(() => { server.closeAllConnections(); server.close(); });
  const address = server.address(); assert.ok(address && typeof address === "object");
  const original = process.env.RUNTIME_API_URL;
  process.env.RUNTIME_API_URL = `http://127.0.0.1:${address.port}`;
  t.after(() => { if (original === undefined) delete process.env.RUNTIME_API_URL; else process.env.RUNTIME_API_URL = original; });
  const response = await GET(new Request(`http://studio.local/runtime-api/v1/runs/${runId}/events?last_event_id=7`, {
    headers: { Authorization: "Bearer synthetic-only", Cookie: "must-not-forward=1" },
  }), { params: Promise.resolve({ runId }) });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("Cache-Control"), "no-store, no-transform");
  const reader = response.body!.getReader();
  assert.equal(new TextDecoder().decode((await reader.read()).value), ": connected\n\n");
  await reader.cancel(); await upstreamClosed;
});

test("Stream proxy rejects caller URLs/token query and malformed run identity", async () => {
  for (const [id, query] of [["http://foreign.test", ""], [runId, "?token=secret"]]) {
    const response = await GET(new Request(`http://studio.local/events${query}`), { params: Promise.resolve({ runId: id! }) });
    assert.equal(response.status, 400);
    assert.equal(response.headers.get("Cache-Control"), "no-store");
  }
});
