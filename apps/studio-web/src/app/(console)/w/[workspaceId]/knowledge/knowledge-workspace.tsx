"use client";

import { useEffect, useState } from "react";
import { Button, EmptyState, PageHeader } from "@enterprise/ui";
import {
  defaultApiClient, type KnowledgeBase, type KnowledgeDocument, type KnowledgePage,
  type KnowledgeReceipt, type KnowledgeVersionEntry,
} from "@enterprise/api-client";
import { useWorkspaceSession } from "../workspace-context";
import { KnowledgeSearch } from "./knowledge-search";
import { KnowledgeDocumentHistory } from "./knowledge-history";
import { KnowledgeUpload } from "./knowledge-upload";
import { KnowledgeVersion } from "./knowledge-version";
import { knowledgeError, useKnowledgeRequest, versionIdPattern } from "./knowledge-view";
import styles from "./knowledge.module.css";

type VersionLink = { documentId: string; versionId: string; receipt?: KnowledgeReceipt; entry?: KnowledgeVersionEntry };

function readLink(): (VersionLink & { baseId: string }) | null {
  const query = new URLSearchParams(window.location.search);
  const baseId = query.get("base");
  const documentId = query.get("document");
  const versionId = query.get("version");
  return baseId && documentId && versionId && [baseId, documentId, versionId].every((value) => versionIdPattern.test(value))
    ? { baseId, documentId, versionId } : null;
}

function writeLink(baseId: string, version: VersionLink | null) {
  const url = new URL(window.location.href);
  for (const name of ["base", "document", "version"]) url.searchParams.delete(name);
  if (version) {
    url.searchParams.set("base", baseId);
    url.searchParams.set("document", version.documentId);
    url.searchParams.set("version", version.versionId);
  }
  window.history.replaceState(window.history.state, "", url);
}

export function KnowledgeWorkspace() {
  const { currentUser, currentWorkspaceId, requestSignal } = useWorkspaceSession();
  const [aborted, setAborted] = useState(false);
  useEffect(() => {
    const clear = () => setAborted(true);
    setAborted(requestSignal.aborted);
    requestSignal.addEventListener("abort", clear, { once: true });
    return () => requestSignal.removeEventListener("abort", clear);
  }, [requestSignal]);

  if (aborted || requestSignal.aborted) return null;
  return <WorkspaceKnowledge key={`${currentUser.user_id}:${currentWorkspaceId}`}
    actor={currentUser.user_id} workspaceId={currentWorkspaceId} signal={requestSignal} />;
}

