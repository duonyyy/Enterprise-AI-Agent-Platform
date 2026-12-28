"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Button, PageHeader } from "@enterprise/ui";
import {
  ApiClientError, defaultApiClient, RuntimeApiClient, isRunTerminal,
  RUN_INPUT_MAX_BYTES, RUN_STATUS_LABELS,
  type AgentDraftMetadata, type AgentPublication, type RunMetadataResponse, type RunResultResponse,
  type KnowledgeSource,
} from "@enterprise/api-client";
import { useWorkspaceSession } from "../workspace-context";
import { clearRunIntent, readRunIntent, storeRunIntent, type RunIntent } from "../../../../../features/runs/run-intent";
import { monitorRun, CONNECTION_LABELS, type RunConnection } from "../../../../../features/runs/run-monitor";
import styles from "./runs.module.css";
import { SourceDialog } from "../knowledge/knowledge-search";
import { LocationList } from "../knowledge/knowledge-view";

const runtime = new RuntimeApiClient(defaultApiClient);
type Submission = { kind: "idle" } | { kind: "sending" | "unknown"; intent: RunIntent; question: string };
type RunView = { kind: "empty" | "loading" } | {
  kind: "run"; metadata: RunMetadataResponse; result: RunResultResponse | null;
};

const runErrors: Partial<Record<NonNullable<RunMetadataResponse["error_code"]>, string>> = {
  execution_capability_unsupported: "Agent sử dụng tính năng chưa được hỗ trợ hoặc đọc tài liệu chưa được bật.",
  knowledge_evidence_unavailable: "Không đủ tài liệu được phép đọc để trả lời câu hỏi này.",
  context_budget_exceeded: "Nội dung quá dài để Agent xử lý trong một lần. Hãy rút ngắn câu hỏi hoặc chia thành nhiều câu.",
  token_budget_exceeded: "Lần chạy đã đạt giới hạn độ dài cho câu hỏi và câu trả lời.",
};

function message(error: unknown): string {
  if (error instanceof ApiClientError) {
    if (error.status === 401) return "Phiên đăng nhập đã hết hạn. Hãy đăng nhập lại.";
    if (error.status === 403 || error.status === 404) return "Bạn không còn quyền truy cập hoặc nội dung không còn khả dụng.";
    if (error.status === 410) return "Kết quả đã hết thời hạn lưu trữ.";
    if (error.status === 409) return "Yêu cầu xung đột hoặc kết quả chưa khả dụng. Giữ nguyên câu hỏi khi kiểm tra lại.";
    if (error.status === 429) return "Đã đạt giới hạn yêu cầu hoặc ngân sách. Hãy kiểm tra lại sau.";
    if (error.status === 400 || error.status === 422) return "Yêu cầu chưa hợp lệ. Hãy kiểm tra câu hỏi và phiên bản Agent.";
    if (error.status >= 500) return "Dịch vụ tạm thời không khả dụng. Chưa thể xác minh kết quả.";
  }
  return "Chưa nhận được phản hồi hợp lệ. Hãy kiểm tra lại trạng thái.";
}

export function RunConsole({ workspaceId }: { workspaceId: string }) {
  const session = useWorkspaceSession();
  const scope = useMemo(() => ({ signal: session.requestSignal, key: crypto.randomUUID() }), [session.requestSignal]);
  if (session.currentWorkspaceId !== workspaceId || session.requestSignal.aborted) return null;
  return <ScopedConsole key={`${workspaceId}:${session.currentUser.user_id}:${scope.key}`}
    workspaceId={workspaceId} actor={session.currentUser.user_id} signal={session.requestSignal} />;
}

