"use client";

import { useParams } from "next/navigation";

import React from "react";
import { PageHeader, EmptyState } from "@enterprise/ui";

export default function WorkflowsPage() {
  const { workspaceId } = useParams<{ workspaceId: string }>();

  return (
    <div>
      <PageHeader
        title="Workflows"
        description="Các quy trình phối hợp nhiều bước và Agent."
        breadcrumbs={[
          { label: "Workspace", href: `/w/${workspaceId}/overview` },
          { label: "Workflows", isCurrent: true },
        ]}
      />
      <EmptyState
        title="Trình soạn thảo Workflow chưa khả dụng"
        description="Bạn chưa thể tạo hoặc chỉnh sửa Workflow tại đây. Để cấu hình một Agent, mở AI Agents."
      />
    </div>
  );
}
