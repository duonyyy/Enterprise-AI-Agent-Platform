import test from "node:test";
import assert from "node:assert/strict";
import {
  ControlApiClientV2,
  ApiClientError,
} from "../../src/index.ts";

test("Knowledge sends multipart without overriding the browser boundary and reconciles with the same key", async (t) => {
  const client = new ControlApiClientV2({ baseUrl: "http://fixture" });
  const receipt = { schema_version: "1.0", receipt_phase: "accepted" };
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json(receipt));
  const file = new File(["Nghỉ phép"], "fixture.txt", { type: "text/plain" });
  const metadata = {
    title: "Nghỉ phép",
    filename: file.name,
    declared_mime: "text/plain",
    checksum_sha256: "a".repeat(64),
    size_bytes: file.size,
  };
  const key = "fixture-upload-intent";
  const prefix = "http://fixture/v1/workspaces/ws/knowledge";

  await client.uploadKnowledgeDocument("ws", { baseId: "base" }, key, metadata, file);
  await client.lookupKnowledgeUpload("ws", "base", key);

  const [upload, lookup] = fetch.mock.calls;
  assert.ok(upload && lookup);
  const [url, init] = upload.arguments as unknown as [string, RequestInit];
  assert.equal(url, `${prefix}/bases/base/documents`);
  assert.equal(init.credentials, "same-origin");
  assert.equal(new Headers(init.headers).has("Content-Type"), false);
  assert.equal(new Headers(init.headers).get("Idempotency-Key"), key);
  assert.ok(init.body instanceof FormData);
  const part = init.body.get("metadata");
  assert.ok(part instanceof Blob);
  assert.equal(part.type, "application/json");
  assert.deepEqual(JSON.parse(await part.text()), metadata);
  assert.equal(await (init.body.get("file") as File).text(), "Nghỉ phép");
  const [lookupUrl, lookupInit] = lookup.arguments as unknown as [string, RequestInit];
  assert.equal(lookupUrl, `${prefix}/bases/base/upload-receipt`);
  assert.equal(new Headers(lookupInit.headers).get("Idempotency-Key"), key);
});

test("Knowledge keeps the preview ETag verbatim and preserves exact source identity", async (t) => {
  const client = new ControlApiClientV2({ baseUrl: "http://fixture" });
  const fetch = t.mock.method(globalThis, "fetch", async (url: string) => {
    if (url.includes("/preview")) return Response.json({ revision: 2 }, { headers: { ETag: '"r2"' } });
    if (url.endsWith("/publish")) return Response.json({ detail: { code: "revision_stale" } }, { status: 412 });
    return Response.json({ text: "Nghỉ phép" });
  });
  const { etag } = await client.reviewKnowledgeVersion("ws", "version", 0);
  assert.equal(etag, '"r2"');
  await assert.rejects(
    client.publishKnowledgeVersion("ws", "version", etag),
    (error: unknown) => error instanceof ApiClientError && error.status === 412 && error.errorCode === "revision_stale",
  );
  await client.openKnowledgeSource("ws", { document_version_id: "old/version", chunk_id: "chunk&2" });
  const publish = fetch.mock.calls[1];
  assert.ok(publish);
  const [, init] = publish.arguments as unknown as [string, RequestInit];
  assert.equal(new Headers(init.headers).get("If-Match"), etag);
  assert.equal(init.body, "{}");
  assert.match(String(fetch.mock.calls[2]?.arguments[0]), /old%2Fversion\/source\?chunk_id=chunk%262$/);
  assert.equal(fetch.mock.callCount(), 3);
});