function WorkspaceKnowledge({ actor, workspaceId, signal }: { actor: string; workspaceId: string; signal: AbortSignal }) {
  const [bases, setBases] = useState<KnowledgePage<KnowledgeBase> | null>(null);
  const [selectedId, setSelectedId] = useState("");
  const [base, setBase] = useState<KnowledgeBase | null>(null);
  const [baseError, setBaseError] = useState("");
  const [listError, setListError] = useState("");
  const [listing, setListing] = useState(false);
  const [baseCycle, setBaseCycle] = useState(0);
  const { start: startList, cancel: cancelList } = useKnowledgeRequest(signal);
  const { start: startBase, cancel: cancelBase } = useKnowledgeRequest(signal);

  useEffect(() => {
    const link = readLink();
    if (link) setSelectedId(link.baseId);
  }, []);

  useEffect(() => {
    const request = startList();
    setBases(null);
    setListError("");
    void defaultApiClient.listKnowledgeBases(workspaceId, { signal: request }).then(
      (result) => { if (!request.aborted) setBases(result); },
      (failure: unknown) => { if (!request.aborted) setListError(knowledgeError(failure)); },
    );
    return cancelList;
  }, [workspaceId, baseCycle, startList, cancelList]);

  useEffect(() => {
    setBase(null);
    setBaseError("");
    if (!selectedId) return;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      clearTimeout(timer);
      const request = startBase();
      try {
        const current = await defaultApiClient.getKnowledgeBase(workspaceId, selectedId, request);
        if (request.aborted) return;
        setBase(current);
        setBaseError("");
        timer = setTimeout(() => void refresh(), 20_000);
      } catch (failure) {
        if (!request.aborted) {
          setBase(null);
          setBases((previous) => previous ? {
            ...previous, items: previous.items.filter((item) => item.id !== selectedId),
          } : null);
          setBaseError(knowledgeError(failure, "Kho không còn khả dụng với tài khoản này."));
        }
      }
    }
    const onFocus = () => { void refresh(); };
    void refresh();
    window.addEventListener("focus", onFocus);
    return () => {
      clearTimeout(timer);
      cancelBase();
      window.removeEventListener("focus", onFocus);
    };
  }, [workspaceId, selectedId, baseCycle, startBase, cancelBase]);

  async function moreBases() {
    if (!bases?.next_cursor || listing) return;
    const request = startList();
    setListing(true);
    setListError("");
    try {
      const next = await defaultApiClient.listKnowledgeBases(workspaceId, { cursor: bases.next_cursor, signal: request });
      if (!request.aborted) setBases({ items: [...bases.items, ...next.items], next_cursor: next.next_cursor });
    } catch (failure) {
      if (!request.aborted) setListError(knowledgeError(failure));
    } finally {
      if (!request.aborted) setListing(false);
    }
  }

  const choices = bases?.items ?? [];
  const selectedBase = base?.id === selectedId ? base : null;
  return (
    <>
      <PageHeader title="Kho tài liệu" breadcrumbs={[
        { label: "Workspace", href: `/w/${workspaceId}/overview` }, { label: "Kho tài liệu", isCurrent: true },
      ]} />
      <section className={styles.panel} aria-label="Chọn kho tài liệu">
        {listError && <p role="alert">{listError}</p>}
        {!bases && !listError && <p role="status">Đang tải danh sách kho…</p>}
        {bases?.items.length === 0 && !selectedBase && (
          <EmptyState title="Chưa có kho khả dụng" description="Danh sách chỉ hiển thị những kho bạn được phép sử dụng." />
        )}
        {(choices.length > 0 || selectedBase) && (
          <label className={styles.field}>
            Kho tài liệu
            <select value={selectedId} onChange={(event) => {
              writeLink(event.target.value, null);
              cancelBase();
              setBase(null);
              setSelectedId(event.target.value);
            }}>
              <option value="">Chọn kho</option>
              {selectedBase && !choices.some((item) => item.id === selectedBase.id) && (
                <option value={selectedBase.id}>{selectedBase.name}</option>
              )}
              {choices.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
            </select>
          </label>
        )}
        <div className={styles.actions}>
          <Button variant="secondary" onClick={() => { setListing(false); setBaseCycle((value) => value + 1); }}>
            Tải lại danh sách kho
          </Button>
          {bases?.next_cursor && <Button variant="secondary" isLoading={listing} onClick={() => void moreBases()}>
            Xem thêm kho
          </Button>}
        </div>
        {baseError && <p role="alert">{baseError}</p>}
        {selectedId && !selectedBase && !baseError && <p role="status">Đang kiểm tra quyền truy cập kho…</p>}
      </section>
      {selectedBase && <BaseContents key={`${selectedBase.id}:${selectedBase.effective_actions.join(",")}`}
        actor={actor} workspaceId={workspaceId} base={selectedBase} signal={signal} />}
    </>
  );
}

