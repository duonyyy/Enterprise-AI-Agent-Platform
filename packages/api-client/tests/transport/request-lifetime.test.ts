import test, { type TestContext } from "node:test";
import assert from "node:assert/strict";
import { getEventListeners, once } from "node:events";
import { createServer, type RequestListener, type ServerResponse } from "node:http";
import { ApiClientError, ControlApiClientV2 } from "../../src/index.ts";

const isAbort = (error: unknown): boolean => error instanceof Error && error.name === "AbortError";

async function fixture(t: TestContext, handler: RequestListener) {
  const server = createServer(handler);
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  t.after(async () => {
    server.closeAllConnections();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });
  const address = server.address();
  assert.ok(address && typeof address === "object");
  const baseUrl = `http://127.0.0.1:${address.port}`;
  return { baseUrl, client: new ControlApiClientV2({ baseUrl, autoRefreshOn401: false }) };
}

function watchJsonRead(t: TestContext): Promise<void> {
  const started = Promise.withResolvers<void>();
  const fetchRequest = globalThis.fetch;
  t.mock.method(globalThis, "fetch", async (...args: Parameters<typeof fetch>) => {
    const response = await fetchRequest(...args);
    const read = response.json.bind(response);
    t.mock.method(response, "json", () => { started.resolve(); return read(); });
    return response;
  });
  return started.promise;
}

test("completed requests do not retain caller abort listeners", async (t) => {
  const scope = new AbortController();
  t.after(() => scope.abort());
  const listeners = getEventListeners(scope.signal, "abort").length;
  t.mock.method(globalThis, "fetch", async () => Response.json({ fixture: true }));
  const client = new ControlApiClientV2({ baseUrl: "http://fixture.invalid" });

  for (let request = 0; request < 3; request++) {
    await client.getKnowledgeBase("workspace", "base", scope.signal);
  }

  assert.equal(getEventListeners(scope.signal, "abort").length, listeners);
  assert.equal(scope.signal.aborted, false);
});

test("failed requests do not retain caller abort listeners", async (t) => {
  const scope = new AbortController();
  t.after(() => scope.abort());
  const listeners = getEventListeners(scope.signal, "abort").length;
  let malformed = false;
  t.mock.method(globalThis, "fetch", async () => malformed
    ? new Response("{")
    : Response.json({ detail: "fixture outage" }, { status: 503 }));
  const client = new ControlApiClientV2({ baseUrl: "http://fixture.invalid" });

  await assert.rejects(client.getKnowledgeBase("workspace", "base", scope.signal), ApiClientError);
  malformed = true;
  await assert.rejects(client.getKnowledgeBase("workspace", "base", scope.signal), SyntaxError);

  assert.equal(getEventListeners(scope.signal, "abort").length, listeners);
  assert.equal(scope.signal.aborted, false);
});

test("an already aborted caller sends no HTTP request", { timeout: 5000 }, async (t) => {
  let requests = 0;
  const { client } = await fixture(t, (_request, response) => {
    requests++;
    response.end("{}");
  });
  const scope = new AbortController();
  scope.abort();

  await assert.rejects(client.getKnowledgeBase("workspace", "base", scope.signal), isAbort);

  assert.equal(requests, 0);
});

test("caller cancellation closes an HTTP request awaiting headers", { timeout: 5000 }, async (t) => {
  const arrived = Promise.withResolvers<void>();
  let closed: Promise<unknown> = Promise.resolve();
  const { client } = await fixture(t, (_request, response) => {
    closed = once(response, "close");
    arrived.resolve();
  });
  const scope = new AbortController();
  t.after(() => scope.abort());
  const rejected = assert.rejects(client.getKnowledgeBase("workspace", "base", scope.signal), isAbort);

  await arrived.promise;
  scope.abort();
  await rejected;
  await closed;
});

