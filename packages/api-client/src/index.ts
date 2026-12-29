/**
 * @enterprise/api-client
 * Production-grade, contract-compliant HTTP client for Control Plane API
 */

import { knowledgeCursor, knowledgePath } from "./knowledge.ts";
import type { KnowledgeMaintenanceOperation } from "./knowledge.ts";
import type {
  KnowledgeBase, KnowledgeDocument, KnowledgeJob, KnowledgeLifecycle, KnowledgePage, KnowledgePublication,
  KnowledgeReceipt, KnowledgeRequestOptions, KnowledgeReview, KnowledgeSearchResult,
  KnowledgeSource, KnowledgeSourceResult, KnowledgeUploadMetadata, KnowledgeVersionPage,
} from "./knowledge.ts";

export * from "./knowledge.ts";
export * from "./runtime.ts";

export interface AgentDraftMetadata {
  agent_id: string;
  slug: string;
  display_name: string;
  revision: number;
  archived_at: string | null;
  created_at: string;
}

export interface AgentDraft {
  agent_id: string;
  slug: string;
  display_name: string;
  revision: number;
  archived_at: string | null;
  created_at: string;
  spec: Record<string, unknown>;
}

export interface AgentDraftPage {
  items: AgentDraftMetadata[];
  next_cursor: string | null;
}

export interface CreateAgentDraftDTO {
  slug: string;
  display_name: string;
  spec: Record<string, unknown>;
  description?: string;
}

export interface ReplaceAgentDraftSpecDTO {
  spec: Record<string, unknown>;
}

export interface AgentErrorDetail {
  code: string;
  message: string;
}

export interface AgentErrorResponse {
  detail: AgentErrorDetail;
}

export type AgentDiagnosticCode =
  | "invalid_spec"
  | "dependency_unavailable"
  | "dependency_not_permitted"
  | "unsupported_capability";

export interface AgentDiagnostic {
  field: string;
  code: AgentDiagnosticCode | string;
  message: string;
}

export interface AgentValidationResult {
  agent_id: string;
  revision: number;
  ready: boolean;
  diagnostics: AgentDiagnostic[];
}

export interface ValidateAgentDraftDTO {
  spec?: Record<string, unknown>;
}

export type AgentResponse = AgentDraftMetadata & {
  lifecycle?: "PUBLISHED" | "DRAFT" | "ARCHIVED" | string;
  description?: string;
  updated_at?: string;
  version?: number;
};

export type CreateAgentDraftResponse = AgentDraft & {
  status?: string;
};

/** Maximum PostgreSQL int32 value supported for draft and publication revisions. */
export const MAX_REVISION_INT32 = 2_147_483_647;

export interface PublishAgentRequestDTO {
  /** Committed integer draft revision in [1, MAX_REVISION_INT32]. */
  expected_revision: number;
}

export interface PublishResponse {
  agent_id: string;
  agent_version_id: string;
  version: number;
  bundle_sha256: string;
  is_immutable: boolean;
  created_at: string;
  spec_hash?: string;
}

export type PublishAgentResponse = PublishResponse;

export interface AgentVersionMetadata {
  agent_id: string;
  agent_version_id: string;
  version: number;
  bundle_sha256: string;
  is_immutable: boolean;
  created_at: string;
  published_by?: string | null;
  model_name?: string | null;
}

export interface AgentVersionPage {
  items: AgentVersionMetadata[];
  next_cursor: string | null;
}

export type AgentEnvironment = "development" | "staging" | "production";

export interface AgentPublication {
  publication_id: string;
  agent_id: string;
  agent_version_id: string;
  version: number;
  environment: AgentEnvironment;
  revision: number;
  bundle_sha256: string;
  published_at: string;
}

export interface AgentPublicationList {
  items: AgentPublication[];
}

export interface PromoteAgentVersionRequestDTO {
  agent_version_id: string;
  environment: AgentEnvironment;
  /** Expected publication pointer revision in [0, MAX_REVISION_INT32] (0 for initial). */
  expected_publication_revision: number;
}

export interface PromoteAgentVersionResponse {
  publication_id: string;
  agent_id: string;
  agent_version_id: string;
  version: number;
  environment: AgentEnvironment;
  revision: number;
  bundle_sha256: string;
  published_at: string;
  is_noop: boolean;
}

export interface ApprovalRequest {
  id: string;
  run_id: string;
  step_key: string;
  action_hash: string;
  status: "pending" | "approved" | "rejected" | "expired" | string;
  approver_role: string;
  revision: number;
  expires_at: string;
  created_at: string;
}

export interface ApprovalPreview {
  approval_id: string;
  run_id: string;
  initiator_id: string;
  tool_version_id: string;
  tool_key: string;
  tool_version: number;
  risk: "read" | "write" | "high_impact";
  action_hash: string;
  revision: number;
  expires_at: string;
  target_alias: string;
  environment: "test";
  arguments: { itemCode: "DEMO-01"; quantity?: number };
}

export interface DecisionInputDTO {
  decision: "APPROVED" | "REJECTED";
  expected_action_hash: string;
  expected_revision: number;
}

export interface DecisionResponse {
  approval_id: string;
  status: "APPROVED" | "REJECTED";
  decided_by: string;
  action_hash: string;
  revision: number;
}

export interface LoginInitiateResponse {
  authorization_url: string;
  state: string;
}

export interface WorkspaceMembershipInfo {
  tenant_id: string;
  tenant_slug: string;
  tenant_name: string;
  workspace_id: string;
  workspace_slug: string;
  workspace_name: string;
  role: string;
}

