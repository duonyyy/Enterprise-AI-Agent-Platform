import { test } from "node:test";
import assert from "node:assert/strict";
import {
  AgentRequestScope,
  AgentValidationScope,
  buildThreeWayMergedSpec,
  calculateThreeWayDraftDiff,
  extractEditsFromSpec,
  mergeAgentDraftEdits,
} from "../../src/lib/agent-draft-state.ts";

import { loadHandlers, readAgentComponent } from "../helpers/agent-handlers.ts";

function makeSpec(instructions: string, modelRef = "00000000-0000-0000-0000-000000000001") {
  return {
    schemaVersion: "1.0",
    kind: "Agent",
    metadata: { name: "agent-a", displayName: "Agent A" },
    mode: "fixed_plan",
    modelRef,
    persona: { instructions },
    limits: { maxSteps: 10, maxWallTimeSeconds: 180, maxTotalTokens: 16000 },
  };
}

test("RF04-01: deferred PATCH response A preserves newer edit B and rebases baseSpec/revision", async () => {
  const patchDeferred = Promise.withResolvers<any>();
  const initialSpec = makeSpec("submitted-A");
  const state: Record<string, any> = {
    instructions: "submitted-A",
    modelRef: initialSpec.modelRef,
    mode: "fixed_plan",
    maxSteps: 10,
    maxWallTime: 180,
    maxTokens: 16000,
    baseSpec: makeSpec("base-0"),
    saving: false,
    hasEditsSinceValidation: false,
    conflictWorkbench: null,
    parentDraft: { agent_id: "agent-a", revision: 1, spec: makeSpec("base-0") },
    toasts: [] as Array<[string, string]>,
  };

  const context: Record<string, any> = {
    useCallback: (fn: unknown) => fn,
    workspaceId: "ws-1",
    isOpen: true,
    activeDraft: state.parentDraft,
    editorLifetime: { current: new AgentRequestScope() },
    saveScope: { current: new AgentRequestScope() },
    validationScope: { current: new AgentValidationScope() },
    baseSpecRef: { current: state.baseSpec },
    editGenerationRef: { current: 1 },
    conflictWorkbenchRef: { current: null },
    latestEditsRef: { current: extractEditsFromSpec(initialSpec) },
    baseSpec: state.baseSpec,
    instructions: state.instructions,
    modelRef: state.modelRef,
    mode: state.mode,
    maxSteps: state.maxSteps,
    maxWallTime: state.maxWallTime,
    maxTokens: state.maxTokens,
    defaultApiClient: {
      replaceAgentDraftSpec: () => patchDeferred.promise,
    },
    ApiClientError: class extends Error {
      status = 412;
    },
    extractEditsFromSpec,
    calculateThreeWayDraftDiff,
    buildThreeWayMergedSpec,
    mergeAgentDraftEdits,
    setIsSaving: (v: boolean) => (state.saving = v),
    setSaveError: (v: string | null) => (state.saveError = v),
    setBaseSpec: (v: any) => (state.baseSpec = v),
    setInstructions: (v: string) => (state.instructions = v),
    setModelRef: (v: string) => (state.modelRef = v),
    setMode: (v: string) => (state.mode = v),
    setMaxSteps: (v: number) => (state.maxSteps = v),
    setMaxWallTime: (v: number) => (state.maxWallTime = v),
    setMaxTokens: (v: number) => (state.maxTokens = v),
    setConflictWorkbench: (v: any) => (state.conflictWorkbench = v),
    invalidateValidation: () => {
      state.hasEditsSinceValidation = true;
    },
    setValidationResult: (v: any) => (state.validationResult = v),
    setHasEditsSinceValidation: (v: boolean) => (state.hasEditsSinceValidation = v),
    onDraftSaved: (draft: any) => {
      state.parentDraft = draft;
    },
    onShowToast: (msg: string, type: string) => state.toasts.push([msg, type]),
  };

  const handlers = loadHandlers(context, ["executeSave", "updateInstructions"], "agent-workshop.tsx");

  const pendingSave = handlers.executeSave(initialSpec, 1);
  assert.equal(state.saving, true);

  // User types B while PATCH A is still in flight
  handlers.updateInstructions("typed-B-after-click");
  assert.equal(state.instructions, "typed-B-after-click");

  // Server commits A as revision 2
  patchDeferred.resolve({ agent_id: "agent-a", revision: 2, spec: initialSpec });
  await pendingSave;

  // Newer edit B MUST survive, while baseSpec & parent revision advance to rev 2
  assert.equal(state.instructions, "typed-B-after-click");
  assert.equal(state.baseSpec.persona.instructions, "submitted-A");
  assert.equal(state.parentDraft.revision, 2);
  assert.equal(state.hasEditsSinceValidation, true);
  assert.equal(state.saving, false);
});

