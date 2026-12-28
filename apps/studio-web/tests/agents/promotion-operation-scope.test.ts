import { test } from "node:test";
import assert from "node:assert/strict";
import {
  AgentPromotionScope,
  isRollbackPromotion,
} from "../../src/lib/agent-draft-state.ts";

test("R04D-01: AgentPromotionScope binds operation lifetime to exact agent, environment, and revision", () => {
  const scope = new AgentPromotionScope();
  const opA = scope.begin("ws-1", "agent-a", "production", 2);

  assert.equal(opA.workspaceId, "ws-1");
  assert.equal(opA.agentId, "agent-a");
  assert.equal(opA.environment, "production");
  assert.equal(opA.expectedRevision, 2);
  assert.equal(opA.isCurrent(), true);
  assert.equal(opA.signal.aborted, false);

  assert.equal(opA.matchesResponse({ agent_id: "agent-a", environment: "production" }), true);
  assert.equal(opA.matchesResponse({ agent_id: "agent-a", environment: "staging" }), false);
  assert.equal(opA.matchesResponse({ agent_id: "agent-b", environment: "production" }), false);

  const replacement = scope.begin("ws-1", "agent-a", "staging", 3);
  assert.equal(opA.isCurrent(), false);
  assert.equal(opA.signal.aborted, true);
  assert.equal(opA.matchesResponse({ agent_id: "agent-a", environment: "production" }), false);
  assert.equal(replacement.isCurrent(), true);

  // Invalidate scope (e.g. dialog close, tab switch, unmount)
  scope.invalidate();
  assert.equal(opA.isCurrent(), false);
  assert.equal(opA.signal.aborted, true);
  assert.equal(opA.matchesResponse({ agent_id: "agent-a", environment: "production" }), false);
});



test("R04D-03: isRollbackPromotion correctly identifies rollbacks vs forward promotions", () => {
  // Target < Current is a rollback
  assert.equal(isRollbackPromotion(1, 3), true, "v1 < v3 is a rollback");
  assert.equal(isRollbackPromotion(2, 5), true, "v2 < v5 is a rollback");

  // Target > Current is forward promotion
  assert.equal(isRollbackPromotion(4, 2), false, "v4 > v2 is forward promotion");

  // Target == Current is a no-op/re-pointing, not a rollback
  assert.equal(isRollbackPromotion(3, 3), false, "v3 == v3 is not a rollback");

  // No active publication (current is null or undefined) is an initial promotion
  assert.equal(isRollbackPromotion(1, null), false, "null current is not a rollback");
  assert.equal(isRollbackPromotion(1, undefined), false, "undefined current is not a rollback");
});
