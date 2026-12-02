"use client";

import { useCallback, useRef, useState } from "react";
import {
  defaultApiClient,
  ApiClientError,
  type AgentDraftMetadata,
  type PublishResponse,
} from "@enterprise/api-client";
import {
  AgentPublishScope,
  clearPendingPublishIntent,
  getPendingPublishIntent,
  savePendingPublishIntent,
  generateSecureIdempotencyKey,
} from "../../lib/agent-draft-state";
import type { AgentWorkflowContext } from "./types";

export function useAgentPublication({
  workspaceId,
  actorId,
  requestScope,
  showToast,
  fetchAgents,
}: AgentWorkflowContext & { actorId: string; fetchAgents(): Promise<void> }) {
  const publishScope = useRef(new AgentPublishScope());

  const [publishTargetAgent, setPublishTargetAgent] =
    useState<AgentDraftMetadata | null>(null);

  const [publishIdempotencyKey, setPublishIdempotencyKey] =
    useState<string>("");

  const [publishRevision, setPublishRevision] = useState<number>(1);

  const [isPublishing, setIsPublishing] = useState(false);

  const [publishReceipt, setPublishReceipt] = useState<PublishResponse | null>(
    null,
  );

  const [publishMessage, setPublishMessage] = useState<string | null>(null);

  const [isRecoveredIntent, setIsRecoveredIntent] = useState(false);

  const [pendingCreatedAt, setPendingCreatedAt] = useState<number | null>(null);

  const createPublishKey = (): string | null => {
    try {
      return generateSecureIdempotencyKey();
    } catch {
      showToast(
        "Trình duyệt không hỗ trợ tạo khóa an toàn. Không gửi yêu cầu xuất bản.",
        "error",
      );
      return null;
    }
  };

  const handleOpenPublishModal = (agent: AgentDraftMetadata) => {
    const pending = getPendingPublishIntent(
      actorId,
      workspaceId,
      agent.agent_id,
    );
    const recovered =
      pending && (pending.status === "pending" || pending.status === "unknown");
    const key = recovered ? pending.operationKey : createPublishKey();
    if (!key) return;
    setPublishMessage(null);
    setPublishReceipt(null);
    setPublishTargetAgent(agent);

    if (recovered) {
      setPublishIdempotencyKey(pending.operationKey);
      setPublishRevision(pending.expectedRevision);
      setPendingCreatedAt(pending.createdAt || Date.now());
      setIsRecoveredIntent(true);
      setPublishMessage(null);
    } else {
      setPublishIdempotencyKey(key);
      setPublishRevision(agent.revision);
      setPendingCreatedAt(null);
      setIsRecoveredIntent(false);
    }
  };

  const handleClosePublishModal = () => {
    publishScope.current.invalidate();
    setPublishTargetAgent(null);
    setPublishMessage(null);
    setIsPublishing(false);
    setPublishReceipt(null);
    setIsRecoveredIntent(false);
    setPendingCreatedAt(null);
  };

  const handleCreateFreshIntent = () => {
    if (!publishTargetAgent) return;
    const freshKey = createPublishKey();
    if (!freshKey) return;
    clearPendingPublishIntent(
      actorId,
      workspaceId,
      publishTargetAgent.agent_id,
    );
    setPublishIdempotencyKey(freshKey);
    setPublishRevision(publishTargetAgent.revision);
    setPendingCreatedAt(null);
    setIsRecoveredIntent(false);
    setPublishMessage(null);
    showToast("Đã hủy ý định cũ và tạo khóa xuất bản mới.", "info");
  };

  const handleConfirmPublish = async () => {
    if (!publishTargetAgent) return;

    const targetActorId = actorId;
    const targetAgent = publishTargetAgent;
    const targetAgentId = targetAgent.agent_id;
    const targetRevision = publishRevision;
    const targetKey = publishIdempotencyKey;

    const publishOp = publishScope.current.begin(
      workspaceId,
      targetAgentId,
      targetKey,
      targetRevision,
    );

    savePendingPublishIntent({
      actorId: targetActorId,
      workspaceId,
      agentId: targetAgentId,
      operationKey: targetKey,
      expectedRevision: targetRevision,
      status: "pending",
      createdAt: Date.now(),
    });

    setIsPublishing(true);
    setPublishMessage(null);
    setPublishReceipt(null);

    const workspaceSignal = requestScope.current.capture();
    try {
      const res = await defaultApiClient.publishAgent(
        workspaceId,
        targetAgentId,
        {
          expectedRevision: targetRevision,
          idempotencyKey: targetKey,
        },
        publishOp.signal,
      );

      if (!workspaceSignal.isCurrent() || !publishOp.isCurrent()) return;
      if (!publishOp.matchesResponse(res)) return;

      // Confirmed success: clear pending intent
      clearPendingPublishIntent(targetActorId, workspaceId, targetAgentId);

      setPublishReceipt(res);
      setIsPublishing(false);
      showToast(
        `Đã xuất bản Tác tử "${targetAgent.display_name}" thành phiên bản ${res.version}.`,
        "success",
      );
      await fetchAgents();
    } catch (err: unknown) {
      if (!workspaceSignal.isCurrent() || !publishOp.isCurrent()) return;

      if (err instanceof ApiClientError) {
        if (err.status === 412) {
          clearPendingPublishIntent(targetActorId, workspaceId, targetAgentId);
          setPublishMessage(
            "Bản nháp đã bị thay đổi trước khi xuất bản. Vui lòng đóng hộp thoại và tải lại trang.",
          );
          return;
        }
        if (err.status === 422) {
          clearPendingPublishIntent(targetActorId, workspaceId, targetAgentId);
          setPublishMessage(
            "Tác tử chưa sẵn sàng xuất bản: phụ thuộc hoặc cấu hình không hợp lệ. Vui lòng kiểm tra lại chẩn đoán.",
          );
          return;
        }
        if (err.status === 403) {
          clearPendingPublishIntent(targetActorId, workspaceId, targetAgentId);
          setPublishMessage(
            "Từ chối truy cập: Bạn không có quyền xuất bản Tác tử.",
          );
          return;
        }
        if (err.status === 409) {
          setPublishMessage(
            "Xung đột xuất bản: Khóa idempotency đã được dùng với yêu cầu khác hoặc đang được xử lý đồng thời.",
          );
          return;
        }
        // Other API errors: keep intent in storage as unknown for recovery
        savePendingPublishIntent({
          actorId: targetActorId,
          workspaceId,
          agentId: targetAgentId,
          operationKey: targetKey,
          expectedRevision: targetRevision,
          status: "unknown",
          createdAt: Date.now(),
        });
        setPublishMessage(
          err.message || "Dịch vụ xuất bản tạm thời không khả dụng.",
        );
      } else {
        // Network timeout / lost connection: PRESERVE intent (P0-03)
        savePendingPublishIntent({
          actorId: targetActorId,
          workspaceId,
          agentId: targetAgentId,
          operationKey: targetKey,
          expectedRevision: targetRevision,
          status: "unknown",
          createdAt: Date.now(),
        });
        setPublishMessage(
          "Không thể xác nhận phản hồi từ máy chủ. Yêu cầu xuất bản đã được lưu để bạn có thể tiếp tục kiểm tra và khôi phục (Verify & Recover).",
        );
      }
    } finally {
      if (workspaceSignal.isCurrent() && publishOp.isCurrent()) {
        setIsPublishing(false);
      }
    }
  };

  const resetPublicationState = useCallback(() => {
    setPublishTargetAgent(null);
    setPublishIdempotencyKey("");
    setPublishRevision(1);
    setIsPublishing(false);
    setPublishReceipt(null);
    setPublishMessage(null);
    setIsRecoveredIntent(false);
    setPendingCreatedAt(null);
  }, []);

  return {
    resetPublicationState,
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
  };
}