function BaseContents({ actor, workspaceId, base, signal }: {
  actor: string; workspaceId: string; base: KnowledgeBase; signal: AbortSignal;
}) {
  const canRead = base.effective_actions.includes("read");
  const canWrite = base.effective_actions.includes("write");
  const canManage = base.effective_actions.includes("manage");
  const [version, setVersion] = useState<VersionLink | null>(() => {
    const link = readLink();
    return link?.baseId === base.id ? link : null;
  });
  const [document, setDocument] = useState<KnowledgeDocument | null>(null);
  const [newVersion, setNewVersion] = useState(false);
  const [cycle, setCycle] = useState(0);
  const [sourceScope, setSourceScope] = useState(0);
  const [includeDeleted, setIncludeDeleted] = useState(false);
  const [documents, setDocuments] = useState<KnowledgePage<KnowledgeDocument> | null>(null);
  const [error, setError] = useState("");
  const { start, cancel } = useKnowledgeRequest(signal);

  useEffect(() => {
    if (!canRead && !canManage) return;
    const request = start();
    setDocuments(null);
    setError("");
    void defaultApiClient.listKnowledgeDocuments(workspaceId, base.id, { signal: request, includeDeleted }).then(
      (result) => { if (!request.aborted) setDocuments(result); },
      (failure: unknown) => { if (!request.aborted) setError(knowledgeError(failure)); },
    );
    return cancel;
  }, [base.id, canRead, canManage, workspaceId, cycle, includeDeleted, start, cancel]);

  function openVersion(link: VersionLink | null) {
    setVersion(link);
    writeLink(base.id, link);
  }

  function receive(receipt: KnowledgeReceipt) {
    openVersion({ documentId: receipt.document_id, versionId: receipt.document_version_id, receipt });
    if (receipt.receipt_phase === "accepted") {
      setNewVersion(false);
      setCycle((value) => value + 1);
    }
  }

  async function moreDocuments() {
    if (!documents?.next_cursor) return;
    const request = start();
    try {
      const next = await defaultApiClient.listKnowledgeDocuments(workspaceId, base.id, {
        cursor: documents.next_cursor, includeDeleted, signal: request,
      });
      if (!request.aborted) setDocuments({ items: [...documents.items, ...next.items], next_cursor: next.next_cursor });
    } catch (failure) {
      if (!request.aborted) {
        setError(knowledgeError(failure));
        setDocuments(null);
        setDocument(null);
        openVersion(null);
      }
    }
  }

  const canTrack = canWrite || canManage;
  const selectedDocument = document?.id === version?.documentId ? document : null;
  return (
    <div className={styles.columns}>
      <div className={styles.stack}>
        {canWrite && <KnowledgeUpload actor={actor} workspaceId={workspaceId} baseId={base.id}
          documentId={newVersion ? document?.id : undefined} signal={signal} onReceipt={receive} />}
        <section className={styles.panel} aria-labelledby="knowledge-documents">
          <h2 id="knowledge-documents">Tài liệu</h2>
          {!canRead && !canManage ? <p>Bạn có thể tải tệp và theo dõi lượt tải của mình. Danh sách tài liệu cần quyền đọc hoặc quản lý.</p> : (
            <>
              <div className={styles.actions}>
                <Button variant="secondary" onClick={() => setCycle((value) => value + 1)}>Tải lại tài liệu</Button>
                {canManage && <label><input type="checkbox" checked={includeDeleted}
                  onChange={(event) => setIncludeDeleted(event.target.checked)} /> Hiện tài liệu đã xóa</label>}
              </div>
              {error && <p role="alert">{error}</p>}
              {!documents && !error && <p role="status">Đang tải tài liệu…</p>}
              {documents?.items.length === 0 && <p role="status">Chưa có tài liệu khả dụng trong kho này.</p>}
              {documents && documents.items.length > 0 && <ul className={styles.list}>
                {documents.items.map((item) => <li key={item.id}>
                  <strong><code>{item.id}</code></strong>
                  <p className={styles.secondary}><time dateTime={item.created_at}>
                    {new Date(item.created_at).toLocaleString("vi-VN")}
                  </time>{item.deleted_at && " · Đã xóa"}</p>
                  {(!item.deleted_at || canManage) && <Button variant="secondary" aria-pressed={document?.id === item.id}
                    onClick={() => { setDocument(item); setNewVersion(false); openVersion(null); }}>
                    Chọn tài liệu
                  </Button>}
                  {item.restore_until && <p>Hạn khôi phục <time dateTime={item.restore_until}>
                    {new Date(item.restore_until).toLocaleString("vi-VN")}
                  </time></p>}
                </li>)}
              </ul>}
              {documents?.next_cursor && <Button variant="secondary" onClick={() => void moreDocuments()}>Xem thêm tài liệu</Button>}
            </>
          )}
          {document && (
            <div className={styles.review}>
              <p>Đang quản lý <code className={styles.text}>{document.id}</code></p>
              {canWrite && !document.deleted_at && <label><input type="checkbox" checked={newVersion}
                onChange={(event) => setNewVersion(event.target.checked)} /> Tải phiên bản mới cho tài liệu này</label>}
              <KnowledgeDocumentHistory key={document.id} workspaceId={workspaceId} baseId={base.id} actor={actor}
                documentId={document.id} deleted={!!document.deleted_at} signal={signal} cycle={cycle} manage={canManage}
                canWrite={canWrite}
                onVersion={(entry) => openVersion({ documentId: document.id, versionId: entry.version_id, entry })}
                onChanged={(state) => {
                  openVersion(null);
                  setNewVersion(false);
                  setSourceScope((scope) => scope + 1);
                  setDocument({ ...document, revision: state.revision, deleted_at: state.deleted_at, restore_until: state.restore_until });
                  setCycle((value) => value + 1);
                }} />
            </div>
          )}
        </section>
        {version && canTrack && !selectedDocument?.deleted_at && (
          <KnowledgeVersion key={`${version.documentId}:${version.versionId}`} workspaceId={workspaceId}
            baseId={base.id} documentId={version.documentId} versionId={version.versionId} initial={version.receipt} entry={version.entry}
            canReview={canRead && canManage} canPublish={base.effective_actions.includes("publish")} signal={signal}
            publicationKey={`studio.knowledge.publish:${actor}:${workspaceId}:${base.id}:${version.versionId}`}
            onPublished={() => setCycle((value) => value + 1)} />
        )}
      </div>
      {canRead ? <KnowledgeSearch key={sourceScope} workspaceId={workspaceId} baseId={base.id} signal={signal} />
        : <p className={styles.panel}>Bạn cần quyền đọc để tìm kiếm và mở nguồn trong kho này.</p>}
    </div>
  );
}
