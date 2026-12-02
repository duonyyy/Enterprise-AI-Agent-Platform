"use client";

import { useCallback, useRef, useState, type MutableRefObject } from "react";
import {
  defaultApiClient,
  ApiClientError,
  type AgentDraft,
  type AgentVersionMetadata,
  type AgentPublication,
  type AgentEnvironment,
} from "@enterprise/api-client";
import {
  AgentPromotionScope,
  AgentRequestScope,
} from "../../lib/agent-draft-state";
import type { AgentWorkflowContext } from "./types";

export function useAgentPromotion({
  workspaceId,
  requestScope,
  showToast,
  fetchAgents,
  activeDraft,
  editorScope,
  editorAgentId,
}: AgentWorkflowContext & {
  fetchAgents(): Promise<void>;
  activeDraft: AgentDraft | null;
  editorScope: MutableRefObject<AgentRequestScope>;
  editorAgentId: MutableRefObject<string | null>;
}) {
  const promoteScope = useRef(new AgentPromotionScope());

  const promoteDialogScope = useRef(new AgentRequestScope());

  const historyScope = useRef(new AgentRequestScope());

  const [historyVersions, setHistoryVersions] = useState<
    AgentVersionMetadata[]
  >([]);

  const [historyPublications, setHistoryPublications] = useState<
    AgentPublication[]
  >([]);

  const [isLoadingHistory, setIsLoadingHistory] = useState(false);

  const [historyError, setHistoryError] = useState<string | null>(null);

  const [historyAgentId, setHistoryAgentId] = useState<string | null>(null);

  const [historyNextCursor, setHistoryNextCursor] = useState<string | null>(
    null,
  );

  const [isLoadingHistoryMore, setIsLoadingHistoryMore] = useState(false);

  const [isPromoteModalOpen, setIsPromoteModalOpen] = useState(false);

  const [promoteTargetVersion, setPromoteTargetVersion] =
    useState<AgentVersionMetadata | null>(null);

  const [promoteEnvironment, setPromoteEnvironment] =
    useState<AgentEnvironment>("development");

  const [isPromoting, setIsPromoting] = useState(false);

  const [promoteError, setPromoteError] = useState<string | null>(null);

  const [promoteConflict, setPromoteConflict] = useState(false);

  const fetchAgentHistory = useCallback(
    async (agentId: string, cursor?: string): Promise<boolean> => {
      if (editorAgentId.current !== agentId) return false;
      historyScope.current.reset();
      const request = historyScope.current.capture();
      const editor = editorScope.current.capture();
      const scope = requestScope.current.capture();
      const isCurrent = () =>
        scope.isCurrent() &&
        editor.isCurrent() &&
        request.isCurrent() &&
        editorAgentId.current === agentId;

      if (cursor) {
        setIsLoadingHistoryMore(true);
      } else {
        setIsLoadingHistory(true);
        setIsLoadingHistoryMore(false);
        setHistoryAgentId(null);
        setHistoryVersions([]);
        setHistoryPublications([]);
        setHistoryNextCursor(null);
      }
      setHistoryError(null);

      try {
        const [versionsRes, publicationsRes] = await Promise.all([
          defaultApiClient.listAgentVersions(workspaceId, agentId, {
            cursor,
            signal: request.signal,
          }),
          defaultApiClient.listAgentPublications(
            workspaceId,
            agentId,
            request.signal,
          ),
        ]);
        if (!isCurrent()) return false;
        if (
          versionsRes.items.some((item) => item.agent_id !== agentId) ||
          publicationsRes.items.some((item) => item.agent_id !== agentId)
        ) {
          throw new Error("History response does not match the selected Agent");
        }

        setHistoryVersions((previous) => {
          const versions = cursor
            ? [...previous, ...versionsRes.items]
            : versionsRes.items;
          return Array.from(
            new Map(
              versions.map((item) => [item.agent_version_id, item]),
            ).values(),
          );
        });
        setHistoryPublications(publicationsRes.items);
        setHistoryNextCursor(versionsRes.next_cursor);
        setHistoryAgentId(agentId);
        return true;
      } catch (err: unknown) {
        if (!isCurrent()) return false;
        if (err instanceof ApiClientError) {
          setHistoryError(
            err.message || "Không thể tải lịch sử phiên bản của tác tử.",
          );
        } else {
          setHistoryError(
            "Đã xảy ra lỗi không xác định khi tải lịch sử phiên bản.",
          );
        }
        return false;
      } finally {
        if (isCurrent()) {
          setIsLoadingHistory(false);
          setIsLoadingHistoryMore(false);
        }
      }
    },
    [workspaceId, editorAgentId, editorScope, requestScope],
  );

  const handleOpenPromoteModal = (version: AgentVersionMetadata) => {
    if (
      !activeDraft ||
      version.agent_id !== activeDraft.agent_id ||
      historyAgentId !== activeDraft.agent_id
    )
      return;
    promoteScope.current.invalidate();
    promoteDialogScope.current.reset();
    setIsPromoting(false);
    setPromoteTargetVersion(version);
    setPromoteEnvironment("development");
    setPromoteError(null);
    setPromoteConflict(false);
    setIsPromoteModalOpen(true);
    void fetchAgentHistory(activeDraft.agent_id);
  };

  const handleClosePromoteModal = () => {
    promoteScope.current.invalidate();
    promoteDialogScope.current.invalidate();
    setIsPromoting(false);
    setIsPromoteModalOpen(false);
    setPromoteTargetVersion(null);
    setPromoteError(null);
    setPromoteConflict(false);
    if (isPromoting) {
      showToast(
        "Kết quả điều chuyển chưa được xác nhận. Khi mở lại, hệ thống sẽ tải trạng thái môi trường từ máy chủ.",
        "info",
      );
    }
  };

  const handleReloadPromotionState = async () => {
    if (!activeDraft) return;
    const dialog = promoteDialogScope.current.capture();
    const editor = editorScope.current.capture();
    const scope = requestScope.current.capture();
    const loaded = await fetchAgentHistory(activeDraft.agent_id);
    if (
      loaded &&
      scope.isCurrent() &&
      editor.isCurrent() &&
      dialog.isCurrent()
    ) {
      setPromoteError(null);
      setPromoteConflict(false);
    }
  };

  const handleConfirmPromote = async () => {
    if (
      !promoteTargetVersion ||
      !activeDraft ||
      isPromoting ||
      promoteConflict ||
      isLoadingHistory ||
      isLoadingHistoryMore ||
      historyError ||
      historyAgentId !== activeDraft.agent_id ||
      promoteTargetVersion.agent_id !== activeDraft.agent_id
    )
      return;

    const targetVersion = promoteTargetVersion;
    const agentId = activeDraft.agent_id;
    const environment = promoteEnvironment;

    const currentPub = historyPublications.find(
      (p) => p.environment === environment,
    );
    const expectedRevision = currentPub ? currentPub.revision : 0;

    const promoOp = promoteScope.current.begin(
      workspaceId,
      agentId,
      environment,
      expectedRevision,
    );

    setIsPromoting(true);
    setPromoteError(null);
    setPromoteConflict(false);

    const workspaceSignal = requestScope.current.capture();
    const editor = editorScope.current.capture();

    try {
      const res = await defaultApiClient.promoteAgentVersion(
        workspaceId,
        agentId,
        {
          agent_version_id: targetVersion.agent_version_id,
          environment,
          expected_publication_revision: expectedRevision,
        },
        promoOp.signal,
      );

      if (
        !workspaceSignal.isCurrent() ||
        !editor.isCurrent() ||
        !promoOp.isCurrent()
      )
        return;
      if (!promoOp.matchesResponse(res)) return;

      setIsPromoting(false);
      setIsPromoteModalOpen(false);

      if (res.is_noop) {
        showToast(
          `Phiên bản v${res.version} đã được điều chuyển sẵn tới môi trường ${environment} (No-op).`,
          "info",
        );
      } else if (currentPub && res.version < currentPub.version) {
        showToast(
          `Đã quay lui môi trường ${environment} về phiên bản v${res.version}.`,
          "success",
        );
      } else {
        showToast(
          `Đã điều chuyển phiên bản v${res.version} lên môi trường ${environment}.`,
          "success",
        );
      }

      await fetchAgentHistory(agentId);
      await fetchAgents();
    } catch (err: unknown) {
      if (
        !workspaceSignal.isCurrent() ||
        !editor.isCurrent() ||
        !promoOp.isCurrent()
      )
        return;
      setIsPromoting(false);

      if (err instanceof ApiClientError) {
        if (err.status === 412) {
          setPromoteConflict(true);
          setPromoteError(
            "Xung đột phiên bản: Môi trường này vừa được cập nhật bởi một phiên làm việc khác (Revision mismatch). Vui lòng nhấn 'Tải lại' để xem con trỏ mới nhất.",
          );
          return;
        }
        if (err.status === 403) {
          setPromoteError(
            "Từ chối truy cập: Chỉ Owner hoặc Admin của Không gian làm việc mới có quyền điều chuyển phiên bản (agent:promote).",
          );
          return;
        }
        if (err.status === 422) {
          setPromoteError(
            `Không thể điều chuyển: ${err.message || "Phiên bản chưa được niêm phong hoặc phụ thuộc không hợp lệ."}`,
          );
          return;
        }
        setPromoteConflict(true);
        setPromoteError(
          "Chưa xác nhận được kết quả điều chuyển. Hãy tải lại trạng thái môi trường trước khi xác nhận một thao tác mới.",
        );
      } else {
        setPromoteConflict(true);
        setPromoteError(
          "Chưa xác nhận được kết quả điều chuyển. Hãy tải lại trạng thái môi trường trước khi xác nhận một thao tác mới.",
        );
      }
    } finally {
      if (
        workspaceSignal.isCurrent() &&
        editor.isCurrent() &&
        promoOp.isCurrent()
      ) {
        setIsPromoting(false);
      }
    }
  };

  const handleSetPromoteEnvironment = (environment: AgentEnvironment) => {
    setPromoteEnvironment(environment);
    // An unresolved command stays unresolved until authoritative reconciliation.
    if (!promoteConflict) setPromoteError(null);
  };

  const resetPromotionState = useCallback(() => {
    setHistoryVersions([]);
    setHistoryPublications([]);
    setHistoryNextCursor(null);
    setHistoryAgentId(null);
    setHistoryError(null);
    setIsLoadingHistory(false);
    setIsLoadingHistoryMore(false);
    setIsPromoteModalOpen(false);
    setPromoteTargetVersion(null);
    setIsPromoting(false);
    setPromoteError(null);
    setPromoteConflict(false);
  }, []);

  return {
    resetPromotionState,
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
  };
}
