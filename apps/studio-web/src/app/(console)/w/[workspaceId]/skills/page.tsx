"use client";

import React from "react";
import { PageHeader, EmptyState } from "@enterprise/ui";

export default function SkillsPage({
  params,
}: {
  params: { workspaceId: string };
}) {
  const workspaceId = params.workspaceId;

  return (
    <div>
      <PageHeader
        title="Skills"
        description="Các gói hướng dẫn có thể gắn vào Agent."
        breadcrumbs={[
          { label: "Workspace", href: `/w/${workspaceId}/overview` },
          { label: "Skills", isCurrent: true },
        ]}
      />
      <EmptyState
        title="Chưa kết nối danh sách Skills"
        description="Studio chưa tải danh sách Skills từ Workspace này. Bạn chưa thể xem hoặc quản lý Skills tại đây."
      />
    </div>
  );
}
