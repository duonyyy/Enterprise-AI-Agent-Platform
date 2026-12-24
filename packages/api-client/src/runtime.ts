import { ApiClientError } from "./index.ts";
import type { KnowledgeSource } from "./knowledge.ts";
import type {
  StartRunRequest, StartRunResponse, RunMetadataResponse, RunResultResponse, CancelRunResponse,
} from "./runtime.generated.ts";

export type * from "./runtime.generated.ts";
export type RunStatus = RunMetadataResponse["status"];

export const RUN_POLL_INTERVAL_MS = 2_000;
export const RUN_POLL_LIMIT = 60;
export const RUN_INPUT_MAX_BYTES = 65_536;
export const RUN_STATUS_LABELS: Record<RunStatus, string> = {
  queued: "Đã tiếp nhận, đang chờ", running: "Đang trả lời",
  waiting_approval: "Đang chờ phê duyệt", succeeded: "Đã hoàn thành",
  failed: "Không hoàn thành", cancelled: "Đã hủy", timed_out: "Đã hết thời gian",
};
export function isRunTerminal(status: RunStatus): boolean {
  return ["succeeded", "failed", "cancelled", "timed_out"].includes(status);
}

export interface RuntimeTokenExchange {
  exchangeWorkspaceToken(workspaceId: string, signal?: AbortSignal): Promise<{
    access_token: string; token_type: string; expires_in: number;
  }>;
}

/** Browser transport. Tokens only reach the fixed same-origin Runtime proxy, never Control/URLs/storage. */
export class RuntimeApiClient {
  private readonly control: RuntimeTokenExchange;
  constructor(control: RuntimeTokenExchange) { this.control = control; }

  private async request<T>(workspaceId: string, suffix: string, signal: AbortSignal,
    read: (value: unknown) => T, body?: object, operationKey?: string): Promise<T> {
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (signal.aborted) controller.abort();
    else signal.addEventListener("abort", abort, { once: true });
    const timeout = setTimeout(abort, 15_000);
    try {
      controller.signal.throwIfAborted();
      const token = await this.control.exchangeWorkspaceToken(workspaceId, controller.signal);
      controller.signal.throwIfAborted();
      if (token.token_type.toLowerCase() !== "bearer" || !token.access_token) {
        throw new Error("Invalid Runtime token response");
      }
      const headers = new Headers({ Accept: "application/json", Authorization: `Bearer ${token.access_token}` });
      if (body !== undefined) headers.set("Content-Type", "application/json");
      if (operationKey !== undefined) headers.set("Idempotency-Key", operationKey);
      const response = await fetch(`/runtime-api/v1/runs${suffix}`, {
        method: body === undefined ? "GET" : "POST", headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        credentials: "omit", cache: "no-store", redirect: "error",
        referrerPolicy: "no-referrer", signal: controller.signal,
      });
      const value: unknown = await response.json();
      controller.signal.throwIfAborted();
      if (!response.ok) throw new ApiClientError(response.status, response.statusText, value,
        response.headers.get("x-request-id") ?? undefined);
      return read(value);
    } finally {
      clearTimeout(timeout);
      signal.removeEventListener("abort", abort);
    }
  }

  startRun(intent: StartRunRequest, key: string, signal: AbortSignal): Promise<StartRunResponse> {
    if (!key || key.length > 200) throw new Error("Invalid idempotency key");
    return this.request(intent.workspace_id, "", signal, (value) => {
      const run = record(value);
      if (run.agent_version_id !== intent.agent_version_id || typeof run.run_id !== "string"
        || !validStatus(run.status) || typeof run.execution_available !== "boolean"
        || typeof run.replayed !== "boolean") throw new Error("Invalid run acceptance");
      return value as StartRunResponse;
    }, { workspace_id: intent.workspace_id, agent_version_id: intent.agent_version_id,
      inputs: intent.inputs, conversation_id: intent.conversation_id, attachments: intent.attachments }, key);
  }

  getRun(workspaceId: string, runId: string, signal: AbortSignal): Promise<RunMetadataResponse> {
    return this.request(workspaceId, `/${runPath(runId)}`, signal, (value) => {
      const run = record(value);
      if (run.run_id !== runId || !validStatus(run.status) || typeof run.agent_version_id !== "string"
        || typeof run.result_available !== "boolean") throw new Error("Invalid run metadata");
      return value as RunMetadataResponse;
    });
  }

  getResult(workspaceId: string, runId: string, signal: AbortSignal): Promise<RunResultResponse> {
    return this.request(workspaceId, `/${runPath(runId)}/result`, signal, (value) => {
      const run = record(value);
      const output = record(run.output);
      if (run.run_id !== runId || run.status !== "succeeded"
        || !["answer", "refusal"].includes(String(run.outcome)) || typeof output.text !== "string"
        || !output.text || typeof run.finished_at !== "string") throw new Error("Invalid run result");
      // Explicit projection: hidden prompt/checkpoint or uncontracted citations never reach the view.
      return { run_id: runId, status: "succeeded", outcome: run.outcome as "answer" | "refusal",
        output: { text: output.text, ...(output.sources === undefined ? {} : { sources: readSources(output.sources) }) }, finished_at: run.finished_at };
    });
  }

  cancelRun(workspaceId: string, runId: string, signal: AbortSignal): Promise<CancelRunResponse> {
    return this.request(workspaceId, `/${runPath(runId)}/cancel`, signal, (value) => {
      const run = record(value);
      if (run.run_id !== runId || !validStatus(run.status) || typeof run.changed !== "boolean"
        || !["cancelled", "queue_expired", "already_terminal", "execution_expired"].includes(String(run.disposition))) {
        throw new Error("Invalid cancellation response");
      }
      return value as CancelRunResponse;
    }, {});
  }
}

function readSources(value: unknown): KnowledgeSource[] {
  if (!Array.isArray(value) || value.length < 1 || value.length > 5) throw new Error("Invalid sources");
  return value.map((item: unknown) => {
    const source = record(item);
    for (const field of ["base_id", "document_id", "document_version_id", "chunk_id"] as const) {
      if (typeof source[field] !== "string") throw new Error("Invalid source identity");
      runPath(source[field]);
    }
    for (const field of ["content_sha256", "normalized_sha256", "normalized_text_sha256"]) {
      if (typeof source[field] !== "string" || !/^[a-f0-9]{64}$/.test(source[field])) throw new Error("Invalid source hash");
    }
    if (source.source_trust !== "untrusted" || !Array.isArray(source.locators) || !source.locators.length) throw new Error("Invalid source locator");
    return { base_id: source.base_id, document_id: source.document_id, document_version_id: source.document_version_id,
      chunk_id: source.chunk_id, content_sha256: source.content_sha256, normalized_sha256: source.normalized_sha256,
      normalized_text_sha256: source.normalized_text_sha256, locators: source.locators,
      source_trust: "untrusted" } as KnowledgeSource;
  });
}

function record(value: unknown): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) throw new Error("Invalid Runtime response");
  return value as Record<string, unknown>;
}
function validStatus(value: unknown): value is RunStatus {
  return typeof value === "string" && Object.hasOwn(RUN_STATUS_LABELS, value);
}
export function runPath(runId: string): string {
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(runId)) {
    throw new Error("Invalid run ID");
  }
  return encodeURIComponent(runId);
}
