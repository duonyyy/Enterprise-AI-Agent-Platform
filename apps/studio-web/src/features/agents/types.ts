import type { MutableRefObject } from "react";
import type { AgentRequestScope } from "../../lib/agent-draft-state";

export type AgentListViewState =
  | "ready"
  | "loading"
  | "empty"
  | "error"
  | "forbidden"
  | "stale";

export interface AgentWorkflowContext {
  workspaceId: string;
  requestScope: MutableRefObject<AgentRequestScope>;
  showToast(message: string, type?: "success" | "error" | "info"): void;
}
