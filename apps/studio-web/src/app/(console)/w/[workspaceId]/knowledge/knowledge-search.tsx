"use client";

import * as Dialog from "@radix-ui/react-dialog";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Button, Input } from "@enterprise/ui";
import {
  KNOWLEDGE_QUERY_MAX_BYTES, defaultApiClient, type KnowledgeSearchResult, type KnowledgeSource,
  type KnowledgeSourceResult,
} from "@enterprise/api-client";
import { isDenied, knowledgeError, LocationList, useKnowledgeRequest } from "./knowledge-view";
import styles from "./knowledge.module.css";

export function KnowledgeSearch({ workspaceId, baseId, signal }: {
  workspaceId: string; baseId: string; signal: AbortSignal;
}) {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<KnowledgeSearchResult | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [source, setSource] = useState<KnowledgeSource | null>(null);
  const { start } = useKnowledgeRequest(signal);

  async function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = query.trim();
    setSource(null);
    setResults(null);
    if (!value || new TextEncoder().encode(value).length > KNOWLEDGE_QUERY_MAX_BYTES) {
      setError("Hãy nhập truy vấn ngắn hơn. Giới hạn là 8 KiB văn bản UTF-8.");
      return;
    }
    const request = start();
    setError("");
    setBusy(true);
    try {
      const response = await defaultApiClient.searchKnowledge(workspaceId, baseId, value, request);
      if (!request.aborted) setResults(response);
    } catch (failure) {
      if (!request.aborted) setError(knowledgeError(failure, "Kho không còn khả dụng với tài khoản này."));
    } finally {
      if (!request.aborted) setBusy(false);
    }
  }

  return (
    <section className={styles.panel} aria-labelledby="knowledge-search">
      <h2 id="knowledge-search">Tìm kiếm trong kho</h2>
      <form onSubmit={search} className={styles.form}>
        <Input label="Nội dung tìm kiếm" value={query} onChange={(event) => setQuery(event.target.value)}
          required maxLength={KNOWLEDGE_QUERY_MAX_BYTES} />
        <Button type="submit" isLoading={busy}>Tìm kiếm</Button>
      </form>
      {error && <p role="alert">{error}</p>}
      {results?.hits.length === 0 && <p role="status">Không có kết quả trong các tài liệu đã xuất bản mà bạn được đọc.</p>}
      {results && results.hits.length > 0 && (
        <ol className={styles.list}>
          {results.hits.map((hit) => (
            <li key={hit.source.chunk_id}>
              <p className={styles.text}>{hit.snippet}</p>
              <Button variant="secondary" onClick={() => setSource(hit.source)}>Mở nguồn</Button>
              <LocationList locators={hit.source.locators} />
            </li>
          ))}
        </ol>
      )}
      {source && <SourceDialog
        key={`${source.document_version_id}/${source.chunk_id}`}
        workspaceId={workspaceId} descriptor={source} signal={signal}
        onClose={() => setSource(null)} onDenied={() => setResults(null)}
      />}
    </section>
  );
}

export function SourceDialog({ workspaceId, descriptor, signal, onClose, onDenied, onUnavailable }: {
  workspaceId: string; descriptor: KnowledgeSource; signal: AbortSignal;
  onClose: () => void; onDenied: () => void;
  onUnavailable?: () => void;
}) {
  const [result, setResult] = useState<KnowledgeSourceResult | null>(null);
  const [error, setError] = useState("");
  const denied = useRef(onDenied);
  denied.current = onDenied;
  const unavailable = useRef(onUnavailable);
  unavailable.current = onUnavailable;
  const opener = useRef<HTMLElement | null>(null);
  const { start, cancel } = useKnowledgeRequest(signal);

  useEffect(() => {
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      clearTimeout(timer);
      const request = start();
      try {
        const response = await defaultApiClient.openKnowledgeSource(workspaceId, descriptor, request);
        if (request.aborted) return;
        const source = response.source;
        if (source.base_id !== descriptor.base_id || source.document_id !== descriptor.document_id
          || source.document_version_id !== descriptor.document_version_id || source.chunk_id !== descriptor.chunk_id
          || source.content_sha256 !== descriptor.content_sha256 || source.normalized_sha256 !== descriptor.normalized_sha256
          || source.normalized_text_sha256 !== descriptor.normalized_text_sha256) {
          throw new Error("Source identity mismatch");
        }
        setError("");
        setResult(response);
        timer = setTimeout(() => void load(), 20_000);
      } catch (failure) {
        if (request.aborted) return;
        setResult(null);
        unavailable.current?.();
        if (isDenied(failure)) denied.current();
        setError(knowledgeError(failure, "Nguồn này không còn khả dụng hoặc quyền truy cập đã thay đổi."));
      }
    }
    const recheck = () => { void load(); };
    recheck();
    window.addEventListener("focus", recheck);
    return () => {
      clearTimeout(timer);
      cancel();
      window.removeEventListener("focus", recheck);
    };
  }, [workspaceId, descriptor, start, cancel]);

  return (
    <Dialog.Root open onOpenChange={(open) => { if (!open) onClose(); }}>
      <Dialog.Portal>
        <Dialog.Overlay className={styles.overlay} />
        <Dialog.Content className={styles.dialog}
          onCloseAutoFocus={(event) => { event.preventDefault(); opener.current?.focus(); }}>
          <Dialog.Title>Mở nguồn</Dialog.Title>
          <Dialog.Description>Nội dung của đoạn nguồn đã chọn.</Dialog.Description>
          {error ? <p role="alert">{error}</p> : result ? (
            <>
              <pre className={styles.text}>{result.text}</pre>
              <LocationList locators={result.source.locators} />
              <details className={styles.details}>
                <summary>Định danh nguồn</summary>
                <dl className={styles.identity}>
                  <dt>Tài liệu</dt><dd>{result.source.document_id}</dd>
                  <dt>Phiên bản</dt><dd>{result.source.document_version_id}</dd>
                  <dt>Đoạn trích</dt><dd>{result.source.chunk_id}</dd>
                </dl>
              </details>
            </>
          ) : <p role="status">Đang mở nguồn…</p>}
          <Dialog.Close asChild><Button variant="secondary">Đóng</Button></Dialog.Close>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
