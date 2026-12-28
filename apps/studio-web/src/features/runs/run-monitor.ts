import { ApiClientError } from "../../../../../packages/api-client/src/index.ts";
import { isRunTerminal, advanceRunCursor, RunStreamError, SSE_RETRY_LIMIT, streamRetryDelay,
  RUN_POLL_LIMIT, type RuntimeApiClient, type RunMetadataResponse, type RunResultResponse,
} from "../../../../../packages/api-client/src/runtime.ts";

export type RunConnection = "connecting" | "connected" | "retrying" | "terminal" | "paused";
export interface RunCursor { sequence: number }
type MonitorClient = Pick<RuntimeApiClient, "getRun" | "getResult" | "streamRunEvents">;
interface MonitorOptions {
  client: MonitorClient; workspaceId: string; runId: string; signal: AbortSignal; cursor: RunCursor;
  snapshot: (metadata: RunMetadataResponse, result: RunResultResponse | null) => void;
  connection: (state: RunConnection) => void;
  clear: (reason: string) => void;
}

export const CONNECTION_LABELS: Record<RunConnection, string> = {
  connecting: "Đang kết nối cập nhật trạng thái…",
  connected: "Đã kết nối cập nhật trạng thái.",
  retrying: "Mất kết nối, đang thử lại. Chưa xác nhận lần chạy đã kết thúc.",
  terminal: "Lần chạy đã kết thúc. Quyền xem kết quả tiếp tục được kiểm tra định kỳ.",
  paused: "Đã dừng kết nối tự động. Bạn có thể thử kết nối lại.",
};

function wait(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const abort = () => { clearTimeout(timer); reject(signal.reason); };
    const timer = setTimeout(() => { signal.removeEventListener("abort", abort); resolve(); }, ms);
    signal.addEventListener("abort", abort, { once: true });
  });
}

function failureCode(failure: ApiClientError): string | undefined {
  const body: unknown = failure.body;
  if (typeof body !== "object" || !body || !("detail" in body)) return;
  const detail = body.detail;
  if (typeof detail === "object" && detail && "code" in detail && typeof detail.code === "string") return detail.code;
}
function retryGuidance(failure: ApiClientError): number {
  const body: unknown = failure.body;
  if (typeof body !== "object" || !body || !("detail" in body)) return 0;
  const detail = body.detail;
  if (typeof detail === "object" && detail && "retryAfterMs" in detail
    && typeof detail.retryAfterMs === "number" && Number.isFinite(detail.retryAfterMs)) return detail.retryAfterMs;
  return 0;
}

/** One view lifetime owns one stream, one cursor, and bounded post-terminal content checks. */
export async function monitorRun(options: MonitorOptions): Promise<void> {
  const { client, workspaceId, runId, signal, cursor, snapshot, connection, clear } = options;
  let terminal = false;
  let retries = 0;
  const stop = (reason: string) => { if (!signal.aborted) { clear(reason); connection("paused"); } };

  async function reconcile(content = true): Promise<void> {
    const metadata = await client.getRun(workspaceId, runId, signal);
    signal.throwIfAborted();
    const result = content && metadata.status === "succeeded"
      ? await client.getResult(workspaceId, runId, signal) : null;
    signal.throwIfAborted();
    terminal = isRunTerminal(metadata.status);
    snapshot(metadata, result);
  }

  try {
    connection("connecting");
    await reconcile();
    while (!terminal) {
      signal.throwIfAborted();
      let guidance = 0;
      try {
        guidance = await client.streamRunEvents(workspaceId, runId, String(cursor.sequence), signal, async (event) => {
          signal.throwIfAborted();
          const next = advanceRunCursor(cursor.sequence, event);
          if (next === cursor.sequence) return;
          // Metadata/result, not event data, establishes current state and content authority.
          await reconcile();
          signal.throwIfAborted();
          cursor.sequence = next;
          return terminal && ["run.completed", "run.failed", "run.cancelled", "run.timed_out"].includes(event.type);
        }, () => { if (!signal.aborted) connection("connected"); }) ?? 0;
        signal.throwIfAborted();
        await reconcile(); // EOF may be stream cap, disconnect, or a drained terminal run.
      } catch (failure) {
        signal.throwIfAborted();
        if (failure instanceof ApiClientError) {
          const code = failureCode(failure);
          if ((failure.status === 409 && code === "cursor_ahead") || (failure.status === 410 && code === "history_pruned")) {
            // Reconcile current metadata only. Keep cursor unchanged and disclose incomplete history.
            await reconcile(false);
            stop(failure.status === 410
              ? "Một phần lịch sử sự kiện đã hết thời hạn lưu trữ. Đã đối soát trạng thái hiện tại; lịch sử không đầy đủ."
              : "Con trỏ sự kiện vượt lịch sử hiện tại. Đã dừng kết nối để tránh bỏ sự kiện; hãy kiểm tra lại.");
            return;
          }
          if (["event_history_inconsistent", "event_invalid", "frame_too_large"].includes(code ?? "")) {
            throw new RunStreamError(code ?? "event_invalid");
          }
          if (failure.status !== 429) throw failure;
          guidance = retryGuidance(failure);
        } else if (failure instanceof RunStreamError) {
          if (!["authorization_expired", "stream_limit_reached", "handshake_timeout", "idle_timeout", "stream_deadline"].includes(failure.code)) throw failure;
          guidance = failure.retryAfterMs ?? 0;
        } else if (!(failure instanceof TypeError)) throw failure;
        // In particular, token expiry can retry only after a fresh parent-session-authorized exchange.
        await reconcile();
      }
      if (terminal) break;
      if (retries >= SSE_RETRY_LIMIT) {
        stop("Đã hết số lần kết nối lại tự động. Lần chạy có thể vẫn đang chạy; hãy thử kết nối lại để xác minh.");
        return;
      }
      connection("retrying");
      await wait(streamRetryDelay(retries++, guidance), signal);
      connection("connecting");
    }
    connection("terminal");
    // This is current content authorization, not progress polling or a frontend cache TTL.
    for (let checks = 1; checks < RUN_POLL_LIMIT; checks++) {
      await wait(20_000, signal);
      await reconcile();
    }
    stop("Đã tạm dừng kiểm tra quyền tự động. Nội dung đã được ẩn; bấm kiểm tra lại để đọc nội dung còn được phép xem.");
  } catch (failure) {
    if (signal.aborted) return;
    if ((failure instanceof ApiClientError && [401, 403, 404].includes(failure.status))
      || (failure instanceof RunStreamError && failure.code === "authorization_revoked")) {
      stop("Kết quả không còn được phép xem hoặc phiên đăng nhập đã hết hạn. Nội dung đã được ẩn.");
    } else if (failure instanceof RunStreamError && ["event_invalid", "frame_too_large", "event_history_inconsistent"].includes(failure.code)) {
      stop("Sự kiện không đúng hợp đồng hoặc lịch sử không liên tục. Đã dừng kết nối và ẩn nội dung; hãy kiểm tra lại.");
    } else {
      stop("Không thể xác minh quyền hoặc kết quả lúc này. Nội dung đã được ẩn; hãy kiểm tra lại.");
    }
  }
}
