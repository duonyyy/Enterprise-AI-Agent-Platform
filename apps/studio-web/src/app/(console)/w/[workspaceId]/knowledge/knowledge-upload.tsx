"use client";

import { useRef, useState, type FormEvent } from "react";
import { Button } from "@enterprise/ui";
import {
  ApiClientError, KNOWLEDGE_UPLOAD_FORMATS, defaultApiClient, type KnowledgeReceipt,
  type KnowledgeUploadMetadata,
} from "@enterprise/api-client";
import { knowledgeError, useKnowledgeRequest } from "./knowledge-view";
import styles from "./knowledge.module.css";

interface PendingUpload {
  key: string;
  documentId?: string;
  fingerprint: string;
}

function readPending(storageKey: string): PendingUpload | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(storageKey) ?? "null") as PendingUpload | null;
    if (value && /^[a-f0-9-]{36}$/i.test(value.key) && /^[a-f0-9]{64}$/.test(value.fingerprint)) return value;
  } catch {
    // A missing tab store is handled by the current in-memory intent.
  }
  return null;
}

async function sha256(data: BufferSource) {
  const hash = await crypto.subtle.digest("SHA-256", data);
  return Array.from(new Uint8Array(hash), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export function KnowledgeUpload({ actor, workspaceId, baseId, documentId, signal, onReceipt }: {
  actor: string; workspaceId: string; baseId: string; documentId?: string; signal: AbortSignal;
  onReceipt: (receipt: KnowledgeReceipt) => void;
}) {
  const storageKey = `studio.knowledge.pending:${actor}:${workspaceId}:${baseId}`;
  const [pending, setPending] = useState(() => readPending(storageKey));
  const [retry, setRetry] = useState(false);
  const [phase, setPhase] = useState<"idle" | "checking" | "sending" | "reconciling">("idle");
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const busy = useRef(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const { start } = useKnowledgeRequest(signal);

  function updatePending(value: PendingUpload | null) {
    try {
      if (value) sessionStorage.setItem(storageKey, JSON.stringify(value));
      else sessionStorage.removeItem(storageKey);
    } catch {
      // Keep the same intent in memory when the browser blocks storage.
    }
    setPending(value);
  }

  function receive(receipt: KnowledgeReceipt) {
    onReceipt(receipt);
    setError("");
    if (receipt.receipt_phase === "accepted" || receipt.receipt_phase === "failed" || receipt.receipt_phase === "expired") {
      updatePending(null);
      if (fileInput.current) fileInput.current.value = "";
      setMessage(receipt.receipt_phase === "accepted" ? "Máy chủ đã tiếp nhận tệp." : "");
    } else {
      setMessage("Máy chủ chưa xác nhận đã tiếp nhận tệp.");
    }
  }

  async function reconcile(intent: PendingUpload, request: AbortSignal) {
    setPhase("reconciling");
    try {
      const receipt = await defaultApiClient.lookupKnowledgeUpload(workspaceId, baseId, intent.key, request);
      if (!request.aborted) {
        receive(receipt);
        setRetry(receipt.receipt_phase === "unknown" || receipt.receipt_phase === "reserved");
      }
    } catch (failure) {
      if (request.aborted) return;
      if (failure instanceof ApiClientError && failure.status === 404 && failure.errorCode === "not_found") {
        setRetry(true);
        setMessage("Chưa tìm thấy xác nhận. Bạn có thể gửi lại đúng tệp cho lượt tải lên này.");
      } else if (failure instanceof ApiClientError && failure.errorCode === "receipt_expired") {
        updatePending(null);
        setMessage("Lượt tiếp nhận đã hết hạn. Kiểm tra danh sách tài liệu trước khi tải lại.");
      } else {
        setError(knowledgeError(failure));
      }
    }
  }

  async function checkReceipt() {
    if (!pending || busy.current) return;
    const request = start();
    busy.current = true;
    setError("");
    setRetry(false);
    try {
      await reconcile(pending, request);
    } finally {
      if (!request.aborted) {
        busy.current = false;
        setPhase("idle");
      }
    }
  }

  async function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy.current || (pending && !retry)) return;
    const file = fileInput.current?.files?.[0];
    if (!file) return;
    setError("");
    setMessage("");
    const filename = file.name.normalize("NFC").trim();
    const dot = filename.lastIndexOf(".");
    const extension = filename.slice(dot).toLowerCase();
    const format = Object.entries(KNOWLEDGE_UPLOAD_FORMATS).find(([key]) => key === extension)?.[1];
    if (!format || dot < 1) {
      setError("Chọn tệp TXT, Markdown, PDF, DOCX hoặc PPTX.");
      return;
    }
    if (!file.size || file.size > format.bytes || Array.from(filename).length > 180
      || new TextEncoder().encode(filename).length > 512 || /[/\\:\p{C}]/u.test(filename)) {
      setError("Kiểm tra tên và dung lượng tệp theo giới hạn bên dưới.");
      return;
    }
    const request = start();
    busy.current = true;
    setPhase("checking");
    let intent: PendingUpload | null = null;
    try {
      const metadata: KnowledgeUploadMetadata = {
        title: filename, filename, size_bytes: file.size, declared_mime: format.mime,
        checksum_sha256: await sha256(await file.arrayBuffer()),
      };
      const fingerprint = await sha256(new TextEncoder().encode(JSON.stringify(metadata)));
      if (request.aborted) return;
      if (pending && pending.fingerprint !== fingerprint) {
        setError("Hãy chọn lại tệp gốc với cùng tên và nội dung.");
        return;
      }
      intent = pending ?? { key: crypto.randomUUID(), documentId, fingerprint };
      updatePending(intent);
      setRetry(false);
      setPhase("sending");
      const receipt = await defaultApiClient.uploadKnowledgeDocument(
        workspaceId, { baseId, documentId: intent.documentId }, intent.key, metadata, file, request,
      );
      if (!request.aborted) receive(receipt);
    } catch (failure) {
      if (request.aborted) return;
      setError(knowledgeError(failure));
      if (intent) {
        const rejected = failure instanceof ApiClientError && [400, 401, 403, 404, 413, 415, 422, 429].includes(failure.status);
        if (!pending && rejected) updatePending(null);
        else {
          setMessage("Đang kiểm tra kết quả của lượt tải lên.");
          await reconcile(intent, request);
        }
      }
    } finally {
      if (!request.aborted) {
        busy.current = false;
        setPhase("idle");
      }
    }
  }

  return (
    <section className={styles.panel} aria-labelledby="knowledge-upload">
      <h2 id="knowledge-upload">{documentId ? "Tải phiên bản mới" : "Tải tài liệu lên"}</h2>
      <form className={styles.form} onSubmit={upload}>
        <label className={styles.field}>
          Tệp tài liệu
          <input ref={fileInput} type="file" accept={Object.keys(KNOWLEDGE_UPLOAD_FORMATS).join(",")}
            aria-describedby="knowledge-formats" disabled={phase !== "idle"} required />
        </label>
        <p className={styles.secondary} id="knowledge-formats">
          TXT/Markdown tối đa 5 MiB, DOCX tối đa 10 MiB, PDF/PPTX tối đa 25 MiB.
          Khả năng xử lý PDF và Office phụ thuộc cấu hình của workspace.
        </p>
        <div className={styles.actions}>
          {(!pending || retry) && (
            <Button type="submit" isLoading={phase === "checking" || phase === "sending"} disabled={phase !== "idle"}>
              {retry ? "Gửi lại cùng lượt tải lên" : "Tải lên"}
            </Button>
          )}
          {pending && (
            <Button type="button" variant="secondary" onClick={() => void checkReceipt()} disabled={phase !== "idle"}>
              Kiểm tra tiếp nhận
            </Button>
          )}
        </div>
      </form>
      {phase !== "idle" && <p role="status">
        {phase === "checking" ? "Đang kiểm tra tệp…" : phase === "sending" ? "Đang truyền tệp…" : "Đang kiểm tra tiếp nhận…"}
      </p>}
      {message && <p role="status">{message}</p>}
      {error && <p role="alert">{error}</p>}
    </section>
  );
}
