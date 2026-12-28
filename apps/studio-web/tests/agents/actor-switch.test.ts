import { test } from "node:test";
import assert from "node:assert/strict";
import { AgentRequestScope } from "../../src/lib/agent-draft-state.ts";
import { getLayoutDependencies, loadHandlers, readAgentComponent, readAgentWorkflow } from "../helpers/agent-handlers.ts";

test("RF04-08: actor switch in same workspace aborts actor A fetch and completes actor B fetch", async () => {
  const actorADeferred = Promise.withResolvers<any>();
  const actorBDeferred = Promise.withResolvers<any>();
  const signals: AbortSignal[] = [];

  const state: Record<string, any> = {
    agents: [],
    viewState: "loading",
    refreshing: false,
    nextCursor: null,
    currentPage: 1,
    errorMessage: "",
  };

  const context: Record<string, any> = {
    useCallback: (fn: unknown) => fn,
    workspaceId: "ws-shared",
    actorId: "actor-a",
    router: { replace: () => {} },
    requestScope: { current: new AgentRequestScope() },
    listScope: { current: new AgentRequestScope() },
    defaultApiClient: {
      listAgents: (_ws: string, opts: { signal: AbortSignal }) => {
        signals.push(opts.signal);
        return signals.length === 1 ? actorADeferred.promise : actorBDeferred.promise;
      },
    },
    ApiClientError: class extends Error {},
    setIsRefreshing: (v: boolean) => (state.refreshing = v),
    setViewState: (v: string) => (state.viewState = v),
    setErrorMessage: (v: string) => (state.errorMessage = v),
    setErrorStatus: () => {},
    setRequestId: () => {},
    setAgents: (v: any[]) => (state.agents = v),
    setNextCursor: (v: string | null) => (state.nextCursor = v),
    setCurrentPage: (v: number) => (state.currentPage = v),
  };

  const handlers = loadHandlers(context, ["fetchAgents"], "page.tsx");

  // 1. Actor A starts loading list
  const pendingA = handlers.fetchAgents();
  assert.equal(state.refreshing, true);
  assert.equal(state.viewState, "loading");
  assert.equal(signals.length, 1);
  assert.equal(signals[0].aborted, false);

  // 2. Actor switches to Actor B in the same workspace (simulated layout effect reset + B fetch)
  context.actorId = "actor-b";
  context.requestScope.current.reset();
  context.listScope.current.reset();
  state.agents = [];
  state.viewState = "loading";
  assert.equal(signals[0].aborted, true, "Actor A in-flight list request must be aborted on actor change");

  const pendingB = handlers.fetchAgents();
  assert.equal(signals.length, 2);

  // 3. Actor A's late response resolves -> must NOT overwrite Actor B or clear Actor B's loading
  actorADeferred.resolve({ items: [{ agent_id: "a-only-agent" }], next_cursor: null });
  await pendingA;
  assert.equal(state.agents.length, 0);
  assert.equal(state.refreshing, true, "Actor A finally must not clear Actor B loading");

  // 4. Actor B's response resolves -> list shows Actor B's data cleanly
  actorBDeferred.resolve({ items: [{ agent_id: "b-agent" }], next_cursor: null });
  await pendingB;
  assert.equal(state.agents.length, 1);
  assert.equal(state.agents[0].agent_id, "b-agent");
  assert.equal(state.viewState, "ready");
  assert.equal(state.refreshing, false);

  // 5. Logout (empty actorId) must not start a new list fetch
  context.actorId = "";
  await handlers.fetchAgents();
  assert.equal(signals.length, 2, "Logged-out actor must not issue listAgents");
});

test("RF04-08: page binds reset, fetchAgents, initial load, and modal keys to (workspaceId, actorId) and keeps publish recovery actor-partitioned", () => {
  const pageSrc = readAgentComponent("page.tsx");
  assert.deepEqual(getLayoutDependencies(pageSrc), ["workspaceId", "actorId", "dismissToast", "resetListState", "resetPublicationState", "resetPromotionState", "historyScope", "listScope", "promoteDialogScope", "promoteScope", "publishScope"]);
  assert.ok(readAgentWorkflow("use-agent-list.ts").includes("[workspaceId, actorId, router, requestScope]"));
  assert.ok(pageSrc.includes("[fetchAgents, workspaceId, actorId]"));
  assert.ok(pageSrc.includes('key={`create-${workspaceId}:${actorId}`}'));
  assert.ok(pageSrc.includes('key={`workshop-${workspaceId}:${actorId}`}'));

});