export interface CurrentUserResponse {
  user_id: string;
  issuer: string;
  subject: string;
  display_name?: string | null;
  email_normalized?: string | null;
  workspaces: WorkspaceMembershipInfo[];
}

export interface WorkspaceTokenResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
}

export interface CreateWorkspaceRequestDTO {
  name: string;
  slug: string;
  tenant_id?: string | null;
  tenant_slug?: string | null;
  tenant_name?: string | null;
  initial_owner_user_id?: string | null;
}

export interface WorkspaceResponseDTO {
  workspace_id: string;
  tenant_id: string;
  tenant_slug: string;
  tenant_name: string;
  workspace_slug: string;
  workspace_name: string;
  status: string;
  role: string;
  initial_owner_user_id?: string | null;
  audit_event_id?: string | null;
  created_at: string;
}

export interface WorkspaceSummaryDTO {
  workspace_id: string;
  tenant_id: string;
  tenant_slug: string;
  tenant_name: string;
  workspace_slug: string;
  workspace_name: string;
  status: string;
  role: string;
}

export interface WorkspaceListResponseDTO {
  items: WorkspaceSummaryDTO[];
}

export type WorkspaceRole = "owner" | "admin" | "developer" | "operator" | "viewer";
export type InvitableWorkspaceRole = "admin" | "developer" | "operator" | "viewer";
export type AdminManageableWorkspaceRole = "developer" | "operator" | "viewer";
export type MembershipStatus = "active" | "invited" | "revoked";

export const WORKSPACE_ROLES: readonly WorkspaceRole[] = [
  "owner",
  "admin",
  "developer",
  "operator",
  "viewer",
];
export const INVITABLE_WORKSPACE_ROLES: readonly InvitableWorkspaceRole[] = [
  "admin",
  "developer",
  "operator",
  "viewer",
];
export const ADMIN_MANAGEABLE_WORKSPACE_ROLES: readonly AdminManageableWorkspaceRole[] = [
  "developer",
  "operator",
  "viewer",
];

export function canActorManageTargetRole(
  actorRole: string | undefined,
  targetCurrentRole: WorkspaceRole
): boolean {
  if (actorRole === "owner") {
    return true;
  }
  if (actorRole === "admin") {
    return targetCurrentRole === "developer" || targetCurrentRole === "operator" || targetCurrentRole === "viewer";
  }
  return false;
}

export function canActorAssignTargetRole(
  actorRole: string | undefined,
  targetCurrentRole: WorkspaceRole,
  newRole: WorkspaceRole
): boolean {
  if (!canActorManageTargetRole(actorRole, targetCurrentRole)) {
    return false;
  }
  if (actorRole === "owner") {
    return true;
  }
  if (actorRole === "admin") {
    return newRole === "developer" || newRole === "operator" || newRole === "viewer";
  }
  return false;
}

export function canActorRevokeTargetRole(
  actorRole: string | undefined,
  targetCurrentRole: WorkspaceRole
): boolean {
  return canActorManageTargetRole(actorRole, targetCurrentRole);
}

export interface WorkspaceMembershipDTO {
  membership_id: string;
  user_id: string;
  display_name: string | null;
  role: WorkspaceRole;
  status: MembershipStatus;
  joined_at: string;
}

export interface WorkspaceMembershipListResponseDTO {
  items: WorkspaceMembershipDTO[];
  next_cursor?: string | null;
}

export interface ListWorkspaceMembershipsOptions {
  limit?: number;
  cursor?: string | null;
  status?: MembershipStatus;
  signal?: AbortSignal;
}

export interface UpdateWorkspaceMembershipRoleRequestDTO {
  role: WorkspaceRole;
  expected_role: WorkspaceRole;
  expected_status: "active";
}

export interface WorkspaceMembershipRoleUpdateResponseDTO extends WorkspaceMembershipDTO {
  outcome: "updated" | "no_op";
  audit_event_id: string | null;
}

export interface RevokeWorkspaceMembershipRequestDTO {
  expected_role: WorkspaceRole;
  expected_status: "active";
}

export interface WorkspaceMembershipRevokeResponseDTO extends WorkspaceMembershipDTO {
  outcome: "revoked" | "already_revoked";
  audit_event_id: string | null;
}

export type InvitationStatus = "pending" | "accepted" | "revoked" | "expired";
export type InvitationDeliveryState =
  | "queued"
  | "sending"
  | "provider_accepted"
  | "failed"
  | "unknown"
  | "cancelled";

export interface CreateWorkspaceInvitationRequestDTO {
  email: string;
  role: InvitableWorkspaceRole;
}

export interface WorkspaceInvitationResponseDTO {
  invitation_id: string;
  tenant_id: string;
  workspace_id: string;
  recipient_email_normalized: string;
  recipient_issuer: string;
  role: InvitableWorkspaceRole;
  status: InvitationStatus;
  generation: number;
  delivery_state: InvitationDeliveryState;
  delivery_error_code?: string | null;
  created_by_user_id: string;
  delivery_requested_by_user_id: string;
  revoked_by_user_id?: string | null;
  accepted_by_user_id?: string | null;
  expires_at: string;
  created_at: string;
  updated_at: string;
  provider_accepted_at?: string | null;
  revoked_at?: string | null;
  accepted_at?: string | null;
  audit_event_id?: string | null;
  outbox_event_id?: string | null;
}