function ScopedConsole({ workspaceId, actor, signal }: { workspaceId: string; actor: string; signal: AbortSignal }) {
  const [agents, setAgents] = useState<AgentDraftMetadata[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [agent, setAgent] = useState("");
  const [publications, setPublications] = useState<AgentPublication[]>([]);
  const [publicationId, setPublicationId] = useState("");
  const [question, setQuestion] = useState("");
  const [submission, setSubmission] = useState<Submission>({ kind: "idle" });
  const submitLock = useRef(false);
  const [ready, setReady] = useState(false);
  const [loadingAgents, setLoadingAgents] = useState(false);
  const [loadingPublications, setLoadingPublications] = useState(false);
  const [catalogError, setCatalogError] = useState("");
  const [error, setError] = useState("");
  const [runId, setRunId] = useState<string | null>(null);
  const [view, setView] = useState<RunView>({ kind: "empty" });
  const [source, setSource] = useState<KnowledgeSource | null>(null);
  const [availability, setAvailability] = useState("");
  const [paused, setPaused] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [cancelling, setCancelling] = useState(false);
  const lifetime = useRef<AbortController | null>(null);
  const monitoring = useRef<AbortController | null>(null);
  const eventCursor = useRef({ runId: "", sequence: 0 });
  const [connection, setConnection] = useState<RunConnection>("connecting");
  const [scopeActive, setScopeActive] = useState(true);
  const viewGeneration = useRef(0);

  // Cleanup aborts HTTP only. Server-side cancellation always requires the explicit action.
  useEffect(() => {
    const controller = new AbortController();
    lifetime.current = controller;
    const abort = () => { controller.abort(); setScopeActive(false); setView({ kind: "empty" }); setSource(null); setQuestion(""); };
    if (signal.aborted) controller.abort();
    else signal.addEventListener("abort", abort, { once: true });
    try {
      const pending = readRunIntent(sessionStorage, actor, workspaceId);
      if (pending) setSubmission({ kind: "unknown", intent: pending, question: "" });
      const url = new URL(window.location.href);
      setRunId(url.searchParams.get("run"));
      setAgent(url.searchParams.get("agent") ?? "");
      setReady(true);
    } catch {
      setError("Không thể đọc thông tin khôi phục yêu cầu. Hãy bật bộ nhớ phiên của trình duyệt rồi tải lại.");
    }
    return () => { controller.abort(); signal.removeEventListener("abort", abort); };
  }, [actor, workspaceId, signal]);

  const loadAgents = useCallback(async (next: string | null = null) => {
    const request = lifetime.current?.signal;
    if (!request || request.aborted) return;
    setLoadingAgents(true); setCatalogError("");
    try {
      const page = await defaultApiClient.listAgents(workspaceId, { limit: 50, cursor: next ?? undefined, signal: request });
      if (request.aborted) return;
      setAgents((previous) => next ? [...previous, ...page.items] : page.items); setCursor(page.next_cursor);
    } catch (failure) {
      if (!request.aborted) { setAgents([]); setPublications([]); setPublicationId(""); setCatalogError(message(failure)); }
    } finally { if (!request.aborted) setLoadingAgents(false); }
  }, [workspaceId]);

  useEffect(() => { if (ready) void loadAgents(); }, [ready, loadAgents]);
  useEffect(() => {
    setPublications([]); setPublicationId("");
    if (!agent || !ready) return;
    const controller = new AbortController();
    const parent = lifetime.current?.signal;
    const abort = () => controller.abort();
    if (parent?.aborted) controller.abort();
    else parent?.addEventListener("abort", abort, { once: true });
    setLoadingPublications(true); setCatalogError("");
    void defaultApiClient.listAgentPublications(workspaceId, agent, controller.signal).then((page) => {
      if (controller.signal.aborted) return;
      const environment = new URL(window.location.href).searchParams.get("environment");
      setPublications(page.items);
      setPublicationId((page.items.find((item) => item.environment === environment) ?? page.items[0])?.publication_id ?? "");
    }).catch((failure: unknown) => {
      if (!controller.signal.aborted) setCatalogError(message(failure));
    }).finally(() => { if (!controller.signal.aborted) setLoadingPublications(false); });
    return () => { controller.abort(); parent?.removeEventListener("abort", abort); };
  }, [agent, workspaceId, ready]);

  useEffect(() => {
    if (!runId || !ready || cancelling) return;
    const id = runId;
    const controller = new AbortController();
    monitoring.current = controller;
    const parent = lifetime.current?.signal;
    const abort = () => controller.abort();
    if (parent?.aborted) controller.abort();
    else parent?.addEventListener("abort", abort, { once: true });
    if (eventCursor.current.runId !== id) eventCursor.current = { runId: id, sequence: 0 };
    setView({ kind: "loading" }); setSource(null); setPaused(false);
    const focus = () => { controller.abort(); setRefresh((value) => value + 1); };
    void monitorRun({ client: runtime, workspaceId, runId: id, signal: controller.signal,
      cursor: eventCursor.current,
      snapshot: (metadata, result) => {
        if (!controller.signal.aborted) { setView({ kind: "run", metadata, result }); setError(""); }
      },
      connection: (state) => { if (!controller.signal.aborted) setConnection(state); },
      clear: (reason) => {
        if (!controller.signal.aborted) {
          setView({ kind: "empty" });
          setSource(null); setError(reason); setPaused(true);
        }
      },
    });
    window.addEventListener("focus", focus);
    return () => { controller.abort(); parent?.removeEventListener("abort", abort); window.removeEventListener("focus", focus); };
  }, [runId, workspaceId, ready, refresh, cancelling]);

  function openRun(id: string | null) {
    viewGeneration.current++;
    monitoring.current?.abort();
    setCancelling(false);
    setView({ kind: "empty" }); setSource(null); setError(""); setRunId(id); setRefresh((value) => value + 1);
    const url = new URL(window.location.href);
    if (id) url.searchParams.set("run", id); else url.searchParams.delete("run");
    window.history.replaceState(null, "", `${url.pathname}${url.search}`);
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const request = lifetime.current?.signal;
    if (!ready || submitLock.current || !request || request.aborted) return;
    const publication = publications.find((item) => item.publication_id === publicationId);
    const text = submission.kind !== "idle" && submission.question ? submission.question : question.trim();
    if (submission.kind === "idle" && !publication) return;
    const intent = submission.kind === "idle" ? {
      actor, workspace: workspaceId, version: publication?.agent_version_id ?? "", key: crypto.randomUUID(),
      environment: publication?.environment,
    } : submission.intent;
    const inputs = { question: text, environment: intent.environment };
    if (!text) { setError("Hãy nhập câu hỏi."); return; }
    if (new TextEncoder().encode(JSON.stringify(inputs)).length > RUN_INPUT_MAX_BYTES) {
      setError("Hãy rút ngắn câu hỏi để gửi được trong một lần."); return;
    }
    submitLock.current = true;
    try { storeRunIntent(sessionStorage, intent); }
    catch {
      submitLock.current = false;
      setError("Chưa gửi câu hỏi vì không lưu được mã khôi phục. Hãy bật bộ nhớ phiên rồi thử lại."); return;
    }
    try {
      openRun(null); setAvailability("");
      setSubmission({ kind: "sending", intent, question: text }); setError(""); setView({ kind: "empty" });
      const accepted = await runtime.startRun({ workspace_id: workspaceId, agent_version_id: intent.version,
        inputs }, intent.key, request);
      if (request.aborted) return;
      // Persist the durable run link before dropping recovery metadata.
      openRun(accepted.run_id); clearRunIntent(sessionStorage, intent);
      setSubmission({ kind: "idle" });
      setAvailability(accepted.execution_available ? "" : "Yêu cầu đã được tiếp nhận nhưng chưa có bộ thực thi được cấu hình.");
    } catch (failure) {
      if (request.aborted) return;
      if (failure instanceof ApiClientError && [400, 401, 403, 404, 413, 415, 422, 429].includes(failure.status)) {
        clearRunIntent(sessionStorage, intent);
        setSubmission({ kind: "idle" }); setError(message(failure)); return;
      }
      setSubmission({ kind: "unknown", intent, question: text });
      setError(`${message(failure)} Chưa xác minh được lần gửi này; kiểm tra lại bằng cùng yêu cầu để tránh chạy trùng.`);
    } finally { submitLock.current = false; }
  }

  async function cancel() {
    const request = lifetime.current?.signal;
    if (!runId || !request || request.aborted || cancelling) return;
    const targetRun = runId;
    const generation = viewGeneration.current;
    monitoring.current?.abort();
    setCancelling(true); setView({ kind: "empty" }); setSource(null); setError("");
    try {
      const response = await runtime.cancelRun(workspaceId, runId, request);
      if (request.aborted || viewGeneration.current !== generation || eventCursor.current.runId !== targetRun) return;
      setView({ kind: "empty" }); setRefresh((value) => value + 1);
      setAvailability(response.status === "cancelled" ? "Đã hủy lần chạy. Chi phí đã phát sinh vẫn được đối soát theo backend." : "");
    } catch (failure) {
      if (!request.aborted && viewGeneration.current === generation) { setView({ kind: "empty" }); setError(`${message(failure)} Hãy kiểm tra trạng thái trước khi hủy lại.`); setPaused(true); }
    } finally { if (!request.aborted && viewGeneration.current === generation) setCancelling(false); }
  }

  const locked = submission.kind !== "idle";
  const metadata = view.kind === "run" ? view.metadata : null;
  if (!scopeActive || signal.aborted) return null;
  return <div className={styles.page}>
    <PageHeader title="Hỏi đáp với Agent" description="Chọn phiên bản đã phát hành và gửi một câu hỏi."
      breadcrumbs={[{ label: "Workspace", href: `/w/${workspaceId}/overview` }, { label: "Hỏi đáp", isCurrent: true }]} />
    <div className={styles.columns}>
      <section className={styles.panel}>
        <h2>Câu hỏi mới</h2>
        <form className={styles.form} onSubmit={(event) => void submit(event)}>
          <label className={styles.field}>Agent
            <select className={styles.control}
              value={agent} disabled={locked || loadingAgents || !ready} onChange={(event) => setAgent(event.target.value)}>
              <option value="">Chọn Agent</option>
              {agents.map((item) => <option key={item.agent_id} value={item.agent_id}>{item.display_name}</option>)}
            </select>
          </label>
          {loadingAgents ? <p role="status">Đang tải Agent…</p> : !agents.length && !catalogError ? <p>Chưa có Agent được phép xem trong workspace này.</p> : null}
          {cursor && <Button type="button" disabled={locked || loadingAgents} onClick={() => void loadAgents(cursor)}>Tải thêm Agent</Button>}
          {catalogError && <p role="alert">{catalogError} <Button type="button" onClick={() => void loadAgents()}>Tải lại</Button></p>}
          <label className={styles.field}>Môi trường và phiên bản đã phát hành
            <select className={styles.control}
              value={publicationId} disabled={locked || loadingPublications} onChange={(event) => setPublicationId(event.target.value)}>
              <option value="">Chọn bản phát hành</option>
              {publications.map((item) => <option key={item.publication_id} value={item.publication_id}>{item.environment} · phiên bản {item.version}</option>)}
            </select>
          </label>
          {loadingPublications ? <p role="status">Đang tải bản phát hành…</p> : agent && !publications.length && !catalogError ? <p>Agent chưa có bản phát hành trong môi trường. Hãy phát hành tại trang AI Agents.</p> : null}
          <label htmlFor="run-question">Câu hỏi</label>
          <textarea id="run-question" rows={6} required value={question}
            disabled={!ready || submission.kind === "sending" || (submission.kind === "unknown" && !!submission.question)}
            onChange={(event) => setQuestion(event.target.value)}
            className={styles.control} />
          {locked && <p role="status">Lần gửi trước chưa được xác minh. {submission.question ? "Giữ nguyên câu hỏi để kiểm tra lại." : "Nhập lại đúng câu hỏi trước đó; hệ thống sẽ dùng cùng mã yêu cầu, không tạo mã mới."}</p>}
          <Button type="submit" variant="copper" isLoading={submission.kind === "sending"}
            disabled={!ready || (!locked && !publicationId) || !question.trim()}>{locked ? "Kiểm tra lại yêu cầu" : "Gửi câu hỏi"}</Button>
          <p className={styles.muted}>Mỗi lần gửi là một câu hỏi độc lập. Agent có gắn tài liệu chỉ trả lời khi tìm được nguồn mà bạn được phép đọc.</p>
        </form>
      </section>
      <section aria-label="Kết quả câu hỏi" className={styles.panel}>
        <h2>Kết quả</h2>
        {error && <p role="alert">{error}</p>}
        {availability && <p role="status">{availability}</p>}
        {runId && <p role="status" aria-live="polite" aria-atomic="true">{CONNECTION_LABELS[connection]}</p>}
        {view.kind === "loading" && <p role="status">Đang kiểm tra trạng thái…</p>}
        {!runId && view.kind === "empty" && !error && <p>Kết quả sẽ xuất hiện sau khi backend tiếp nhận và xử lý câu hỏi.</p>}
        {metadata && <>
          <p role="status">{RUN_STATUS_LABELS[metadata.status]}</p>
          {metadata.error_code && <p role="alert">{runErrors[metadata.error_code] ?? `Mã xử lý: ${metadata.error_code}`}</p>}
          {view.kind === "run" && view.result && <>
            {view.result.outcome === "refusal" && <p>Model từ chối trả lời yêu cầu này.</p>}
            <div className={styles.answer}>{view.result.output.text}</div>
            {view.result.output.sources?.length ? <div>
              <h3>Nguồn đã cung cấp cho câu trả lời</h3>
              <ol>{view.result.output.sources.map((item, index) => <li key={`${item.document_version_id}:${item.chunk_id}`}>
                <Button onClick={() => setSource(item)}>Mở nguồn {index + 1}</Button>
                <LocationList locators={item.locators} />
              </li>)}</ol>
            </div> : <p className={styles.muted}>Kết quả này không có nguồn tài liệu được backend xác minh.</p>}
          </>}
          {!isRunTerminal(metadata.status) && <Button variant="danger" isLoading={cancelling} onClick={() => void cancel()}>Hủy lần chạy</Button>}
          <details><summary>Thông tin lần chạy</summary><p className={styles.identity}>{metadata.run_id}</p></details>
        </>}
        {paused && <p role="status">Đã tạm dừng kiểm tra tự động. Bấm kiểm tra lại để lấy trạng thái và nội dung còn được phép đọc.</p>}
        {runId && <div className={styles.actions}>
          <Button disabled={cancelling} onClick={() => { monitoring.current?.abort(); setRefresh((value) => value + 1); }}>{paused ? "Thử kết nối lại" : "Kiểm tra trạng thái"}</Button>
          <a className={styles.link} href={`?run=${encodeURIComponent(runId)}`}>Liên kết lần chạy</a>
          <Button onClick={() => { openRun(null); setAvailability(""); }}>Đóng kết quả</Button>
        </div>}
      </section>
    </div>
    {source && <SourceDialog workspaceId={workspaceId} descriptor={source} signal={signal}
      onUnavailable={() => {
        monitoring.current?.abort();
        setConnection("paused");
        setView({ kind: "empty" }); setSource(null);
        setError("Chưa xác minh được nguồn. Nội dung trả lời đã được ẩn; hãy kiểm tra trạng thái để đọc lại."); setPaused(true);
      }}
      onClose={() => setSource(null)} onDenied={() => {
        monitoring.current?.abort();
        setConnection("paused");
        setView({ kind: "empty" }); setSource(null);
        setError("Nguồn không còn được phép đọc. Nội dung trả lời đã được ẩn."); setPaused(true);
      }} />}
  </div>;
}