test("RF04-01: 412 conflict uses latest edits and locks updaters until conflict is resolved", async () => {
  const getDeferred = Promise.withResolvers<any>();
  const baseSpec = makeSpec("base-0");
  const submittedSpec = makeSpec("submitted-A");
  const serverSpec = makeSpec("server-rev-2");

  const state: Record<string, any> = {
    instructions: "submitted-A",
    conflictWorkbench: null,
    saving: false,
    parentDraft: { agent_id: "agent-a", revision: 1, spec: baseSpec },
  };

  class MockApiError extends Error {
    status: number;
    constructor(status: number) {
      super("conflict");
      this.status = status;
    }
  }

  const context: Record<string, any> = {
    useCallback: (fn: unknown) => fn,
    workspaceId: "ws-1",
    isOpen: true,
    activeDraft: state.parentDraft,
    editorLifetime: { current: new AgentRequestScope() },
    saveScope: { current: new AgentRequestScope() },
    validationScope: { current: new AgentValidationScope() },
    baseSpecRef: { current: baseSpec },
    editGenerationRef: { current: 1 },
    conflictWorkbenchRef: { current: null },
    latestEditsRef: { current: extractEditsFromSpec(submittedSpec) },
    baseSpec,
    instructions: "submitted-A",
    modelRef: submittedSpec.modelRef,
    mode: "fixed_plan",
    maxSteps: 10,
    maxWallTime: 180,
    maxTokens: 16000,
    conflictWorkbench: null,
    isSaving: false,
    defaultApiClient: {
      replaceAgentDraftSpec: async () => {
        throw new MockApiError(412);
      },
      getAgentDraft: () => getDeferred.promise,
    },
    ApiClientError: MockApiError,
    extractEditsFromSpec,
    calculateThreeWayDraftDiff,
    buildThreeWayMergedSpec,
    mergeAgentDraftEdits,
    setIsSaving: (v: boolean) => {
      state.saving = v;
      context.isSaving = v;
    },
    setSaveError: (v: string | null) => (state.saveError = v),
    setBaseSpec: (v: any) => (state.baseSpec = v),
    setInstructions: (v: string) => (state.instructions = v),
    setModelRef: () => {},
    setMode: () => {},
    setMaxSteps: () => {},
    setMaxWallTime: () => {},
    setMaxTokens: () => {},
    setConflictWorkbench: (v: any) => {
      state.conflictWorkbench = v;
      context.conflictWorkbench = v;
    },
    invalidateValidation: () => {},
    setValidationResult: () => {},
    setHasEditsSinceValidation: () => {},
    onDraftSaved: (draft: any) => {
      state.parentDraft = draft;
    },
    onShowToast: () => {},
  };

  const handlers = loadHandlers(
    context,
    ["executeSave", "updateInstructions", "handleAdoptServerDraft"],
    "agent-workshop.tsx"
  );

  const pending = handlers.executeSave(submittedSpec, 1);
  // Simulate edit arriving before GET refetch completes
  handlers.updateInstructions("latest-before-412-refetch");
  getDeferred.resolve({ agent_id: "agent-a", revision: 2, spec: serverSpec });
  await pending;

  assert.ok(state.conflictWorkbench !== null, "Conflict workbench must open on 412");
  const instructionsDiff = state.conflictWorkbench.diffResult.diffs.find(
    (d: any) => d.field === "instructions"
  );
  assert.equal(instructionsDiff.localValue, "latest-before-412-refetch");
  assert.equal(instructionsDiff.serverValue, "server-rev-2");

  // Once conflict workbench is active, form updaters must NOT mutate form behind snapshot
  handlers.updateInstructions("illegal-drift-during-conflict");
  assert.equal(state.instructions, "latest-before-412-refetch");

  // Adopting server draft clears conflict and unlocks editing
  handlers.handleAdoptServerDraft();
  assert.equal(state.conflictWorkbench, null);
  assert.equal(state.instructions, "server-rev-2");
  assert.equal(state.parentDraft.revision, 2);

  handlers.updateInstructions("post-resolve-edit");
  assert.equal(state.instructions, "post-resolve-edit");
});

test("RF04-01: workshop locks form inputs during save/conflict and hydrates only on scope change", () => {
  const source = readAgentComponent("agent-workshop.tsx");
  assert.ok(source.includes("const isFormLocked = isSaving || Boolean(conflictWorkbench);"));
  assert.ok(source.includes("hydratedScopeRef.current === nextScopeKey"));
  assert.ok(source.includes("disabled={isFormLocked}"));
});
