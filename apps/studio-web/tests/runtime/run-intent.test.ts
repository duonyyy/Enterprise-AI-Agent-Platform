import test from "node:test";
import assert from "node:assert/strict";
import { clearRunIntent, readRunIntent, storeRunIntent, type IntentStorage } from "../../src/features/runs/run-intent.ts";

function storage(): IntentStorage {
  const values = new Map<string, string>();
  return { getItem: (key) => values.get(key) ?? null, setItem: (key, value) => { values.set(key, value); }, removeItem: (key) => { values.delete(key); } };
}
const pending = { actor: "actor-A", workspace: "workspace-A", version: "version-pinned", key: "intent-original" };

test("Reload recovers the pinned version/key and cannot silently replace an ambiguous submit", () => {
  const tab = storage(); storeRunIntent(tab, pending);
  assert.deepEqual(readRunIntent(tab, pending.actor, pending.workspace), pending);
  assert.throws(() => storeRunIntent(tab, { ...pending, key: "would-duplicate" }), /unresolved/);
  clearRunIntent(tab, { ...pending, key: "late-other-request" });
  assert.deepEqual(readRunIntent(tab, pending.actor, pending.workspace), pending);
  clearRunIntent(tab, pending);
  assert.equal(readRunIntent(tab, pending.actor, pending.workspace), null);
});

test("Recovery metadata is isolated by actor/workspace and contains no question or credential", () => {
  const tab = storage(); storeRunIntent(tab, { ...pending, question: "private", access_token: "private" } as typeof pending);
  assert.equal(readRunIntent(tab, "actor-B", pending.workspace), null);
  assert.equal(readRunIntent(tab, pending.actor, "workspace-B"), null);
  const recovered = readRunIntent(tab, pending.actor, pending.workspace);
  assert.deepEqual(recovered, pending);
});
