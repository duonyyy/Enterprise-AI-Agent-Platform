"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import {
  PageHeader, DataTable, StatusBadge, Button, LoadingSkeleton,
  EmptyState, ErrorState, ForbiddenState, Column,
} from "@enterprise/ui";
import { defaultApiClient, ApprovalRequest, ApiClientError } from "@enterprise/api-client";
import { useWorkspaceSession } from "../workspace-context";

type InboxState =
  | { status: "loading" }
  | { status: "ready"; items: ApprovalRequest[] }
  | { status: "forbidden" }
  | { status: "error"; statusCode?: number; requestId?: string };

export default function ApprovalsPage() {
  const { workspaceId } = useParams<{ workspaceId: string }>();
  return <ApprovalInbox key={workspaceId} workspaceId={workspaceId} />;
}

function ApprovalInbox({ workspaceId }: { workspaceId: string }) {
  const router = useRouter();
  const { requestSignal } = useWorkspaceSession();
  const [state, setState] = useState<InboxState>({ status: "loading" });
  const activeRequest = useRef<AbortController | null>(null);

  const fetchApprovals = useCallback(async () => {
    activeRequest.current?.abort();
    const controller = new AbortController();
    activeRequest.current = controller;
    const abort = () => controller.abort();
    requestSignal.addEventListener("abort", abort, { once: true });
    if (requestSignal.aborted) controller.abort();
    if (controller.signal.aborted) return;
    setState({ status: "loading" });
    try {
      const items = await defaultApiClient.listApprovals(workspaceId, controller.signal);
      if (controller.signal.aborted) return;
      if (!Array.isArray(items)) throw new Error("Invalid approval list");
      setState({ status: "ready", items });
    } catch (error: unknown) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiClientError && error.status === 401) {
        router.replace(`/login?error=session_expired&return_to=${encodeURIComponent(`/w/${workspaceId}/approvals`)}`);
        return;
      }
      setState(
        error instanceof ApiClientError && error.status === 403
          ? { status: "forbidden" }
          : {
              status: "error",
              statusCode: error instanceof ApiClientError ? error.status : undefined,
              requestId: error instanceof ApiClientError ? error.requestId : undefined,
            },
      );
    } finally {
      requestSignal.removeEventListener("abort", abort);
    }
  }, [workspaceId, requestSignal, router]);

  useEffect(() => {
    void fetchApprovals();
    return () => activeRequest.current?.abort();
  }, [fetchApprovals]);

  const columns: Column<ApprovalRequest>[] = [
    {
      key: "id", header: "Yêu cầu và bước thực thi",
      render: (item) => (
        <div style={{ overflowWrap: "anywhere" }}>
          <strong>{item.step_key}</strong>
          <div>Yêu cầu: {item.id}</div>
          <div>Run: {item.run_id}</div>
        </div>
      ),
    },
    {
      key: "action_hash", header: "Mã băm hành động",
      render: (item) => <code style={{ overflowWrap: "anywhere" }}>{item.action_hash}</code>,
    },
    { key: "approver_role", header: "Vai trò được yêu cầu", render: (item) => item.approver_role },
    {
      key: "expires_at", header: "Hết hạn lúc",
      render: (item) => {
        const expires = new Date(item.expires_at);
        return Number.isNaN(expires.getTime()) ? "Không xác định" : (
          <time dateTime={item.expires_at}>
            {expires.toLocaleString("vi-VN", { timeZoneName: "short" })}
          </time>
        );
      },
    },
    { key: "status", header: "Trạng thái", render: (item) => <StatusBadge status={item.status} /> },
  ];

  return (
    <div>
      <PageHeader
        title="Approval Inbox"
        description="Xem các yêu cầu phê duyệt đang chờ trong Workspace này."
        breadcrumbs={[
          { label: "Workspace", href: `/w/${workspaceId}/overview` },
          { label: "Approval Inbox", isCurrent: true },
        ]}
        actions={<Button variant="secondary" onClick={() => void fetchApprovals()} isLoading={state.status === "loading"}>Tải lại danh sách</Button>}
      />
      <p role="note" style={{ fontSize: "13px", color: "var(--text-secondary)", marginBottom: "20px" }}>
        Chế độ chỉ xem. Thao tác phê duyệt và từ chối chưa khả dụng trong Studio.
      </p>
      {state.status === "loading" && <div role="status" aria-label="Đang tải yêu cầu phê duyệt"><LoadingSkeleton rows={3} columns={5} /></div>}
      {state.status === "forbidden" && <ForbiddenState message="Bạn không có quyền xem yêu cầu phê duyệt trong Workspace này. Liên hệ Owner hoặc Admin để kiểm tra quyền truy cập." />}
      {state.status === "error" && <ErrorState message="Chưa tải được yêu cầu phê duyệt. Tải lại danh sách để kiểm tra trạng thái mới nhất." statusCode={state.statusCode} requestId={state.requestId} onRetry={() => void fetchApprovals()} />}
      {state.status === "ready" && (state.items.length === 0
        ? <EmptyState title="Không có yêu cầu phê duyệt đang chờ" description="Máy chủ không trả về yêu cầu nào đang chờ và còn hạn. Bạn có thể tải lại danh sách để kiểm tra yêu cầu mới." />
        : <DataTable columns={columns} data={state.items} keyExtractor={(item) => item.id} caption="Yêu cầu phê duyệt đang chờ" />)}
    </div>
  );
}