export interface WorkspaceInvitationListResponseDTO {
  items: WorkspaceInvitationResponseDTO[];
  next_cursor?: string | null;
}

export interface InvitationHandoffRequestDTO {
  token: string;
}

export interface InvitationHandoffResponseDTO {
  expires_at: string;
}

export type InvitationPreviewResponseDTO =
  | {
      invitation_id: string;
      tenant_id: string;
      tenant_slug: string;
      tenant_name: string;
      workspace_id: string;
      workspace_slug: string;
      workspace_name: string;
      role: InvitableWorkspaceRole;
      status: "pending" | "accepted";
      expires_at: string;
      can_accept: boolean;
      acceptance_state: "ready" | "already_accepted";
    }
  | {
      invitation_id: string;
      tenant_id: string;
      tenant_slug: string;
      tenant_name: string;
      workspace_id: string;
      workspace_slug: string;
      workspace_name: string;
      role: "owner";
      status: "accepted";
      expires_at: string;
      can_accept: false;
      acceptance_state: "already_accepted";
    };

export type InvitationAcceptResponseDTO =
  | {
      invitation_id: string;
      tenant_id: string;
      workspace_id: string;
      workspace_slug: string;
      workspace_name: string;
      role: InvitableWorkspaceRole;
      acceptance_state: "accepted" | "already_accepted";
      redirect_url: string;
    }
  | {
      invitation_id: string;
      tenant_id: string;
      workspace_id: string;
      workspace_slug: string;
      workspace_name: string;
      role: "owner";
      acceptance_state: "already_accepted";
      redirect_url: string;
    };

export interface LoginUrlOptions {
  invitationId?: string;
  reauth?: boolean;
  signal?: AbortSignal;
}

export interface ListWorkspaceInvitationsOptions {
  limit?: number;
  cursor?: string | null;
  signal?: AbortSignal;
}

export class ApiClientError extends Error {
  public readonly status: number;
  public readonly statusText: string;
  public readonly body?: unknown;
  public readonly requestId?: string;

  constructor(
    status: number,
    statusText: string,
    body?: unknown,
    requestId?: string
  ) {
    super(`API Error ${status} (${statusText})`);
    this.name = "ApiClientError";
    this.status = status;
    this.statusText = statusText;
    this.body = body;
    this.requestId = requestId;
  }

  get isUnauthorized(): boolean {
    return this.status === 401;
  }

  get isForbidden(): boolean {
    return this.status === 403;
  }

  get isNotFound(): boolean {
    return this.status === 404;
  }

  get isConflict(): boolean {
    return this.status === 409;
  }

  get isUnprocessable(): boolean {
    return this.status === 422;
  }

  get isRateLimited(): boolean {
    return this.status === 429;
  }

  get errorCode(): string | undefined {
    if (typeof this.body === "object" && this.body !== null) {
      const record = this.body as Record<string, unknown>;
      if (typeof record.detail === "object" && record.detail !== null) {
        const detail = record.detail as Record<string, unknown>;
        if (typeof detail.code === "string") {
          return detail.code;
        }
      }
      if (typeof record.code === "string") {
        return record.code;
      }
    }
    return undefined;
  }

  get errorMessage(): string | undefined {
    if (typeof this.body === "object" && this.body !== null) {
      const record = this.body as Record<string, unknown>;
      if (typeof record.detail === "object" && record.detail !== null) {
        const detail = record.detail as Record<string, unknown>;
        if (typeof detail.message === "string") {
          return detail.message;
        }
      }
      if (typeof record.detail === "string") {
        return record.detail;
      }
      if (typeof record.message === "string") {
        return record.message;
      }
    }
    return undefined;
  }
}

export interface ClientConfig {
  baseUrl?: string;
  getToken?: () => string | null | Promise<string | null>;
  timeoutMs?: number;
  onUnauthorized?: () => void;
  autoRefreshOn401?: boolean;
  credentials?: RequestCredentials;
}

export type ToolRole = "owner" | "admin" | "developer" | "operator";
export interface CreateTool {
  toolKey: string;
  displayName: string;
  kind: "builtin" | "http";
}
export type ToolSummary = CreateTool & { id: string };
export type ToolPage<T> = { items: T[]; nextCursor: string | null };
export type ToolVersionSummary = { id: string; version: number; sha256: string };
export type ToolVersionMetadata = ToolVersionSummary & { risk: "read" | "write" | "high_impact" };
export type ToolGrant = { id: string; role: ToolRole; operation: "invoke" };
export type ToolProfile = {
  type: "object";
  additionalProperties: false;
  required: string[];
  properties: Record<string,
    | { type: "integer"; enum?: number[]; minimum?: number; maximum?: number }
    | { type: "string"; enum?: string[]; minLength?: number; maxLength?: number }
    | { type: "boolean"; enum?: boolean[] }>;
};
export type ToolSpecV2 = {
  schemaVersion: "2.0";
  toolKey: string;
  version: number;
  inputSchema: ToolProfile;
  outputSchema: ToolProfile;
} & (
  | { kind: "builtin"; risk: "read"; executionConfig: { builtinKey: "lookup_test_item"; timeoutMs: number } }
  | { kind: "http"; risk: "write"; executionConfig: { connectionId: string; method: "POST"; path: "/drafts"; timeoutMs: number } }
);

function registryPath(workspaceId: string, toolId?: string) {
  const base = `/v1/workspaces/${encodeURIComponent(workspaceId)}/tools`;
  return toolId === undefined ? base : `${base}/${encodeURIComponent(toolId)}`;
}

