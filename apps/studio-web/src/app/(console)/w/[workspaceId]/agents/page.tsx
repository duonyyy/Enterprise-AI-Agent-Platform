"use client";

import React, {
  useState,
  useEffect,
  useCallback,
  useRef,
  useLayoutEffect,
} from "react";
import { useRouter } from "next/navigation";
import { useWorkspaceSession } from "../workspace-context";
import { PageHeader, StatusBadge, Button, StaleBanner } from "@enterprise/ui";
import {
  defaultApiClient,
  AgentDraftMetadata,
  AgentDraft,
  ApiClientError,
  CreateAgentDraftDTO,
} from "@enterprise/api-client";

import { AgentRequestScope } from "../../../../../lib/agent-draft-state";

import { useAgentList } from "../../../../../features/agents/use-agent-list";
import { useAgentPublication } from "../../../../../features/agents/use-agent-publication";
import { useAgentPromotion } from "../../../../../features/agents/use-agent-promotion";
import styles from "./agents.module.css";
import { AgentList, ViewMode, StarterTemplate } from "./agent-list";
import { AgentCreateModal } from "./agent-create-modal";
import { AgentWorkshop } from "./agent-workshop";
import { AgentPublishModal, AgentPromoteModal } from "./agent-release-modal";

type ToastType = "success" | "error" | "info";

interface ToastNotification {
  id: number;
  message: string;
  type: ToastType;
}

