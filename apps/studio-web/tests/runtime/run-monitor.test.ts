import test from "node:test";
import assert from "node:assert/strict";
import { monitorRun, type RunConnection } from "../../src/features/runs/run-monitor.ts";
import { ApiClientError } from "../../../../packages/api-client/src/index.ts";
import { RunStreamError, type RunMetadataResponse, type RunEvent } from "../../../../packages/api-client/src/runtime.ts";

const runId = "11111111-1111-4111-8111-111111111111";
const workspaceId = "22222222-2222-4222-8222-222222222222";
const metadata = (status: RunMetadataResponse["status"] = "running") => ({ run_id: runId, status } as RunMetadataResponse);
const event = (sequence: number) => ({ sequence, type: "run.started" } as RunEvent);
const flush = async () => { for (let index = 0; index < 30; index++) await Promise.resolve(); };
function fixture() {
  const controller = new AbortController();
  const cursor = { sequence: 0 };
  const snapshots: string[] = [], failures: string[] = [], states: RunConnection[] = [];
  return { controller, cursor, snapshots, failures, states, options: {
    workspaceId, runId, signal: controller.signal, cursor,
    snapshot: (value: RunMetadataResponse) => { snapshots.push(value.status); },
    clear: (reason: string) => { failures.push(reason); }, connection: (state: RunConnection) => { states.push(state); },
  } };
}

test("EOF reconnects from the processed cursor, deduplicates replay, and never progresses across a gap", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const f = fixture(); const seen: string[] = []; let connections = 0;
  const running = monitorRun({ ...f.options, client: {
    async getRun() { return metadata(); }, async getResult() { assert.fail(); },
    async streamRunEvents(_workspace, _run, cursor, _signal, apply, connected) {
      seen.push(cursor); connections++; connected?.();
      if (connections === 1) await apply(event(1));
      else { await apply(event(1)); await apply(event(3)); }
    },
  } });
  await flush(); assert.equal(f.cursor.sequence, 1);
  t.mock.timers.tick(1000); await flush(); await running;
  assert.deepEqual(seen, ["0", "1"]); assert.equal(f.cursor.sequence, 1);
  assert.equal(f.snapshots.length, 3); // initial, event 1, EOF; replay does not apply.
  assert.match(f.failures[0]!, /không liên tục/);
});

test("Normal EOF automatic retries are bounded", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const f = fixture(); let connections = 0;
  const running = monitorRun({ ...f.options, client: {
    async getRun() { return metadata(); }, async getResult() { assert.fail(); },
    async streamRunEvents() { connections++; },
  } });
  for (let tick = 0; tick < 7; tick++) { await flush(); t.mock.timers.tick(60_000); }
  await running;
  assert.equal(connections, 6); assert.match(f.failures[0]!, /hết số lần/);
});

test("Aborting a view removes its pending reconnect and late event cannot apply", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const f = fixture(); let connections = 0;
  const running = monitorRun({ ...f.options, client: {
    async getRun() { return metadata(); }, async getResult() { assert.fail(); },
    async streamRunEvents() { connections++; },
  } });
  await flush(); f.controller.abort(); await running;
  t.mock.timers.tick(60_000); await flush();
  assert.equal(connections, 1); assert.deepEqual(f.failures, []);
});

test("Revoked, auth outage and integrity errors stop without fallback or stale content", async () => {
  for (const failure of [new RunStreamError("authorization_revoked"), new RunStreamError("backend_unavailable"),
    new RunStreamError("event_invalid"), new ApiClientError(403, "Denied"), new ApiClientError(503, "Unavailable")]) {
    const f = fixture(); let connections = 0, reads = 0;
    await monitorRun({ ...f.options, client: {
      async getRun() { reads++; return metadata(); }, async getResult() { assert.fail(); },
      async streamRunEvents() { connections++; throw failure; },
    } });
    assert.equal(connections, 1); assert.equal(reads, 1); assert.equal(f.failures.length, 1);
    assert.equal(f.states.at(-1), "paused");
  }
});

test("409/410 reconcile metadata, do not reset cursor and disclose incomplete history", async () => {
  for (const status of [409, 410]) {
    const f = fixture(); f.cursor.sequence = 12; let reads = 0, results = 0;
    await monitorRun({ ...f.options, client: {
      async getRun() { reads++; return metadata(reads === 1 ? "running" : "succeeded"); },
      async getResult() { results++; assert.fail(); },
      async streamRunEvents() { throw new ApiClientError(status, "Cursor conflict", { detail: { code: status === 409 ? "cursor_ahead" : "history_pruned" } }); },
    } });
    assert.equal(reads, 2); assert.equal(results, 0); assert.equal(f.cursor.sequence, 12);
    assert.match(f.failures[0]!, status === 410 ? /không đầy đủ/ : /Con trỏ/);
  }
});

