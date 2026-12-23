"use client";

import { useEffect, useRef, useState } from "react";
import { Button } from "@enterprise/ui";
import {
  ApiClientError, defaultApiClient, type KnowledgeJob, type KnowledgeReceipt,
  type KnowledgeReview, type KnowledgePublication, type KnowledgeVersionEntry,
} from "@enterprise/api-client";
import { knowledgeError, processingError, LocationList, useKnowledgeRequest } from "./knowledge-view";
import styles from "./knowledge.module.css";

const stages: Record<KnowledgeJob["stage"], string> = {
  queued: "Chờ xử lý", parse: "Đang đọc tài liệu", chunk: "Đang chuẩn bị đoạn trích",
  embed: "Đang tạo dữ liệu tìm kiếm", index: "Đang lập chỉ mục", verify: "Đang kiểm tra chỉ mục",
  terminal: "Đang xử lý",
};

export function KnowledgeVersion({ workspaceId, baseId, documentId, versionId, initial, entry, canReview, canPublish, signal, publicationKey, onPublished }: {
  workspaceId: string; baseId: string; documentId: string; versionId: string; initial?: KnowledgeReceipt;
  entry?: KnowledgeVersionEntry; canReview: boolean; canPublish: boolean; signal: AbortSignal;
  publicationKey: string; onPublished: () => void;
}) {
  const [receipt, setReceipt] = useState<KnowledgeReceipt | null>(initial ?? null);
  const [job, setJob] = useState<KnowledgeJob | null>(null);
  const [error, setError] = useState("");
  const [cycle, setCycle] = useState(0);
  const [paused, setPaused] = useState(false);
  const { start, cancel } = useKnowledgeRequest(signal);
  useEffect(() => {
    const request = start();
    let timer: ReturnType<typeof setTimeout>;
    let count = 0;
    async function load() {
      try {
        if (count === 0) {
          const document = await defaultApiClient.getKnowledgeDocument(workspaceId, documentId, request);
          if (request.aborted) return;
          if (document.base_id !== baseId || document.deleted_at) {
            throw new ApiClientError(404, "Not Found");
          }
        }
        const response = entry ? null : initial?.receipt_phase === "accepted" && count === 0
          ? initial
          : await defaultApiClient.getKnowledgeReceipt(workspaceId, versionId, request);
        if (request.aborted) return;
        if (response && (response.document_id !== documentId || response.document_version_id !== versionId)) {
          throw new Error("Receipt identity mismatch");
        }
        setReceipt(response);
        setError("");
        const jobId = entry?.latest_ingestion_job?.ingestion_job_id ??
          (response?.receipt_phase === "accepted" ? response.ingestion_job_id : null);
        if (!jobId) return;
        const progress = await defaultApiClient.getKnowledgeJob(workspaceId, jobId, request);
        if (request.aborted) return;
        if (progress.document_version_id !== versionId || progress.ingestion_job_id !== jobId) {
          throw new Error("Job identity mismatch");
        }
        setJob(progress);
        if (progress.status === "succeeded" || progress.status === "failed") return;
        count += 1;
        if (count >= 25) setPaused(true);
        else timer = setTimeout(() => void load(), Math.min(12_000, 2_000 * 2 ** (count - 1)));
      } catch (failure) {
        if (request.aborted) return;
        setReceipt(null);
        setJob(null);
        setError(knowledgeError(failure, "Phiên bản không còn khả dụng hoặc bạn không được xem tiến độ."));
      }
    }
    setPaused(false);
    void load();
    return () => { clearTimeout(timer); cancel(); };
  }, [workspaceId, baseId, documentId, versionId, initial, entry, cycle, start, cancel]);

  return (
    <section className={styles.panel} aria-labelledby="knowledge-version">
      <h2 id="knowledge-version">{entry || receipt ? `Phiên bản ${entry?.version ?? receipt?.version}` : "Phiên bản đang theo dõi"}</h2>
      {(entry || receipt) && <p className={styles.secondary}>Mã phiên bản <code>{versionId}</code></p>}
      {error && <p role="alert">{error}</p>}
      {!entry && !receipt && !error && <p role="status">Đang đọc xác nhận tải lên…</p>}
      {receipt?.receipt_phase === "accepted" && !job && <p role="status">Đã tiếp nhận. Đang đọc tiến độ…</p>}
      {receipt && receipt.receipt_phase !== "accepted" && (
        <p role="status">{receipt.receipt_phase === "failed" || receipt.receipt_phase === "expired"
          ? processingError(receipt.error_code) : "Máy chủ chưa xác nhận đã tiếp nhận tệp."}</p>
      )}
      {job && (
        <div role="status">
          <strong>{job.status === "succeeded" ? "Đã xử lý và kiểm tra chỉ mục"
            : job.status === "failed" ? "Xử lý thất bại" : stages[job.stage]}</strong>
          {job.status === "failed" && <p>{processingError(job.error_code)}</p>}
          {job.missing_units.length > 0 && <p>Phần còn thiếu {job.missing_units.join(", ")}</p>}
          {paused && <p>Đã tạm dừng theo dõi tự động. Tải lại trạng thái để tiếp tục.</p>}
        </div>
      )}
      {(paused || error || (receipt && receipt.receipt_phase !== "accepted")) && (
        <Button variant="secondary" onClick={() => setCycle((value) => value + 1)}>Tải lại trạng thái</Button>
      )}
      {!error && (job?.status === "succeeded" || entry?.status === "ready" || entry?.status === "published") && (canReview
        ? <ReviewVersion workspaceId={workspaceId} documentId={documentId} versionId={versionId}
            canPublish={canPublish} signal={signal} publicationKey={publicationKey} onPublished={onPublished} />
        : <p>Để xem lại nội dung cần quyền đọc và quản lý kho.</p>)}
    </section>
  );
}