function registryQuery(cursor?: string, limit = 25) {
  const query = new URLSearchParams({ limit: String(limit) });
  if (cursor !== undefined) query.set("cursor", cursor);
  return "?" + query.toString();
}

async function readGrantResponse<T>(response: Response) {
  const etag = response.headers.get("etag");
  if (!etag) throw new Error("Missing grant revision");
  return { data: await response.json() as T, etag };
}

export class ControlApiClientV2 {
  private readonly baseUrl: string;
  private readonly getToken?: () => string | null | Promise<string | null>;
  private readonly timeoutMs: number;
  private onUnauthorizedCallback?: () => void;
  private readonly autoRefreshOn401: boolean;
  private readonly defaultCredentials?: RequestCredentials;
  private refreshPromise: Promise<boolean> | null = null;

  constructor(config: ClientConfig = {}) {
    this.baseUrl = config.baseUrl || (typeof window !== "undefined" ? window.location.origin : "http://localhost:8000");
    this.getToken = config.getToken;
    this.timeoutMs = config.timeoutMs || 15000;
    this.onUnauthorizedCallback = config.onUnauthorized;
    this.autoRefreshOn401 = config.autoRefreshOn401 ?? true;
    this.defaultCredentials = config.credentials;
  }

  public setOnUnauthorized(callback: (() => void) | undefined): void {
    this.onUnauthorizedCallback = callback;
  }

  private async request<T>(
    path: string,
    options: RequestInit = {},
    isRetry = false,
    readResponse?: (response: Response) => Promise<T>,
    timeoutMs = this.timeoutMs,
  ): Promise<T> {
    const url = `${this.baseUrl}${path.startsWith("/") ? path : `/${path}`}`;
    const headers = new Headers(options.headers);

    if (!headers.has("Accept")) {
      headers.set("Accept", "application/json");
    }

    if (options.body && !(options.body instanceof FormData) && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }

    if (this.getToken) {
      const token = await this.getToken();
      if (token && !headers.has("Authorization")) {
        headers.set("Authorization", `Bearer ${token}`);
      }
    }

    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeoutMs);

    const mergedSignal = options.signal
      ? AbortSignal.any([options.signal, controller.signal])
      : controller.signal;