export default function AgentsPage({
  params,
}: {
  params: { workspaceId: string };
}) {
  const workspaceId = params.workspaceId || "default";
  const router = useRouter();
  const { currentUser } = useWorkspaceSession();
  const actorId = currentUser.user_id;

  // Scopes (R04C-04, R04C-05, Concurrency Isolation, 04-D)
  const requestScope = useRef(new AgentRequestScope());

  const editorScope = useRef(new AgentRequestScope());

  const editorAgentId = useRef<string | null>(null);

  // View Mode: Table vs Grid Cards
  const [viewMode, setViewMode] = useState<ViewMode>("table");

  // Create Modal State
  const [isCreateModalOpen, setIsCreateModalOpen] = useState(false);
  const [selectedTemplate, setSelectedTemplate] =
    useState<StarterTemplate | null>(null);
  const [createError, setCreateError] = useState("");
  const [isSubmittingCreate, setIsSubmittingCreate] = useState(false);

  // Editor Drawer / Workshop State
  const [isEditorOpen, setIsEditorOpen] = useState(false);
  const [activeDraft, setActiveDraft] = useState<AgentDraft | null>(null);

  // UI Toast & Clipboard Feedback
  const [toast, setToast] = useState<ToastNotification | null>(null);
  const toastTimerRef = useRef<NodeJS.Timeout | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  // Focus and trigger references for accessibility
  const searchFieldRef = useRef<HTMLInputElement>(null);
  const createButtonRef = useRef<HTMLButtonElement>(null);

  const showToast = useCallback(
    (message: string, type: ToastType = "success") => {
      if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
      setToast({ id: Date.now(), message, type });
      toastTimerRef.current = setTimeout(() => {
        setToast(null);
      }, 4000);
    },
    [],
  );

  const dismissToast = useCallback(() => {
    if (toastTimerRef.current) clearTimeout(toastTimerRef.current);
    setToast(null);
  }, []);

  const handleCopyText = useCallback(
    (text: string, label: string) => {
      if (typeof navigator !== "undefined" && navigator.clipboard) {
        navigator.clipboard.writeText(text);
        setCopiedKey(label);
        setTimeout(() => setCopiedKey(null), 2500);
        showToast(`Đã sao chép ${label} vào clipboard.`, "info");
      }
    },
    [showToast],
  );

  const {
    listScope,
    agents,
    setAgents,
    viewState,
    setViewState,
    errorMessage,
    errorStatus,
    requestId,
    searchQuery,
    setSearchQuery,
    statusFilter,
    setStatusFilter,
    isRefreshing,
    currentPage,
    setCurrentPage,
    nextCursor,
    isLoadingMore,
    itemsPerPage,
    fetchAgents,
    handleLoadMoreAgents,
    filteredAgents,
    totalPages,
    handleResetFilters,
    resetListState,
  } = useAgentList({ workspaceId, actorId, router, requestScope, showToast });

  const {
    publishScope,
    publishTargetAgent,
    publishIdempotencyKey,
    publishRevision,
    isPublishing,
    publishReceipt,
    publishMessage,
    isRecoveredIntent,
    pendingCreatedAt,
    handleOpenPublishModal,
    handleClosePublishModal,
    handleCreateFreshIntent,
    handleConfirmPublish,
    resetPublicationState,
  } = useAgentPublication({
    workspaceId,
    actorId,
    requestScope,
    showToast,
    fetchAgents,
  });

  const {
    promoteScope,
    promoteDialogScope,
    historyScope,
    historyVersions,
    setHistoryVersions,
    historyPublications,
    setHistoryPublications,
    isLoadingHistory,
    setIsLoadingHistory,
    historyError,
    setHistoryError,
    setHistoryAgentId,
    historyNextCursor,
    setHistoryNextCursor,
    isLoadingHistoryMore,
    setIsLoadingHistoryMore,
    isPromoteModalOpen,
    setIsPromoteModalOpen,
    promoteTargetVersion,
    setPromoteTargetVersion,
    promoteEnvironment,
    isPromoting,
    setIsPromoting,
    promoteError,
    promoteConflict,
    fetchAgentHistory,
    handleOpenPromoteModal,
    handleClosePromoteModal,
    handleReloadPromotionState,
    handleConfirmPromote,
    handleSetPromoteEnvironment,
    resetPromotionState,
  } = useAgentPromotion({
    workspaceId,
    requestScope,
    showToast,
    fetchAgents,
    activeDraft,
    editorScope,
    editorAgentId,
  });

  // Reset all scoped state and abort in-flight requests on workspace or actor switch (RF04-08)
  useLayoutEffect(() => {
    const scope = requestScope.current;
    const list = listScope.current;
    const editor = editorScope.current;
    const publish = publishScope.current;
    const promote = promoteScope.current;
    const history = historyScope.current;
    const promoteDialog = promoteDialogScope.current;

    scope.reset();
    list.reset();
    editor.invalidate();
    editorAgentId.current = null;
    publish.invalidate();
    promote.invalidate();
    history.invalidate();
    promoteDialog.invalidate();

    resetListState();

    setIsCreateModalOpen(false);
    setSelectedTemplate(null);
    setCreateError("");
    setIsSubmittingCreate(false);

    resetPromotionState();
    setActiveDraft(null);
    setIsEditorOpen(false);
    resetPublicationState();
    dismissToast();

    return () => {
      scope.invalidate();
      list.invalidate();
      editor.invalidate();
      publish.invalidate();
      promote.invalidate();
      history.invalidate();
      promoteDialog.invalidate();
    };
  }, [
    workspaceId,
    actorId,
    dismissToast,
    resetListState,
    resetPublicationState,
    resetPromotionState,
    historyScope,
    listScope,
    promoteDialogScope,
    promoteScope,
    publishScope,
  ]);

  // Initial load on workspace or actor change (RF04-08)
  useEffect(() => {
    if (!workspaceId || !actorId) return;
    fetchAgents();

    return () => {
      if (toastTimerRef.current) {
        clearTimeout(toastTimerRef.current);
      }
    };
  }, [fetchAgents, workspaceId, actorId]);

  // Create Draft Action (P1-03)
  const handleOpenCreateModal = useCallback(() => {
    setSelectedTemplate(null);
    setCreateError("");
    setIsCreateModalOpen(true);
  }, []);

  const handleApplyTemplate = useCallback(
    (template: StarterTemplate) => {
      setSelectedTemplate(template);
      setCreateError("");
      setIsCreateModalOpen(true);
      showToast(
        `Đã áp dụng mẫu "${template.name}". Hãy kiểm tra và nhấn Tạo bản nháp.`,
        "info",
      );
    },
    [showToast],
  );

  const handleSubmitCreateAgent = async (
    dto: CreateAgentDraftDTO,
  ): Promise<boolean> => {
    setIsSubmittingCreate(true);
    setCreateError("");

    const workspace = requestScope.current.capture();
    try {
      const created = await defaultApiClient.createAgentDraft(
        workspaceId,
        dto,
        workspace.signal,
      );
      if (!workspace.isCurrent()) return false;

      const meta: AgentDraftMetadata = {
        agent_id: created.agent_id,
        slug: created.slug,
        display_name: created.display_name,
        revision: created.revision,
        archived_at: created.archived_at,
        created_at: created.created_at,
      };

      setAgents((prev) => [meta, ...prev]);
      setIsCreateModalOpen(false);
      showToast(
        `Đã tạo bản nháp Tác tử "${meta.display_name}" thành công (revision ${meta.revision}).`,
        "success",
      );
      if (viewState === "empty") setViewState("ready");
      return true;
    } catch (err: unknown) {
      if (!workspace.isCurrent()) return false;

      if (err instanceof ApiClientError) {
        if (err.isUnauthorized) {
          router.replace(
            `/login?error=session_expired&return_to=${encodeURIComponent(
              window.location.pathname,
            )}`,
          );
          return false;
        }
        if (err.status === 409) {
          setCreateError(
            `Định danh slug "${dto.slug}" đã tồn tại trong Workspace này.`,
          );
          return false;
        }
        if (err.status === 403) {
          setCreateError(
            "Từ chối truy cập: Bạn không có quyền khởi tạo Tác tử (cần vai trò Developer, Admin, hoặc Owner).",
          );
          return false;
        }
        if (err.status === 422) {
          const detail =
            typeof err.body === "object" &&
            err.body !== null &&
            "detail" in err.body
              ? (err.body as { detail: { message?: string } }).detail?.message
              : undefined;
          setCreateError(
            `Dữ liệu không hợp lệ: ${detail || "AgentSpec không đúng định dạng chuẩn."}`,
          );
          return false;
        }
        setCreateError(err.message || "Lỗi máy chủ khi tạo bản nháp Agent.");
      } else {
        setCreateError(
          err instanceof Error ? err.message : "Đã xảy ra lỗi không xác định.",
        );
      }
      return false;
    } finally {
      if (workspace.isCurrent()) {
        setIsSubmittingCreate(false);
      }
    }
  };

  // Open Editor
  const handleOpenEditor = async (agent: AgentDraftMetadata) => {
    editorScope.current.reset();
    historyScope.current.invalidate();
    promoteScope.current.invalidate();
    promoteDialogScope.current.invalidate();
    editorAgentId.current = agent.agent_id;

    setActiveDraft(null);
    setHistoryVersions([]);
    setHistoryPublications([]);
    setHistoryAgentId(null);
    setHistoryNextCursor(null);
    setHistoryError(null);
    setIsLoadingHistoryMore(false);
    setIsPromoting(false);
    setIsPromoteModalOpen(false);
    setPromoteTargetVersion(null);

    const workspace = requestScope.current.capture();
    const editor = editorScope.current.capture();

    try {
      const draft = await defaultApiClient.getAgentDraft(
        workspaceId,
        agent.agent_id,
        editor.signal,
      );
      if (!workspace.isCurrent() || !editor.isCurrent()) return;

      setActiveDraft(draft);
      setIsEditorOpen(true);
      fetchAgentHistory(agent.agent_id);
    } catch (err: unknown) {
      if (!workspace.isCurrent() || !editor.isCurrent()) return;
      if (err instanceof ApiClientError && err.status === 404) {
        showToast("Tác tử không tồn tại trong Workspace này.", "error");
        fetchAgents();
        return;
      }
      showToast("Không thể tải chi tiết bản nháp Agent.", "error");
    }
  };

  const handleCloseEditor = () => {
    editorScope.current.invalidate();
    historyScope.current.invalidate();
    promoteScope.current.invalidate();
    promoteDialogScope.current.invalidate();
    editorAgentId.current = null;
    setIsEditorOpen(false);
    setActiveDraft(null);
    setHistoryVersions([]);
    setHistoryPublications([]);
    setHistoryAgentId(null);
    setHistoryNextCursor(null);
    setHistoryError(null);
    setIsLoadingHistory(false);
    setIsLoadingHistoryMore(false);
    setIsPromoting(false);
    setIsPromoteModalOpen(false);
    setPromoteTargetVersion(null);
  };

  const handleDraftSaved = (updatedDraft: AgentDraft) => {
    setActiveDraft(updatedDraft);
    setAgents((prev) =>
      prev.map((ag) =>
        ag.agent_id === updatedDraft.agent_id
          ? { ...ag, revision: updatedDraft.revision }
          : ag,
      ),
    );
  };

  // Keyboard shortcut listener (Accessibility)
  useEffect(() => {
    const handleGlobalKeyDown = (e: KeyboardEvent) => {
      const activeEl = document.activeElement as HTMLElement | null;
      const isInputFocused =
        activeEl &&
        (activeEl.tagName === "INPUT" ||
          activeEl.tagName === "TEXTAREA" ||
          activeEl.tagName === "SELECT" ||
          activeEl.isContentEditable);

      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        searchFieldRef.current?.focus();
        searchFieldRef.current?.select();
        return;
      }

      if (
        e.key === "/" &&
        !isInputFocused &&
        !isCreateModalOpen &&
        !isEditorOpen &&
        !publishTargetAgent &&
        !isPromoteModalOpen
      ) {
        e.preventDefault();
        searchFieldRef.current?.focus();
        searchFieldRef.current?.select();
        return;
      }

      if (
        !isCreateModalOpen &&
        !isEditorOpen &&
        !publishTargetAgent &&
        !isPromoteModalOpen &&
        (((e.key === "c" || e.key === "C") &&
          !e.ctrlKey &&
          !e.metaKey &&
          !e.altKey &&
          !isInputFocused) ||
          (e.altKey && e.key.toLowerCase() === "n"))
      ) {
        e.preventDefault();
        handleOpenCreateModal();
      }
    };

    window.addEventListener("keydown", handleGlobalKeyDown);
    return () => window.removeEventListener("keydown", handleGlobalKeyDown);
  }, [
    isCreateModalOpen,
    isEditorOpen,
    publishTargetAgent,
    isPromoteModalOpen,
    handleOpenCreateModal,
  ]);

  return (
    <div className={styles.agentsPageRoot}>
      {/* Toast Notification */}
      {toast && (
        <div
          role={toast.type === "error" ? "alert" : "status"}
          aria-live={toast.type === "error" ? "assertive" : "polite"}
          aria-atomic="true"
          className={`agent-toast-card toast-${toast.type}`}
        >
          <div className="toast-content-wrapper">
            <span className="toast-text">{toast.message}</span>
            <button
              type="button"
              className="toast-dismiss-button"
              onClick={dismissToast}
              aria-label="Đóng thông báo"
            >
              ✕
            </button>
          </div>
          <div className="toast-progress-bar" />
        </div>
      )}

      {/* Page Header */}
      <PageHeader
        title="AI Agents"
        description="Tạo bản nháp, chỉnh sửa hướng dẫn và kiểm tra cấu hình trước khi xuất bản Agent."
        breadcrumbs={[
          { label: "Workspace", href: `/w/${workspaceId}/overview` },
          { label: "AI Agents", isCurrent: true },
        ]}
        badge={
          (viewState === "ready" || viewState === "empty" || viewState === "stale") && (
            <StatusBadge
              status="DRAFT"
              customLabel={`${agents.length} AGENTS${nextCursor ? " ĐÃ TẢI" : ""}`}
              size="sm"
            />
          )
        }
        actions={
          <Button
            ref={createButtonRef}
            variant="primary"
            size="md"
            onClick={handleOpenCreateModal}
            aria-label="Tạo Agent mới (Nhấn C hoặc Alt+N)"
            title="Tạo Agent mới (Phím tắt: C hoặc Alt+N)"
            leftIcon={
              <svg
                aria-hidden="true"
                width="14"
                height="14"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2.5"
              >
                <line x1="12" y1="5" x2="12" y2="19" />
                <line x1="5" y1="12" x2="19" y2="12" />
              </svg>
            }
          >
            Tạo Agent
          </Button>
        }
      />

      {/* Stale Banner */}
      {viewState === "stale" && (
        <StaleBanner
          message="Danh sách có thể đã cũ. Tải lại để xem dữ liệu mới nhất từ máy chủ."
          onRefresh={fetchAgents}
          isRefreshing={isRefreshing}
        />
      )}

      {/* Agent List Component */}
      <AgentList
        agents={agents}
        filteredAgents={filteredAgents}
        viewState={viewState}
        viewMode={viewMode}
        onSetViewMode={setViewMode}
        searchQuery={searchQuery}
        onSetSearchQuery={setSearchQuery}
        statusFilter={statusFilter}
        onSetStatusFilter={setStatusFilter}
        onResetFilters={handleResetFilters}
        onRefresh={fetchAgents}
        isRefreshing={isRefreshing}
        currentPage={currentPage}
        onPageChange={setCurrentPage}
        totalPages={totalPages}
        itemsPerPage={itemsPerPage}
        nextCursor={nextCursor}
        isLoadingMore={isLoadingMore}
        onLoadMore={handleLoadMoreAgents}
        onOpenEditor={handleOpenEditor}
        onOpenPublish={handleOpenPublishModal}
        onOpenCreate={handleOpenCreateModal}
        onApplyTemplate={handleApplyTemplate}
        searchFieldRef={searchFieldRef}
        errorMessage={errorMessage}
        errorStatus={errorStatus}
        requestId={requestId}
        onContactAdmin={() =>
          showToast(
            "Liên hệ Owner hoặc Admin của Workspace để kiểm tra quyền xem Agent (agent:read).",
            "info",
          )
        }
      />

      {/* Create Agent Modal */}
      <AgentCreateModal
        workspaceId={workspaceId}
        key={`create-${workspaceId}:${actorId}`}
        isOpen={isCreateModalOpen}
        onClose={() => setIsCreateModalOpen(false)}
        onSubmit={handleSubmitCreateAgent}
        isSubmitting={isSubmittingCreate}
        errorMessage={createError}
        onClearError={() => setCreateError("")}
        initialTemplate={selectedTemplate}
      />

      {/* Agent Studio Workshop Modal */}
      <AgentWorkshop
        key={`workshop-${workspaceId}:${actorId}`}
        isOpen={isEditorOpen}
        onClose={handleCloseEditor}
        activeDraft={activeDraft}
        workspaceId={workspaceId}
        onDraftSaved={handleDraftSaved}
        historyVersions={historyVersions}
        historyPublications={historyPublications}
        isLoadingHistory={isLoadingHistory}
        isLoadingHistoryMore={isLoadingHistoryMore}
        historyError={historyError}
        historyNextCursor={historyNextCursor}
        onRefreshHistory={() =>
          activeDraft && fetchAgentHistory(activeDraft.agent_id)
        }
        onLoadMoreHistory={() =>
          activeDraft &&
          fetchAgentHistory(
            activeDraft.agent_id,
            historyNextCursor || undefined,
          )
        }
        onOpenPromoteModal={handleOpenPromoteModal}
        onShowToast={showToast}
        onCopyText={handleCopyText}
        copiedKey={copiedKey}
      />

      {/* Publish Release Modal */}
      <AgentPublishModal
        targetAgent={publishTargetAgent}
        isOpen={Boolean(publishTargetAgent)}
        onClose={handleClosePublishModal}
        idempotencyKey={publishIdempotencyKey}
        expectedRevision={publishRevision}
        isPublishing={isPublishing}
        publishReceipt={publishReceipt}
        publishMessage={publishMessage}
        isRecoveredIntent={isRecoveredIntent}
        pendingCreatedAt={pendingCreatedAt}
        onConfirmPublish={handleConfirmPublish}
        onCreateFreshIntent={handleCreateFreshIntent}
        onCopyText={handleCopyText}
        copiedKey={copiedKey}
        onGoToOverview={() => {
          handleClosePublishModal();
          router.push(`/w/${workspaceId}/overview`);
        }}
      />

      {/* Promote / Rollback Modal */}
      <AgentPromoteModal
        isOpen={isPromoteModalOpen && Boolean(promoteTargetVersion)}
        onClose={handleClosePromoteModal}
        targetVersion={promoteTargetVersion}
        agentDisplayName={activeDraft?.display_name || ""}
        publications={historyPublications}
        promoteEnvironment={promoteEnvironment}
        onSetEnvironment={handleSetPromoteEnvironment}
        isPromoting={isPromoting}
        promoteError={promoteError}
        promoteConflict={promoteConflict}
        onConfirmPromote={handleConfirmPromote}
        onReloadPromotionState={handleReloadPromotionState}
        isLoadingHistory={isLoadingHistory}
        isLoadingHistoryMore={isLoadingHistoryMore}
        historyError={historyError}
      />
    </div>
  );
}