test("A result-not-available conflict is not mislabeled as a cursor or history failure", async () => {
  const f = fixture(); let reads = 0;
  await monitorRun({ ...f.options, client: {
    async getRun() { return metadata(++reads === 1 ? "running" : "succeeded"); },
    async getResult() { throw new ApiClientError(409, "Result pending", { detail: { code: "run_result_unavailable" } }); },
    async streamRunEvents(_workspace, _run, _cursor, _signal, apply) { await apply(event(1)); },
  } });
  assert.equal(f.cursor.sequence, 0);
  assert.equal(f.failures.length, 1);
  assert.doesNotMatch(f.failures[0]!, /Con trỏ|lịch sử/);
});

test("Token expiry and capacity retry require current authority and preserve cursor/guidance", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const f = fixture(); let streams = 0;
  const running = monitorRun({ ...f.options, client: {
    async getRun() { return metadata(); }, async getResult() { assert.fail(); },
    async streamRunEvents(_workspace, _run, cursor) {
      assert.equal(cursor, "0"); streams++;
      if (streams === 1) throw new RunStreamError("authorization_expired");
      if (streams === 2) throw new ApiClientError(429, "Capacity", { detail: { retryAfterMs: 5000 } });
      throw new ApiClientError(401, "Parent expired");
    },
  } });
  await flush(); t.mock.timers.tick(1000); await flush(); assert.equal(streams, 2);
  t.mock.timers.tick(4999); await flush(); assert.equal(streams, 2);
  t.mock.timers.tick(1); await flush(); await running;
  assert.equal(streams, 3); assert.match(f.failures[0]!, /hết hạn/);
});

test("A late A response after scope abort cannot publish data or advance an old cursor", async () => {
  const f = fixture(); let release: (value: RunMetadataResponse) => void = () => {};
  const pending = new Promise<RunMetadataResponse>(resolve => { release = resolve; });
  const running = monitorRun({ ...f.options, client: {
    async getRun() { return pending; }, async getResult() { assert.fail(); }, async streamRunEvents() { assert.fail(); },
  } });
  f.controller.abort(); release(metadata("succeeded")); await running;
  assert.deepEqual(f.snapshots, []); assert.deepEqual(f.failures, []); assert.equal(f.cursor.sequence, 0);
});

test("Terminal result keeps 20-second current authorization checks and clears at the automatic limit", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const f = fixture(); let reads = 0, results = 0;
  const running = monitorRun({ ...f.options, client: {
    async getRun() { reads++; return metadata("succeeded"); },
    async getResult() { results++; return { run_id: runId, status: "succeeded", outcome: "answer", output: { text: "protected" }, finished_at: "2026-12-24T00:00:00Z" }; },
    async streamRunEvents() { assert.fail("Terminal metadata needs no new stream"); },
  } });
  await flush(); assert.equal(reads, 1); assert.equal(results, 1);
  t.mock.timers.tick(19_999); await flush(); assert.equal(reads, 1);
  t.mock.timers.tick(1); await flush(); assert.equal(reads, 2);
  for (let checks = 2; checks < 60; checks++) { t.mock.timers.tick(20_000); await flush(); }
  await running; assert.equal(reads, 60); assert.equal(results, 60); assert.match(f.failures[0]!, /Nội dung đã được ẩn/);
});

test("A terminal result loses read authority on the next check even with no events or tab focus", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const f = fixture(); let reads = 0;
  const running = monitorRun({ ...f.options, client: {
    async getRun() { return metadata("succeeded"); },
    async getResult() {
      if (++reads === 2) throw new ApiClientError(503, "Source auth outage");
      return { run_id: runId, status: "succeeded", outcome: "answer", output: { text: "protected" }, finished_at: "2026-12-24T00:00:00Z" };
    }, async streamRunEvents() { assert.fail(); },
  } });
  await flush(); t.mock.timers.tick(20_000); await flush(); await running;
  assert.equal(reads, 2); assert.equal(f.failures.length, 1); assert.match(f.failures[0]!, /Không thể xác minh quyền/);
});