    try {
      const fetchInit: RequestInit = {
        ...options,
        credentials: options.credentials ?? this.defaultCredentials ?? "same-origin",
        cache: options.cache ?? "no-store",
        headers,
        signal: mergedSignal,
      };

      const response = await fetch(url, fetchInit);

      const requestId = response.headers.get("x-request-id") || undefined;

      if (!response.ok) {
        let errorBody: unknown = undefined;
        try {
          errorBody = await response.clone().json();
        } catch {
          errorBody = await response.text();
        }
        const error = new ApiClientError(response.status, response.statusText, errorBody, requestId);

        if (response.status === 401) {
          const normalizedPath = path.startsWith("/") ? path : `/${path}`;
          const isAuthEndpoint =
            normalizedPath.startsWith("/v1/auth/login") ||
            normalizedPath.startsWith("/v1/auth/callback") ||
            normalizedPath.startsWith("/v1/auth/refresh") ||
            normalizedPath.startsWith("/v1/auth/logout");

          if (this.autoRefreshOn401 && !isRetry && !isAuthEndpoint) {
            if (!this.refreshPromise) {
              this.refreshPromise = this.refreshSession()
                .then(() => true)
                .catch(() => false)
                .finally(() => {
                  this.refreshPromise = null;
                });
            }
            const refreshed = await this.refreshPromise;
            if (refreshed) {
              return this.request<T>(path, options, true, readResponse, timeoutMs);
            }
          }

          if (this.onUnauthorizedCallback && normalizedPath !== "/v1/auth/refresh") {
            this.onUnauthorizedCallback();
          }
        }

        throw error;
      }

      if (response.status === 204) {
        return undefined as T;
      }

      return readResponse ? await readResponse(response) : (await response.json()) as T;
    } finally {
      clearTimeout(timeoutId);
    }
  }

  listKnowledgeBases(workspaceId: string, { signal, cursor }: KnowledgeRequestOptions = {}) {
    return this.request<KnowledgePage<KnowledgeBase>>(
      knowledgePath(workspaceId, `/bases${knowledgeCursor(cursor)}`), { signal },
    );
  }

  getKnowledgeBase(workspaceId: string, baseId: string, signal?: AbortSignal) {
    return this.request<KnowledgeBase>(knowledgePath(workspaceId, `/bases/${encodeURIComponent(baseId)}`), { signal });
  }

  listKnowledgeDocuments(
    workspaceId: string, baseId: string,
    { signal, cursor, includeDeleted }: KnowledgeRequestOptions & { includeDeleted?: boolean } = {},
  ) {
    const query = new URLSearchParams();
    if (cursor) query.set("cursor", cursor);
    if (includeDeleted) query.set("include_deleted", "true");
    return this.request<KnowledgePage<KnowledgeDocument>>(
      knowledgePath(workspaceId, `/bases/${encodeURIComponent(baseId)}/documents?${query}`), { signal },
    );
  }

  getKnowledgeDocument(workspaceId: string, documentId: string, signal?: AbortSignal) {
    return this.request<KnowledgeDocument>(
      knowledgePath(workspaceId, `/documents/${encodeURIComponent(documentId)}`), { signal },
    );
  }

  listKnowledgeVersions(workspaceId: string, documentId: string, options: KnowledgeRequestOptions = {}) {
    return this.request<KnowledgeVersionPage>(knowledgePath(workspaceId,
      `/documents/${encodeURIComponent(documentId)}/versions${knowledgeCursor(options.cursor)}`),
      { signal: options.signal });
  }

  getKnowledgeLifecycle(workspaceId: string, documentId: string, signal?: AbortSignal) {
    return this.request(knowledgePath(workspaceId, `/documents/${encodeURIComponent(documentId)}/lifecycle`),
      { signal }, false, async (response) => ({
        state: await response.json() as KnowledgeLifecycle,
        etag: response.headers.get("ETag"),
      }));
  }

  deleteKnowledgeDocument(workspaceId: string, documentId: string, etag: string, signal?: AbortSignal) {
    return this.request<KnowledgeLifecycle>(knowledgePath(workspaceId, `/documents/${encodeURIComponent(documentId)}`),
      { method: "DELETE", headers: { "If-Match": etag }, signal });
  }

  restoreKnowledgeDocument(workspaceId: string, documentId: string, etag: string, signal?: AbortSignal) {
    return this.request<KnowledgeLifecycle>(knowledgePath(workspaceId, `/documents/${encodeURIComponent(documentId)}/restore`),
      { method: "POST", headers: { "If-Match": etag }, body: "{}", signal }, false, undefined, 125_000);
  }

  retryKnowledgeVersion(
    workspaceId: string, versionId: string, etag: string, key: string,
    reason: "retry_failed" | "reauthorize_expired", signal?: AbortSignal,
  ) {
    return this.request<KnowledgeJob>(knowledgePath(workspaceId, `/document-versions/${encodeURIComponent(versionId)}/ingest`),
      { method: "POST", headers: { "If-Match": etag, "Idempotency-Key": key }, body: JSON.stringify({ reason }), signal });
  }

  rebuildKnowledgeIndex(workspaceId: string, versionId: string, etag: string, key: string, signal?: AbortSignal) {
    return this.request<KnowledgeMaintenanceOperation>(
      knowledgePath(workspaceId, `/document-versions/${encodeURIComponent(versionId)}/rebuild-index`),
      { method: "POST", headers: { "If-Match": etag, "Idempotency-Key": key }, body: "{}", signal },
    );
  }

  getKnowledgeMaintenance(workspaceId: string, operationId: string, signal?: AbortSignal) {
    return this.request<KnowledgeMaintenanceOperation>(
      knowledgePath(workspaceId, `/maintenance/operations/${encodeURIComponent(operationId)}`), { signal },
    );
  }

  uploadKnowledgeDocument(
    workspaceId: string, target: { baseId: string; documentId?: string },
    key: string, metadata: KnowledgeUploadMetadata, file: File, signal?: AbortSignal,
  ) {
    const form = new FormData();
    form.append("metadata", new Blob([JSON.stringify(metadata)], { type: "application/json" }));
    form.append("file", file);
    const path = target.documentId
      ? `/documents/${encodeURIComponent(target.documentId)}/versions`
      : `/bases/${encodeURIComponent(target.baseId)}/documents`;
    return this.request<KnowledgeReceipt>(knowledgePath(workspaceId, path), {
      method: "POST", body: form, headers: { "Idempotency-Key": key }, signal,
    }, false, undefined, 125_000);
  }

  lookupKnowledgeUpload(workspaceId: string, baseId: string, key: string, signal?: AbortSignal) {
    return this.request<KnowledgeReceipt>(
      knowledgePath(workspaceId, `/bases/${encodeURIComponent(baseId)}/upload-receipt`),
      { headers: { "Idempotency-Key": key }, signal },
    );
  }

  getKnowledgeReceipt(workspaceId: string, versionId: string, signal?: AbortSignal) {
    return this.request<KnowledgeReceipt>(
      knowledgePath(workspaceId, `/document-versions/${encodeURIComponent(versionId)}/receipt`), { signal },
    );
  }

  getKnowledgeJob(workspaceId: string, jobId: string, signal?: AbortSignal) {
    return this.request<KnowledgeJob>(
      knowledgePath(workspaceId, `/ingestion-jobs/${encodeURIComponent(jobId)}`), { signal },
    );
  }

  reviewKnowledgeVersion(workspaceId: string, versionId: string, offset: number, signal?: AbortSignal) {
    return this.request(
      knowledgePath(workspaceId, `/document-versions/${encodeURIComponent(versionId)}/preview?offset=${offset}`),
      { signal }, false,
      async (response) => ({
        page: await response.json() as KnowledgeReview,
        etag: response.headers.get("ETag"),
      }),
      125_000,
    );
  }

  publishKnowledgeVersion(workspaceId: string, versionId: string, etag: string, signal?: AbortSignal) {
    return this.request<KnowledgePublication>(
      knowledgePath(workspaceId, `/document-versions/${encodeURIComponent(versionId)}/publish`),
      { method: "POST", headers: { "If-Match": etag }, body: "{}", signal }, false, undefined, 125_000,
    );
  }

  searchKnowledge(workspaceId: string, baseId: string, query: string, signal?: AbortSignal) {
    return this.request<KnowledgeSearchResult>(
      knowledgePath(workspaceId, `/bases/${encodeURIComponent(baseId)}/search`),
      { method: "POST", body: JSON.stringify({ query, top_k: 5 }), signal }, false, undefined, 65_000,
    );
  }

  openKnowledgeSource(
    workspaceId: string, source: Pick<KnowledgeSource, "document_version_id" | "chunk_id">, signal?: AbortSignal,
  ) {
    const query = new URLSearchParams({ chunk_id: source.chunk_id });
    return this.request<KnowledgeSourceResult>(
      knowledgePath(workspaceId, `/document-versions/${encodeURIComponent(source.document_version_id)}/source?${query}`),
      { signal }, false, undefined, 65_000,
    );
  }

  // --- Agents API ---
  async listAgents(
    workspaceId: string,
    options?: { limit?: number; cursor?: string; signal?: AbortSignal } | AbortSignal
  ): Promise<AgentDraftPage> {
    let limit: number | undefined;
    let cursor: string | undefined;
    let signal: AbortSignal | undefined;

    if (options instanceof AbortSignal) {
      signal = options;
    } else if (options) {
      limit = options.limit;
      cursor = options.cursor;
      signal = options.signal;
    }

    const queryParams = new URLSearchParams();
    if (limit !== undefined) {
      queryParams.set("limit", String(limit));
    }
    if (cursor !== undefined) {
      queryParams.set("cursor", cursor);
    }
    const queryString = queryParams.toString();
    const path = `/v1/workspaces/${encodeURIComponent(workspaceId)}/agents${queryString ? `?${queryString}` : ""}`;

    return this.request<AgentDraftPage>(path, {
      method: "GET",
      signal,
    });
  }

  async getAgentDraft(
    workspaceId: string,
    agentId: string,
    signal?: AbortSignal
  ): Promise<AgentDraft> {
    return this.request<AgentDraft>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/agents/${encodeURIComponent(agentId)}`,
      {
        method: "GET",
        signal,
      }
    );
  }

  async createAgentDraft(
    workspaceId: string,
    dto: CreateAgentDraftDTO,
    signal?: AbortSignal
  ): Promise<AgentDraft> {
    return this.request<AgentDraft>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/agents`,
      {
        method: "POST",
        body: JSON.stringify(dto),
        signal,
      }
    );
  }

  async replaceAgentDraftSpec(
    workspaceId: string,
    agentId: string,
    dto: ReplaceAgentDraftSpecDTO,
    ifMatch: string | number,
    signal?: AbortSignal
  ): Promise<AgentDraft> {
    const rawTag = String(ifMatch).trim();
    const formattedIfMatch = rawTag.startsWith('"') && rawTag.endsWith('"')
      ? rawTag
      : `"${rawTag}"`;
    return this.request<AgentDraft>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/agents/${encodeURIComponent(agentId)}`,
      {
        method: "PATCH",
        headers: {
          "If-Match": formattedIfMatch,
        },
        body: JSON.stringify(dto),
        signal,
      }
    );
  }

  async validateAgentDraft(
    workspaceId: string,
    agentId: string,
    dto?: ValidateAgentDraftDTO,
    signal?: AbortSignal
  ): Promise<AgentValidationResult> {
    return this.request<AgentValidationResult>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/agents/${encodeURIComponent(agentId)}/validate`,
      {
        method: "POST",
        headers: dto && dto.spec ? { "Content-Type": "application/json" } : undefined,
        body: dto && dto.spec ? JSON.stringify(dto) : undefined,
        signal,
      }
    );
  }

  async publishAgent(
    workspaceId: string,
    agentId: string,
    options: { expectedRevision: number; idempotencyKey: string },
    signal?: AbortSignal
  ): Promise<PublishResponse> {
    return this.request<PublishResponse>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/agents/${encodeURIComponent(agentId)}/publish`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Idempotency-Key": options.idempotencyKey,
        },
        body: JSON.stringify({ expected_revision: options.expectedRevision }),
        signal,
      }
    );
  }

  async listAgentVersions(
    workspaceId: string,
    agentId: string,
    options?: { limit?: number; cursor?: string; signal?: AbortSignal } | AbortSignal
  ): Promise<AgentVersionPage> {
    let limit: number | undefined;
    let cursor: string | undefined;
    let signal: AbortSignal | undefined;

    if (options instanceof AbortSignal) {
      signal = options;
    } else if (options) {
      limit = options.limit;
      cursor = options.cursor;
      signal = options.signal;
    }

    const queryParams = new URLSearchParams();
    if (limit !== undefined) {
      queryParams.set("limit", String(limit));
    }
    if (cursor !== undefined) {
      queryParams.set("cursor", cursor);
    }
    const query = queryParams.toString();
    const path = `/v1/workspaces/${encodeURIComponent(workspaceId)}/agents/${encodeURIComponent(agentId)}/versions${query ? `?${query}` : ""}`;

    return this.request<AgentVersionPage>(path, {
      method: "GET",
      signal,
    });
  }

  async listAgentPublications(
    workspaceId: string,
    agentId: string,
    signal?: AbortSignal
  ): Promise<AgentPublicationList> {
    return this.request<AgentPublicationList>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/agents/${encodeURIComponent(agentId)}/publications`,
      {
        method: "GET",
        signal,
      }
    );
  }

  async promoteAgentVersion(
    workspaceId: string,
    agentId: string,
    dto: PromoteAgentVersionRequestDTO,
    signal?: AbortSignal
  ): Promise<PromoteAgentVersionResponse> {
    return this.request<PromoteAgentVersionResponse>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/agents/${encodeURIComponent(agentId)}/promotions`,
      {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify(dto),
        signal,
      }
    );
  }

  // --- Approvals API ---
  async listApprovals(workspaceId: string, signal?: AbortSignal): Promise<ApprovalRequest[]> {
    return this.request<ApprovalRequest[]>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/approvals`,
      {
        method: "GET",
        signal,
      }
    );
  }

  async getApprovalPreview(
    workspaceId: string,
    approvalId: string,
    signal?: AbortSignal
  ): Promise<ApprovalPreview> {
    return this.request<ApprovalPreview>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/approvals/${encodeURIComponent(approvalId)}`,
      { method: "GET", signal },
    );
  }

  async commitApprovalDecision(
    workspaceId: string,
    approvalId: string,
    dto: DecisionInputDTO,
    signal?: AbortSignal
  ): Promise<DecisionResponse> {
    return this.request<DecisionResponse>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/approvals/${encodeURIComponent(approvalId)}/decision`,
      {
        method: "POST",
        body: JSON.stringify(dto),
        signal,
      }
    );
  }

  // --- Auth & Session API (SPEC-AUTH-001) ---
  async getLoginUrl(
    returnTo?: string,
    signalOrOptions?: AbortSignal | LoginUrlOptions
  ): Promise<LoginInitiateResponse> {
    const params = new URLSearchParams();
    if (returnTo) {
      params.set("return_to", returnTo);
    }
    let signal: AbortSignal | undefined;
    if (signalOrOptions instanceof AbortSignal) {
      signal = signalOrOptions;
    } else if (signalOrOptions) {
      if (signalOrOptions.invitationId) {
        params.set("invitation_id", signalOrOptions.invitationId);
      }
      if (signalOrOptions.reauth) {
        params.set("reauth", "true");
      }
      signal = signalOrOptions.signal;
    }
    const qs = params.toString();
    const query = qs ? `?${qs}` : "";
    return this.request<LoginInitiateResponse>(`/v1/auth/login${query}`, {
      method: "GET",
      signal,
    });
  }

  async getCurrentUser(signal?: AbortSignal): Promise<CurrentUserResponse> {
    return this.request<CurrentUserResponse>("/v1/auth/me", {
      method: "GET",
      signal,
    });
  }

  async refreshSession(signal?: AbortSignal): Promise<{ status: string }> {
    return this.request<{ status: string }>("/v1/auth/refresh", {
      method: "POST",
      signal,
    });
  }

  async logout(signal?: AbortSignal): Promise<{ status: string }> {
    return this.request<{ status: string }>("/v1/auth/logout", {
      method: "POST",
      signal,
    });
  }

  async exchangeWorkspaceToken(
    workspaceId: string,
    signal?: AbortSignal
  ): Promise<WorkspaceTokenResponse> {
    return this.request<WorkspaceTokenResponse>("/v1/auth/token", {
      method: "POST",
      body: JSON.stringify({ workspace_id: workspaceId }),
      signal,
    });
  }

  // --- Workspaces API (SPEC-WORKSPACE-001 / Step 03-A) ---
  async createWorkspace(
    dto: CreateWorkspaceRequestDTO,
    signal?: AbortSignal
  ): Promise<WorkspaceResponseDTO> {
    return this.request<WorkspaceResponseDTO>("/v1/workspaces", {
      method: "POST",
      body: JSON.stringify(dto),
      signal,
    });
  }

  async listWorkspaces(signal?: AbortSignal): Promise<WorkspaceListResponseDTO> {
    return this.request<WorkspaceListResponseDTO>("/v1/workspaces", {
      method: "GET",
      signal,
    });
  }

  async getWorkspace(
    workspaceId: string,
    signal?: AbortSignal
  ): Promise<WorkspaceResponseDTO> {
    return this.request<WorkspaceResponseDTO>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}`,
      {
        method: "GET",
        signal,
      }
    );
  }

  // --- Workspace Invitations API (ADR-019 / Step 03-B) ---
  async createWorkspaceInvitation(
    workspaceId: string,
    dto: CreateWorkspaceInvitationRequestDTO,
    signal?: AbortSignal
  ): Promise<WorkspaceInvitationResponseDTO> {
    return this.request<WorkspaceInvitationResponseDTO>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/invitations`,
      {
        method: "POST",
        body: JSON.stringify(dto),
        signal,
      }
    );
  }

  async listWorkspaceInvitations(
    workspaceId: string,
    options: ListWorkspaceInvitationsOptions = {}
  ): Promise<WorkspaceInvitationListResponseDTO> {
    const params = new URLSearchParams();
    if (options.limit !== undefined) {
      params.set("limit", String(options.limit));
    }
    if (options.cursor) {
      params.set("cursor", options.cursor);
    }
    const query = params.toString();
    const suffix = query ? `?${query}` : "";
    return this.request<WorkspaceInvitationListResponseDTO>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/invitations${suffix}`,
      {
        method: "GET",
        signal: options.signal,
      }
    );
  }

  async resendWorkspaceInvitation(
    workspaceId: string,
    invitationId: string,
    signal?: AbortSignal
  ): Promise<WorkspaceInvitationResponseDTO> {
    return this.request<WorkspaceInvitationResponseDTO>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/invitations/${encodeURIComponent(invitationId)}/resend`,
      {
        method: "POST",
        signal,
      }
    );
  }

  async revokeWorkspaceInvitation(
    workspaceId: string,
    invitationId: string,
    signal?: AbortSignal
  ): Promise<WorkspaceInvitationResponseDTO> {
    return this.request<WorkspaceInvitationResponseDTO>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/invitations/${encodeURIComponent(invitationId)}/revoke`,
      {
        method: "POST",
        signal,
      }
    );
  }

  // --- Workspace Member Management API (ADR-021 / Step 03-D) ---
  async listWorkspaceMemberships(
    workspaceId: string,
    options?: ListWorkspaceMembershipsOptions
  ): Promise<WorkspaceMembershipListResponseDTO> {
    const params = new URLSearchParams();
    if (options?.limit !== undefined) {
      params.set("limit", String(options.limit));
    }
    if (options?.cursor) {
      params.set("cursor", options.cursor);
    }
    if (options?.status) {
      params.set("status", options.status);
    }
    const qs = params.toString();
    const path = qs
      ? `/v1/workspaces/${encodeURIComponent(workspaceId)}/memberships?${qs}`
      : `/v1/workspaces/${encodeURIComponent(workspaceId)}/memberships`;
    return this.request<WorkspaceMembershipListResponseDTO>(path, {
      method: "GET",
      cache: "no-store",
      signal: options?.signal,
    });
  }

  async updateWorkspaceMembershipRole(
    workspaceId: string,
    membershipId: string,
    dto: UpdateWorkspaceMembershipRoleRequestDTO,
    signal?: AbortSignal
  ): Promise<WorkspaceMembershipRoleUpdateResponseDTO> {
    return this.request<WorkspaceMembershipRoleUpdateResponseDTO>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/memberships/${encodeURIComponent(membershipId)}/role`,
      {
        method: "PATCH",
        body: JSON.stringify(dto),
        cache: "no-store",
        signal,
      }
    );
  }

  async revokeWorkspaceMembership(
    workspaceId: string,
    membershipId: string,
    dto: RevokeWorkspaceMembershipRequestDTO,
    signal?: AbortSignal
  ): Promise<WorkspaceMembershipRevokeResponseDTO> {
    return this.request<WorkspaceMembershipRevokeResponseDTO>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/memberships/${encodeURIComponent(membershipId)}/revoke`,
      {
        method: "POST",
        body: JSON.stringify(dto),
        cache: "no-store",
        signal,
      }
    );
  }

  // --- Global Invitation Acceptance API (ADR-020 / Step 03-C) ---
  async createInvitationHandoff(
    invitationId: string,
    dto: InvitationHandoffRequestDTO,
    signal?: AbortSignal
  ): Promise<InvitationHandoffResponseDTO> {
    return this.request<InvitationHandoffResponseDTO>(
      `/v1/invitations/${encodeURIComponent(invitationId)}/handoff`,
      {
        method: "POST",
        body: JSON.stringify(dto),
        referrerPolicy: "no-referrer",
        cache: "no-store",
        signal,
      }
    );
  }

  async previewInvitation(
    invitationId: string,
    signal?: AbortSignal
  ): Promise<InvitationPreviewResponseDTO> {
    return this.request<InvitationPreviewResponseDTO>(
      `/v1/invitations/${encodeURIComponent(invitationId)}/preview`,
      {
        method: "POST",
        referrerPolicy: "no-referrer",
        cache: "no-store",
        signal,
      }
    );
  }

  async acceptInvitation(
    invitationId: string,
    signal?: AbortSignal
  ): Promise<InvitationAcceptResponseDTO> {
    return this.request<InvitationAcceptResponseDTO>(
      `/v1/invitations/${encodeURIComponent(invitationId)}/accept`,
      {
        method: "POST",
        referrerPolicy: "no-referrer",
        cache: "no-store",
        signal,
      }
    );
  }
  listTools(workspaceId: string, cursor?: string, limit?: number) {
    return this.request<ToolPage<ToolSummary>>(registryPath(workspaceId) + registryQuery(cursor, limit));
  }

  createTool(workspaceId: string, tool: CreateTool) {
    return this.request<ToolSummary>(registryPath(workspaceId), { method: "POST", body: JSON.stringify(tool) });
  }

  listToolVersions(workspaceId: string, toolId: string, cursor?: string, limit?: number) {
    return this.request<ToolPage<ToolVersionMetadata>>(registryPath(workspaceId, toolId) + "/versions" + registryQuery(cursor, limit));
  }

  createToolVersion(workspaceId: string, toolId: string, spec: ToolSpecV2) {
    return this.request<ToolVersionSummary>(registryPath(workspaceId, toolId) + "/versions",
      { method: "POST", body: JSON.stringify(spec) });
  }

  listToolGrants(workspaceId: string, toolId: string, cursor?: string, limit?: number) {
    return this.request(registryPath(workspaceId, toolId) + "/grants" + registryQuery(cursor, limit),
      { cache: "no-store" }, false, readGrantResponse<ToolPage<ToolGrant>>);
  }

  createToolGrant(workspaceId: string, toolId: string, role: ToolRole, etag: string) {
    return this.request(registryPath(workspaceId, toolId) + "/grants", {
      method: "POST", headers: { "If-Match": etag },
      body: JSON.stringify({ principalKind: "role", principalKey: role, allowedOperation: "invoke" }),
    }, false, readGrantResponse<{ id: string }>);
  }

  deleteToolGrant(workspaceId: string, toolId: string, grantId: string, etag: string) {
    return this.request<void>(registryPath(workspaceId, toolId) + "/grants/" + encodeURIComponent(grantId),
      { method: "DELETE", headers: { "If-Match": etag } });
  }

}

export const defaultApiClient = new ControlApiClientV2();
