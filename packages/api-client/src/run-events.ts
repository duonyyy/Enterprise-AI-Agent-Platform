import { RUN_EVENT_SCHEMA, type RunEvent } from "./run-event.generated.ts";
import { createParser } from "eventsource-parser";

export type { RunEvent } from "./run-event.generated.ts";
export const SSE_FRAME_MAX_BYTES = 16_384;
export const SSE_HANDSHAKE_MS = 15_000;
export const SSE_IDLE_MS = 45_000;
export const SSE_LIFETIME_MS = 910_000;
export const SSE_RETRY_LIMIT = 5;

export class RunStreamError extends Error {
  readonly code: string;
  readonly retryAfterMs?: number;
  constructor(code: string, retryAfterMs?: number) {
    super("Run event connection stopped");
    this.name = "RunStreamError";
    this.code = code;
    this.retryAfterMs = retryAfterMs;
  }
}

export function readEventCursor(value: string): number {
  if (!/^(0|[1-9][0-9]*)$/.test(value) || !Number.isSafeInteger(Number(value))) {
    throw new RunStreamError("event_invalid");
  }
  return Number(value);
}

export interface SseFrame { id?: string; event: string; data: string }

/** Parse-only library adapter. It never opens a connection or schedules retries. */
export class RunEventParser {
  private decoder = new TextDecoder("utf-8", { fatal: true });
  private frames: SseFrame[] = [];
  private bytes = 0;
  private lineHasBytes = false;
  private pendingCr = false;
  private trailingCr = "";
  retryAfterMs?: number;
  private parser = createParser({
    maxBufferSize: SSE_FRAME_MAX_BYTES,
    onEvent: (event) => { this.frames.push({ id: event.id, event: event.event ?? "message", data: event.data }); },
    onRetry: (ms) => { if (Number.isSafeInteger(ms)) this.retryAfterMs = Math.min(60_000, Math.max(500, ms)); },
    onError: (error) => {
      if (error.type === "max-buffer-size-exceeded") throw new RunStreamError("frame_too_large");
      // Unknown fields and invalid retry hints are ignored by SSE; neither changes the run cursor.
    },
  });

  *push(chunk: Uint8Array): Generator<SseFrame> {
    this.checkFrameBytes(chunk);
    let decoded: string;
    try { decoded = this.trailingCr + this.decoder.decode(chunk, { stream: true }); }
    catch { throw new RunStreamError("event_invalid"); }
    // Hold one CR so a following LF is counted before the library can dispatch that block.
    this.trailingCr = decoded.endsWith("\r") ? "\r" : "";
    if (this.trailingCr) decoded = decoded.slice(0, -1);
    // Bound callback queues even when the browser combines many frames in one network chunk.
    for (let offset = 0; offset < decoded.length; offset += 1024) {
      this.parser.feed(decoded.slice(offset, offset + 1024));
      yield* this.frames;
      this.frames = [];
    }
  }

  private checkFrameBytes(chunk: Uint8Array): void {
    // Resource guard only: no id/event/data grammar. The library's limit counts characters,
    // while the Runtime contract caps the complete wire block at 16 KiB UTF-8 bytes.
    const endLine = () => {
      if (!this.lineHasBytes) this.bytes = 0;
      this.lineHasBytes = false;
    };
    for (const byte of chunk) {
      if (this.pendingCr) {
        this.pendingCr = false;
        if (byte === 10) {
          this.bytes++;
          if (this.bytes > SSE_FRAME_MAX_BYTES) throw new RunStreamError("frame_too_large");
          endLine(); continue;
        }
        endLine();
      }
      this.bytes++;
      if (this.bytes > SSE_FRAME_MAX_BYTES) throw new RunStreamError("frame_too_large");
      if (byte === 13) this.pendingCr = true;
      else if (byte === 10) endLine();
      else this.lineHasBytes = true;
    }
  }

