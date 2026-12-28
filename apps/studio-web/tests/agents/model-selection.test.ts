import { test } from "node:test";
import assert from "node:assert/strict";
import { readAgentComponent } from "../helpers/agent-handlers.ts";

test("RF04-07: starter templates, create modal, and workshop never prefill unresolvable model aliases", () => {
  const forbiddenAliases = ["approved-general@2", "claude-3-5-sonnet", "gpt-4o", "local-llama-3"];

  const workshopSrc = readAgentComponent("agent-workshop.tsx");
  const createSrc = readAgentComponent("agent-create-modal.tsx");
  const listSrc = readAgentComponent("agent-list.tsx");

  for (const alias of forbiddenAliases) {
    assert.equal(workshopSrc.includes(alias), false, `workshop must not contain unresolvable alias ${alias}`);
    assert.equal(createSrc.includes(alias), false, `create modal must not contain unresolvable alias ${alias}`);
    assert.equal(listSrc.includes(alias), false, `starter templates must not contain unresolvable alias ${alias}`);
  }

  // Unsupported modes are explicitly disabled in both create modal and workshop
  assert.ok(createSrc.includes('<option value="planner_based" disabled>'));
  assert.ok(createSrc.includes('<option value="react" disabled>'));
  assert.ok(workshopSrc.includes('<option value="planner_based" disabled>'));
  assert.ok(workshopSrc.includes('<option value="react" disabled>'));
});
