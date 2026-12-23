export type KnowledgeAction = "read" | "write" | "manage" | "publish";

export interface KnowledgeBase {
  id: string;
  slug: string;
  name: string;
  visibility: "restricted" | "workspace";
  revision: number;
  created_at: string;
  effective_actions: KnowledgeAction[];
}

export interface KnowledgePage<T> {
  items: T[];
  next_cursor: string | null;
}

export interface KnowledgeDocument {
  id: string;
  base_id: string;
  revision: number;
  created_at: string;
  deleted_at: string | null;
  restore_until: string | null;
}

export interface KnowledgeUploadMetadata {
  title: string;
  filename: string;
  declared_mime: string;
  checksum_sha256: string;
  size_bytes: number;
  source_uri?: string;
}

export interface KnowledgeReceipt {
  schema_version: "1.0";
  document_id: string;
  document_version_id: string;
  version: number;
  receipt_phase: "reserved" | "accepted" | "failed" | "unknown" | "expired";
  ingestion_job_id: string | null;
  checksum_sha256: string;
  accepted_at: string | null;
  receipt_expires_at: string | null;
  error_code: string | null;
}

export interface KnowledgeJob {
  ingestion_job_id: string;
  document_version_id: string;
  status: "queued" | "running" | "succeeded" | "failed";
  stage: "queued" | "parse" | "chunk" | "embed" | "index" | "verify" | "terminal";
  attempt: number;
  error_code: string | null;
  missing_units: string[];
  finished_at: string | null;
}

export interface KnowledgeVersionEntry {
  version_id: string;
  version: number;
  status: "draft" | "ingesting" | "ready" | "published" | "superseded" | "failed";
  created_at: string;
  published_at: string | null;
  latest_ingestion_job: Omit<KnowledgeJob, "document_version_id" | "missing_units"> | null;
}

export interface KnowledgeVersionPage extends KnowledgePage<KnowledgeVersionEntry> {
  schema_version: "1.0";
  document_id: string;
  revision: number;
  published_version_id: string | null;
  serving_version_id: string | null;
  publication_suspended: boolean;
}

export interface KnowledgeLifecycle {
  document_id: string;
  base_id: string;
  revision: number;
  deleted_at: string | null;
  restore_until: string | null;
  purged_at: string | null;
  publication_suspended: boolean;
  state: "active" | "deleted" | "purge_claimed" | "purged";
  restore_eligible_by_time: boolean;
}

export interface KnowledgeMaintenanceOperation {
  operation_id: string;
  document_id: string;
  document_version_id: string;
  status: "queued" | "leased" | "done" | "dead";
  attempt: number;
  error_code: string | null;
  created_at: string;
  completed_at: string | null;
}

interface Span {
  artifact_sha256: string;
  start: number;
  end: number;
}

interface PdfSpan extends Span {
  page: number;
  text_sha256: string;
  frame: { width_points: number; height_points: number; source_rotation: 0 | 90 | 180 | 270 };
  box: { x0: number; y0: number; x1: number; y1: number };
}

export type KnowledgeLocator =
  | (Span & { kind: "normalized_span" })
  | (Span & { kind: "office_unit_span"; unit_id: string })
  | (PdfSpan & { kind: "pdf_page_span"; block_ordinal: number })
  | (PdfSpan & {
      kind: "pdf_ocr_span";
      region_ordinal: number;
      block: number;
      paragraph: number;
      line: number;
      word: number;
      raw_tsv_sha256: string;
    });

export interface KnowledgeReview {
  schema_version: "1.0";
  document_id: string;
  document_version_id: string;
  revision: number;
  chunks: { chunk_id: string; ordinal: number; text: string; locators: KnowledgeLocator[] }[];
  next_offset: number | null;
}

export interface KnowledgePublication {
  schema_version: "1.0";
  document_id: string;
  document_version_id: string;
  revision: number;
  status: "published";
}

export interface KnowledgeSource {
  base_id: string;
  document_id: string;
  document_version_id: string;
  chunk_id: string;
  content_sha256: string;
  normalized_sha256: string;
  normalized_text_sha256: string;
  source_trust: "untrusted";
  locators: KnowledgeLocator[];
}

export interface KnowledgeSearchResult {
  schema_version: "1.0";
  hits: { source: KnowledgeSource; snippet: string; rrf_score: number }[];
}

export interface KnowledgeSourceResult {
  schema_version: "1.0";
  source: KnowledgeSource;
  text: string;
}

export interface KnowledgeRequestOptions {
  signal?: AbortSignal;
  cursor?: string | null;
}

// Mirrors the intake profile allowlist and byte caps in Control API validation.py.
export const KNOWLEDGE_UPLOAD_FORMATS = {
  ".txt": { mime: "text/plain", bytes: 5 * 1024 ** 2 },
  ".md": { mime: "text/markdown", bytes: 5 * 1024 ** 2 },
  ".pdf": { mime: "application/pdf", bytes: 25 * 1024 ** 2 },
  ".docx": {
    mime: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    bytes: 10 * 1024 ** 2,
  },
  ".pptx": {
    mime: "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    bytes: 25 * 1024 ** 2,
  },
} as const;

export const KNOWLEDGE_QUERY_MAX_BYTES = 8192;

export function knowledgePath(workspaceId: string, path: string): string {
  return `/v1/workspaces/${encodeURIComponent(workspaceId)}/knowledge${path}`;
}

export function knowledgeCursor(cursor: string | null | undefined): string {
  return cursor ? `?cursor=${encodeURIComponent(cursor)}` : "";
}
