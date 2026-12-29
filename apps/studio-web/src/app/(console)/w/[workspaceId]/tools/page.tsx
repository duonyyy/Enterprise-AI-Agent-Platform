"use client";

import { useParams } from "next/navigation";

import React from "react";
import { PageHeader, EmptyState } from "@enterprise/ui";

export default function ToolsPage() {
  const { workspaceId } = useParams<{ workspaceId: string }>();

  return (
    <div>
      <PageHeader
        title="Tool Registry"
        description="Danh mục Tool có thể cấu hình cho Agent."
        breadcrumbs={[
          { label: "Workspace", href: `/w/${workspaceId}/overview` },
          { label: "Tool Registry", isCurrent: true },
        ]}
      />
      <EmptyState
        title="Chưa kết nối Tool Registry"
        description="Studio chưa tải danh mục Tool của Workspace này. Bạn chưa thể xem hoặc đăng ký Tool tại đây."
      />
    </div>
  );
}
