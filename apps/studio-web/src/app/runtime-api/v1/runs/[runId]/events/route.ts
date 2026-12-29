export const dynamic = "force-dynamic";
export const runtime = "nodejs";

/** Dedicated stream route: no response buffering/compression and no caller-selected upstream. */
export async function GET(request: Request, { params }: { params: Promise<{ runId: string }> }): Promise<Response> {
  const { runId } = await params;
  const requestUrl = new URL(request.url);
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(runId)
    || [...requestUrl.searchParams.keys()].some((key) => key !== "last_event_id")) {
    return Response.json({ detail: { code: "invalid_request" } }, { status: 400, headers: { "Cache-Control": "no-store" } });
  }
  const headers = new Headers({ Accept: "text/event-stream", "Accept-Encoding": "identity" });
  for (const name of ["authorization", "last-event-id"]) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  const controller = new AbortController();
  let reader: ReadableStreamDefaultReader<Uint8Array> | undefined;
  let idle: ReturnType<typeof setTimeout> | undefined;
  let deadline: ReturnType<typeof setTimeout> | undefined;
  const abort = () => { controller.abort(); void reader?.cancel().catch(() => {}); };
  const cleanup = () => {
    clearTimeout(idle); clearTimeout(deadline);
    request.signal.removeEventListener("abort", abort);
    abort();
  };
  if (request.signal.aborted) abort(); else request.signal.addEventListener("abort", abort, { once: true });
  idle = setTimeout(abort, 15_000);
  try {
    const base = new URL(process.env.RUNTIME_API_URL || "http://127.0.0.1:8001");
    if (!["http:", "https:"].includes(base.protocol) || base.username || base.password || base.search || base.hash) throw new Error("Invalid Runtime config");
    const upstream = new URL(`/v1/runs/${runId}/events`, base);
    upstream.search = requestUrl.search;
    const response = await fetch(upstream, { headers, signal: controller.signal, cache: "no-store", redirect: "error", credentials: "omit" });
    controller.signal.throwIfAborted();
    const outgoing = new Headers({ "Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no" });
    for (const name of ["content-type", "retry-after", "x-request-id"]) {
      const value = response.headers.get(name); if (value) outgoing.set(name, value);
    }
    if (!response.body || (response.ok && response.headers.get("content-type")?.split(";")[0] !== "text/event-stream")) {
      cleanup();
      return Response.json({ detail: { code: "backend_unavailable" } }, { status: 503, headers: { "Cache-Control": "no-store" } });
    }
    reader = response.body.getReader();
    clearTimeout(idle); idle = setTimeout(abort, 45_000);
    deadline = setTimeout(abort, 910_000);
    const body = new ReadableStream<Uint8Array>({
      async pull(downstream) {
        try {
          const part = await reader?.read();
          controller.signal.throwIfAborted();
          if (!part || part.done) { cleanup(); reader?.releaseLock(); downstream.close(); return; }
          clearTimeout(idle); idle = setTimeout(abort, 45_000);
          downstream.enqueue(part.value);
        } catch {
          cleanup(); reader?.releaseLock(); downstream.error(new Error("Runtime stream closed"));
        }
      },
      async cancel() { cleanup(); try { await reader?.cancel(); } catch { /* Upstream already closed. */ } reader?.releaseLock(); },
    });
    return new Response(body, { status: response.status, headers: outgoing });
  } catch {
    cleanup();
    return Response.json({ detail: { code: "backend_unavailable" } }, { status: 503, headers: { "Cache-Control": "no-store" } });
  }
}