  finish(): void {
    try { this.decoder.decode(); }
    catch { throw new RunStreamError("event_invalid"); }
    this.parser.reset();
    // An incomplete frame has never been applied. Reconnect from the last committed cursor.
  }
}

type ScalarSchema = {
  type?: string; const?: unknown; enum?: readonly unknown[]; format?: string;
  pattern?: string; minimum?: number; maximum?: number;
};
function scalar(value: unknown, schema: ScalarSchema): boolean {
  if ("const" in schema && value !== schema.const) return false;
  if (schema.enum && !schema.enum.includes(value)) return false;
  if (schema.type === "string" && typeof value !== "string") return false;
  if (schema.type === "boolean" && typeof value !== "boolean") return false;
  if (schema.type === "integer" && (!Number.isSafeInteger(value) || typeof value !== "number"
    || (schema.minimum !== undefined && value < schema.minimum)
    || (schema.maximum !== undefined && value > schema.maximum))) return false;
  if (schema.format === "uuid" && (typeof value !== "string"
    || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(value))) return false;
  if (schema.format === "date-time" && (typeof value !== "string"
    || !/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$/i.test(value)
    || !Number.isFinite(Date.parse(value)))) return false;
  if (schema.format === "date-time" && typeof value === "string") {
    const year = Number(value.slice(0, 4)), month = Number(value.slice(5, 7)), day = Number(value.slice(8, 10));
    const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
    const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1] ?? 0;
    if (day < 1 || day > days) return false;
  }
  return !schema.pattern || (typeof value === "string" && new RegExp(schema.pattern).test(value));
}
function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
function fields(value: Record<string, unknown>, properties: Record<string, ScalarSchema>, required: readonly string[]): boolean {
  return required.every((key) => Object.hasOwn(value, key))
    && Object.entries(value).every(([key, entry]) => Object.hasOwn(properties, key) && scalar(entry, properties[key] ?? {}));
}

const transportCodes = new Set(["authorization_expired", "authorization_revoked", "backend_unavailable",
  "event_history_inconsistent", "event_invalid", "frame_too_large", "stream_limit_reached"]);

export function readRunEvent(frame: SseFrame, workspaceId: string, runId: string): RunEvent {
  let value: unknown;
  try { value = JSON.parse(frame.data); } catch { throw new RunStreamError("event_invalid"); }
  if (frame.event === "error") {
    if (frame.id !== undefined || !record(value) || Object.keys(value).length !== 2
      || typeof value.code !== "string" || !transportCodes.has(value.code) || typeof value.message !== "string") {
      throw new RunStreamError("event_invalid");
    }
    throw new RunStreamError(value.code);
  }
  if (!record(value) || !fields(value, RUN_EVENT_SCHEMA.properties, RUN_EVENT_SCHEMA.required)
    || !record(value.data) || frame.id === undefined || readEventCursor(frame.id) !== value.sequence
    || frame.id === "0" || value.type !== frame.event || value.runId !== runId || value.workspaceId !== workspaceId) {
    throw new RunStreamError("event_invalid");
  }
  const variant = RUN_EVENT_SCHEMA.oneOf.find((item) => item.properties.type.const === value.type);
  if (!variant || !fields(value.data, variant.properties.data.properties, variant.properties.data.required)) {
    throw new RunStreamError("event_invalid");
  }
  return value as RunEvent;
}

/** Duplicate replay is harmless; advancing across an unexplained gap is forbidden. */
export function advanceRunCursor(cursor: number, event: RunEvent): number {
  if (event.sequence <= cursor) return cursor;
  if (event.sequence !== cursor + 1) throw new RunStreamError("event_history_inconsistent");
  return event.sequence;
}

export function streamRetryDelay(attempt: number, guidanceMs = 0, random = Math.random): number {
  return Math.min(60_000, Math.max(guidanceMs, Math.min(16_000, 500 * 2 ** attempt) * (1 + random() * 0.25)));
}