test("caller cancellation interrupts JSON body reading and closes upstream", { timeout: 5000 }, async (t) => {
  let closed: Promise<unknown> = Promise.resolve();
  const { client } = await fixture(t, (_request, response) => {
    closed = once(response, "close");
    response.writeHead(200, { "Content-Type": "application/json" });
    response.write('{"fixture":');
  });
  const reading = watchJsonRead(t);
  const scope = new AbortController();
  t.after(() => scope.abort());
  const rejected = assert.rejects(client.getKnowledgeBase("workspace", "base", scope.signal), isAbort);

  await reading;
  scope.abort();
  await rejected;
  await closed;
});

test("request timeout aborts pending headers without aborting the caller", { timeout: 5000 }, async (t) => {
  const { baseUrl } = await fixture(t, () => {});
  const client = new ControlApiClientV2({ baseUrl, timeoutMs: 100, autoRefreshOn401: false });
  const scope = new AbortController();
  t.after(() => scope.abort());

  await assert.rejects(client.getKnowledgeBase("workspace", "base", scope.signal), isAbort);

  assert.equal(scope.signal.aborted, false);
  assert.equal(getEventListeners(scope.signal, "abort").length, 0);
});

test("body timeout closes upstream and leaves the caller usable for a later request", { timeout: 5000 }, async (t) => {
  let requests = 0;
  let closed: Promise<unknown> = Promise.resolve();
  const { baseUrl } = await fixture(t, (_request, response) => {
    requests++;
    response.writeHead(200, { "Content-Type": "application/json" });
    if (requests === 1) {
      closed = once(response, "close");
      response.write('{"fixture":');
    } else response.end('{"fixture":true}');
  });
  const reading = watchJsonRead(t);
  const client = new ControlApiClientV2({ baseUrl, timeoutMs: 500, autoRefreshOn401: false });
  const scope = new AbortController();
  t.after(() => scope.abort());
  const rejected = assert.rejects(client.getKnowledgeBase("workspace", "base", scope.signal), isAbort);

  await reading;
  await rejected;
  await closed;
  assert.equal(scope.signal.aborted, false);
  assert.deepEqual(await client.getKnowledgeBase("workspace", "base", scope.signal), { fixture: true });
  assert.equal(requests, 2);
  assert.equal(getEventListeners(scope.signal, "abort").length, 0);
});

test("a completed response clears its request timeout", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  let requestSignal: AbortSignal | null | undefined;
  t.mock.method(globalThis, "fetch", async (_url: unknown, init?: RequestInit) => {
    requestSignal = init?.signal;
    return Response.json({ fixture: true });
  });
  const scope = new AbortController();
  const client = new ControlApiClientV2({ baseUrl: "http://fixture.invalid", timeoutMs: 100 });

  await client.getKnowledgeBase("workspace", "base", scope.signal);
  t.mock.timers.tick(101);

  assert.ok(requestSignal);
  assert.equal(requestSignal.aborted, false);
  assert.equal(scope.signal.aborted, false);
});

test("caller cancellation during refresh cannot revive the protected request", { timeout: 5000 }, async (t) => {
  const refresh = Promise.withResolvers<ServerResponse>();
  let protectedRequests = 0;
  const { baseUrl } = await fixture(t, (request, response) => {
    if (request.url === "/v1/auth/refresh") refresh.resolve(response);
    else {
      protectedRequests++;
      response.writeHead(401, { "Content-Type": "application/json" });
      response.end('{"detail":"fixture session expired"}');
    }
  });
  const client = new ControlApiClientV2({ baseUrl });
  const scope = new AbortController();
  t.after(() => scope.abort());
  const rejected = assert.rejects(client.getKnowledgeBase("workspace", "base", scope.signal), isAbort);

  const response = await refresh.promise;
  scope.abort();
  response.writeHead(200, { "Content-Type": "application/json" });
  response.end('{"status":"refreshed"}');
  await rejected;

  assert.equal(protectedRequests, 1);
});