type ReviewState = { page: KnowledgeReview; etag: string };
type UnconfirmedPublish = { revision: number; chunkId: string | undefined };

function ReviewVersion({ workspaceId, documentId, versionId, canPublish, signal, publicationKey, onPublished }: {
  workspaceId: string; documentId: string; versionId: string; canPublish: boolean; signal: AbortSignal;
  publicationKey: string; onPublished: () => void;
}) {
  const [review, setReview] = useState<ReviewState | null>(null);
  const [publication, setPublication] = useState<KnowledgePublication | null>(null);
  const [unconfirmed, setUnconfirmed] = useState<UnconfirmedPublish | null>(() => {
    try {
      const stored = JSON.parse(sessionStorage.getItem(publicationKey) ?? "null") as UnconfirmedPublish | null;
      return stored && Number.isInteger(stored.revision) ? stored : null;
    } catch {
      return null;
    }
  });
  const [error, setError] = useState("");
  const [note, setNote] = useState("");
  const [loading, setLoading] = useState(false);
  const busy = useRef(false);
  const { start } = useKnowledgeRequest(signal);

  function recordPublish(value: UnconfirmedPublish | null) {
    try {
      if (value) sessionStorage.setItem(publicationKey, JSON.stringify(value));
      else sessionStorage.removeItem(publicationKey);
    } catch {
      // The current view still retains the outcome when storage is unavailable.
    }
    setUnconfirmed(value);
  }

  async function load(offset = 0) {
    if (busy.current) return;
    const request = start();
    busy.current = true;
    setLoading(true);
    setReview(null);
    setError("");
    try {
      const result = await defaultApiClient.reviewKnowledgeVersion(workspaceId, versionId, offset, request);
      if (request.aborted) return;
      if (!result.etag || !/^"r[1-9][0-9]*"$/.test(result.etag)
        || result.page.document_id !== documentId || result.page.document_version_id !== versionId) {
        throw new Error("Review identity or revision mismatch");
      }
      if (offset > 0 && review?.etag !== result.etag) {
        setError("Tài liệu đã thay đổi. Hãy tải lại bản xem trước từ đầu.");
        return;
      }
      setReview({ page: result.page, etag: result.etag });
      if (publication && publication.revision !== result.page.revision) setPublication(null);
    } catch (failure) {
      if (!request.aborted) setError(knowledgeError(failure));
    } finally {
      if (!request.aborted) {
        busy.current = false;
        setLoading(false);
      }
    }
  }

  async function publish() {
    if (!review || !canPublish || busy.current || unconfirmed || publication) return;
    const request = start();
    busy.current = true;
    setLoading(true);
    setError("");
    setNote("");
    recordPublish({ revision: review.page.revision, chunkId: review.page.chunks[0]?.chunk_id });
    try {
      const result = await defaultApiClient.publishKnowledgeVersion(workspaceId, versionId, review.etag, request);
      if (request.aborted) return;
      if (result.document_id !== documentId || result.document_version_id !== versionId || result.status !== "published") {
        throw new Error("Publication identity mismatch");
      }
      recordPublish(null);
      setPublication(result);
      setReview(null);
      onPublished();
    } catch (failure) {
      if (request.aborted) return;
      setReview(null);
      if (!(failure instanceof ApiClientError) || failure.status >= 500) {
        setError("Chưa xác nhận được kết quả xuất bản. Kiểm tra trạng thái trước khi tiếp tục.");
      } else {
        recordPublish(null);
        setError(knowledgeError(failure));
        if (failure.status === 412) {
          try {
            await defaultApiClient.getKnowledgeDocument(workspaceId, documentId, request);
          } catch {
            if (!request.aborted) setNote("Chưa tải được thông tin tài liệu mới nhất.");
          }
        }
      }
    } finally {
      if (!request.aborted) {
        busy.current = false;
        setLoading(false);
      }
    }
  }

  async function reconcile() {
    if (!unconfirmed || busy.current) return;
    const request = start();
    busy.current = true;
    setLoading(true);
    setNote("");
    try {
      const document = await defaultApiClient.getKnowledgeDocument(workspaceId, documentId, request);
      if (request.aborted) return;
      if (document.deleted_at) {
        setError("Tài liệu đã bị xóa.");
        return;
      }
      const history = await defaultApiClient.listKnowledgeVersions(workspaceId, documentId, { signal: request });
      if (request.aborted) return;
      if (history.document_id !== documentId) throw new Error("Version history identity mismatch");
      if (history.serving_version_id === versionId) {
        recordPublish(null);
        setPublication({
          schema_version: "1.0", document_id: documentId, document_version_id: versionId,
          revision: history.revision, status: "published",
        });
        setError("");
        setNote("Máy chủ cho phép mở nguồn phiên bản này. Phiên bản đang phục vụ tìm kiếm.");
        onPublished();
        return;
      }
      if (history.publication_suspended && history.published_version_id === versionId
          && history.revision > unconfirmed.revision) {
        recordPublish(null);
        setError("");
        setNote("Phiên bản đã từng xuất bản. Hãy xem lại trước khi xuất bản sau khôi phục.");
        return;
      }
      if (unconfirmed.chunkId) {
        try {
          const source = await defaultApiClient.openKnowledgeSource(workspaceId, {
            document_version_id: versionId, chunk_id: unconfirmed.chunkId,
          }, request);
          if (request.aborted) return;
          if (source.source.document_id !== documentId || source.source.document_version_id !== versionId
            || source.source.chunk_id !== unconfirmed.chunkId) throw new Error("Source identity mismatch");
          setError("");
          setNote("Máy chủ cho phép mở nguồn phiên bản này. Phiên bản đã từng được xuất bản.");
          return;
        } catch (failure) {
          if (!(failure instanceof ApiClientError) || failure.status !== 404) throw failure;
        }
      }
      if (!request.aborted) {
        if (document.revision === unconfirmed.revision && unconfirmed.chunkId) {
          setNote("Máy chủ chưa ghi nhận thay đổi. Kiểm tra lại để xác nhận kết quả trước khi xuất bản.");
        } else {
          setNote("Tài liệu đã thay đổi hoặc thiếu dữ liệu đối soát. Chưa xác định được bản xuất bản hiện hành.");
        }
      }
    } catch (failure) {
      if (!request.aborted) setError(knowledgeError(failure));
    } finally {
      if (!request.aborted) {
        busy.current = false;
        setLoading(false);
      }
    }
  }

  return (
    <div className={styles.review}>
      <div className={styles.actions}>
        {!unconfirmed && <Button variant="secondary" disabled={loading} onClick={() => void load()}>
          {review ? "Tải lại bản xem trước" : "Xem lại"}
        </Button>}
        {review && <Button disabled={loading || !canPublish || !!publication} onClick={() => void publish()}>
          Xuất bản
        </Button>}
        {unconfirmed && <Button variant="secondary" disabled={loading} onClick={() => void reconcile()}>
          Kiểm tra xuất bản
        </Button>}
      </div>
      {loading && <p role="status">Đang xử lý yêu cầu…</p>}
      {publication && <p role="status">Máy chủ đã xác nhận xuất bản phiên bản này.</p>}
      {error && <p role="alert">{error}</p>}
      {note && <p role="status">{note}</p>}
      {review && (
        <>
          <h3>Nội dung xem lại</h3>
          {!canPublish && <p>Bạn cần quyền xuất bản để công bố phiên bản.</p>}
          <ol className={styles.list}>
            {review.page.chunks.map((chunk) => (
              <li key={chunk.chunk_id}>
                <pre className={styles.text}>{chunk.text}</pre>
                <LocationList locators={chunk.locators} />
              </li>
            ))}
          </ol>
          {review.page.next_offset !== null && (
            <Button variant="secondary" disabled={loading} onClick={() => void load(review.page.next_offset ?? 0)}>
              Xem các đoạn tiếp theo
            </Button>
          )}
        </>
      )}
    </div>
  );
}
