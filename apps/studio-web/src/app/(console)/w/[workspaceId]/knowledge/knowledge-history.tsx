"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Button, ConfirmDialog } from "@enterprise/ui";
import {
  ApiClientError, defaultApiClient, type KnowledgeLifecycle,
  type KnowledgeVersionEntry, type KnowledgeVersionPage,
} from "@enterprise/api-client";
import { knowledgeError, processingError, useKnowledgeRequest } from "./knowledge-view";
import styles from "./knowledge.module.css";

const labels: Record<KnowledgeVersionEntry["status"], string> = {
  draft: "Chờ xử lý",
  ingesting: "Đang xử lý",
  ready: "Sẵn sàng xem lại",
  failed: "Xử lý thất bại",
  published: "Đã xuất bản",
  superseded: "Bản đã được thay thế",
};

export function KnowledgeDocumentHistory({ workspaceId, baseId, actor, documentId, deleted, manage, canWrite, signal, cycle, onVersion, onChanged }: {
  workspaceId: string; baseId: string; actor: string; documentId: string; deleted: boolean; manage: boolean; canWrite: boolean;
  signal: AbortSignal; cycle: number; onVersion: (entry: KnowledgeVersionEntry) => void;
  onChanged: (state: KnowledgeLifecycle) => void;
}) {
  const [history, setHistory] = useState<KnowledgeVersionPage | null>(null);
  const [lifecycle, setLifecycle] = useState<{ state: KnowledgeLifecycle; etag: string | null } | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const writing = useRef(false);
  const { start, cancel } = useKnowledgeRequest(signal);

  const load = useCallback(async (cursor?: string) => {
    const request = start();
    setError("");
    setBusy(true);
    try {
      if (manage && !cursor) {
        const result = await defaultApiClient.getKnowledgeLifecycle(workspaceId, documentId, request);
        if (request.aborted) return;
        if (result.state.base_id !== baseId || result.state.document_id !== documentId) throw new Error("Document identity changed");
        setLifecycle(result);
        if (result.state.state !== "active") {
          setHistory(null);
          return;
        }
      }
      if (deleted) return;
      const page = await defaultApiClient.listKnowledgeVersions(workspaceId, documentId, { cursor, signal: request });
      if (request.aborted) return;
      if (page.document_id !== documentId) throw new Error("Version history identity changed");
      setHistory((previous) => cursor && previous
        ? { ...page, items: [...previous.items, ...page.items] }
        : page);
    } catch (failure) {
      if (!request.aborted) {
        setHistory(null);
        setLifecycle(null);
        setError(knowledgeError(failure));
      }
    } finally {
      if (!request.aborted) setBusy(false);
    }
  }, [baseId, deleted, documentId, manage, start, workspaceId]);

  useEffect(() => {
    void load();
    return cancel;
  }, [load, cancel, cycle]);

  async function change(action: "delete" | "restore") {
    if (!lifecycle?.etag || writing.current) return;
    const request = start();
    writing.current = true;
    setBusy(true);
    setError("");
    setNotice("");
    setConfirm(false);
    const observed = lifecycle.state;
    setLifecycle(null);
    setHistory(null);
    try {
      const result = action === "delete"
        ? await defaultApiClient.deleteKnowledgeDocument(workspaceId, documentId, lifecycle.etag, request)
        : await defaultApiClient.restoreKnowledgeDocument(workspaceId, documentId, lifecycle.etag, request);
      if (request.aborted) return;
      if (result.document_id !== documentId || result.base_id !== baseId) throw new Error("Document identity changed");
      setNotice(action === "delete" ? "Đã xóa tài liệu." : "Đã khôi phục tài liệu.");
      onChanged(result);
    } catch (failure) {
      if (request.aborted) return;
      if (failure instanceof ApiClientError && failure.status < 500) {
        setError(knowledgeError(failure));
        if (failure.status === 412) setNotice("Tải lại trạng thái trước khi xác nhận thao tác mới.");
      } else {
        try {
          const actual = await defaultApiClient.getKnowledgeLifecycle(workspaceId, documentId, request);
          if (request.aborted) return;
          const wanted = action === "delete" ? "deleted" : "active";
          if (actual.state.document_id === documentId && actual.state.base_id === baseId &&
              actual.state.revision === observed.revision + 1 && actual.state.state === wanted) {
            setNotice("Đã đối soát trạng thái tài liệu với máy chủ.");
            onChanged(actual.state);
          } else {
            setError("Chưa xác định được kết quả. Tải lại trạng thái trước khi thao tác.");
          }
        } catch {
          if (!request.aborted) setError("Chưa xác định được kết quả. Tải lại trạng thái trước khi thao tác.");
        }
      }
    } finally {
      if (!request.aborted) {
        writing.current = false;
        setBusy(false);
      }
    }
  }

  async function rebuild(item: KnowledgeVersionEntry) {
    if (!history || writing.current) return;
    const request = start();
    writing.current = true;
    setBusy(true);
    setError("");
    const storageKey = `studio.knowledge.rebuild:${actor}:${workspaceId}:${baseId}:${item.version_id}`;
    try {
      const saved = sessionStorage.getItem(storageKey)?.split("/");
      const key = saved?.[0] ?? crypto.randomUUID();
      const etag = saved?.[1] ?? `"r${history.revision}"`;
      sessionStorage.setItem(storageKey, `${key}/${etag}`);
      let operation = await defaultApiClient.rebuildKnowledgeIndex(workspaceId, item.version_id, etag, key, request);
      if (request.aborted) return;
      for (let count = 0; count < 30; count += 1) {
        if (operation.document_id !== documentId || operation.document_version_id !== item.version_id) {
          throw new Error("Maintenance identity mismatch");
        }
        if (operation.status === "done" || operation.status === "dead") {
          sessionStorage.removeItem(storageKey);
          setNotice(operation.status === "done" ? "Đã khôi phục chỉ mục tìm kiếm." : processingError(operation.error_code));
          return;
        }
        setNotice(operation.status === "queued" ? "Đã tiếp nhận. Đang chờ sửa chỉ mục." : "Đang kiểm tra và sửa chỉ mục.");
        await new Promise<void>((resolve, reject) => {
          const abort = () => { clearTimeout(timer); reject(new DOMException("Aborted", "AbortError")); };
          const timer = setTimeout(() => { request.removeEventListener("abort", abort); resolve(); }, 2000);
          request.addEventListener("abort", abort, { once: true });
          if (request.aborted) abort();
        });
        operation = await defaultApiClient.getKnowledgeMaintenance(workspaceId, operation.operation_id, request);
        if (request.aborted) return;
      }
      setNotice("Máy chủ đang tiếp tục xử lý. Chọn Sửa chỉ mục để kiểm tra cùng yêu cầu.");
    } catch (failure) {
      if (!request.aborted) {
        if (failure instanceof ApiClientError && failure.status < 500) sessionStorage.removeItem(storageKey);
        setError(knowledgeError(failure));
      }
    } finally {
      writing.current = false;
      if (!request.aborted) setBusy(false);
    }
  }

  const state = lifecycle?.state;
  async function retryVersion(item: KnowledgeVersionEntry) {
    if (!history || writing.current) return;
    const reason = item.latest_ingestion_job?.error_code === "authority_expired" ? "reauthorize_expired" : "retry_failed";
    const storageKey = `studio.knowledge.retry:${actor}:${workspaceId}:${baseId}:${item.version_id}`;
    const request = start();
    writing.current = true;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const saved = sessionStorage.getItem(storageKey)?.split("/");
      const valid = saved && saved[1]?.match(/^"r[1-9][0-9]*"$/)
        && (saved[2] === "retry_failed" || saved[2] === "reauthorize_expired");
      const key = valid && saved[0] ? saved[0] : crypto.randomUUID();
      const etag = valid ? saved[1] as string : `"r${history.revision}"`;
      const action = valid ? saved[2] as typeof reason : reason;
      sessionStorage.setItem(storageKey, `${key}/${etag}/${action}`);
      const job = await defaultApiClient.retryKnowledgeVersion(workspaceId, item.version_id, etag, key, action, request);
      if (request.aborted) return;
      if (job.document_version_id !== item.version_id) throw new Error("Retry version identity mismatch");
      sessionStorage.removeItem(storageKey);
      setNotice("Máy chủ đã tiếp nhận yêu cầu xử lý lại.");
      onVersion({
        ...item, status: "draft",
        latest_ingestion_job: {
          ingestion_job_id: job.ingestion_job_id, status: job.status, stage: job.stage,
          attempt: job.attempt, error_code: job.error_code, finished_at: job.finished_at,
        },
      });
      await load();
    } catch (failure) {
      if (request.aborted) return;
      if (failure instanceof ApiClientError && failure.status < 500) {
        sessionStorage.removeItem(storageKey);
        setError(knowledgeError(failure));
      } else {
        setError("Chưa xác định được kết quả. Chọn Xử lý lại để đối soát cùng yêu cầu.");
      }
    } finally {
      writing.current = false;
      if (!request.aborted) setBusy(false);
    }
  }

  return (
    <section className={styles.review} aria-label="Lịch sử phiên bản">
      <h3>Lịch sử phiên bản</h3>
      <Button variant="secondary" onClick={() => void load()} disabled={busy}>Tải lại trạng thái tài liệu</Button>
      {error && <p role="alert">{error}</p>}
      {notice && <p role="status">{notice}</p>}
      {busy && <p role="status">Đang đọc trạng thái tài liệu…</p>}
      {state && state.state !== "active" && <p role="status">
        {state.state === "purged" ? "Đã dọn nội dung" : state.state === "purge_claimed" ? "Đang dọn nội dung" : "Đã xóa"}
        {state.restore_until && <> · Hạn khôi phục {new Date(state.restore_until).toLocaleString("vi-VN")}</>}
      </p>}
      {state?.state === "active" && lifecycle?.etag && (
        <Button variant="danger" disabled={busy} onClick={() => setConfirm(true)}>Xóa tài liệu</Button>
      )}
      {state?.restore_eligible_by_time && lifecycle?.etag && (
        <Button variant="secondary" disabled={busy} onClick={() => void change("restore")}>Khôi phục</Button>
      )}
      {history?.publication_suspended && <p>Cần xem lại và xuất bản để tài liệu xuất hiện trở lại trong tìm kiếm.</p>}
      {history?.items.length === 0 && <p>Chưa có phiên bản bạn được xem.</p>}
      {history && <ol className={styles.list}>
        {history.items.map((item) => <li key={item.version_id}>
          <strong>Phiên bản {item.version}</strong>
          <p>{labels[item.status]}{history.serving_version_id === item.version_id && " · Đang phục vụ tìm kiếm"}</p>
          {item.latest_ingestion_job?.error_code && <p>{processingError(item.latest_ingestion_job.error_code)}</p>}
          {(item.latest_ingestion_job || (manage && ["ready", "published"].includes(item.status))) &&
            <Button variant="secondary" onClick={() => onVersion(item)}>Mở phiên bản {item.version}</Button>}
          {manage && ["ready", "published", "superseded"].includes(item.status) &&
            <Button variant="secondary" disabled={busy} onClick={() => void rebuild(item)}>Sửa chỉ mục phiên bản {item.version}</Button>}
          {canWrite && item.status === "failed" && item.latest_ingestion_job?.error_code &&
            ["authority_expired", "backend_unavailable", "dependency_unavailable"].includes(item.latest_ingestion_job.error_code) &&
            <Button variant="secondary" disabled={busy} onClick={() => void retryVersion(item)}>Xử lý lại phiên bản {item.version}</Button>}
        </li>)}
      </ol>}
      {history?.next_cursor && <Button variant="secondary" disabled={busy}
        onClick={() => void load(history.next_cursor ?? undefined)}>Xem thêm phiên bản</Button>}
      <ConfirmDialog isOpen={confirm} onClose={() => setConfirm(false)} onConfirm={() => void change("delete")}
        isDestructive title="Xóa tài liệu" confirmLabel="Xác nhận xóa"
        message={`Tài liệu ${documentId} sẽ dừng phục vụ tìm kiếm và mở nguồn. Bạn có 30 ngày để yêu cầu khôi phục.`} />
    </section>
  );
}
