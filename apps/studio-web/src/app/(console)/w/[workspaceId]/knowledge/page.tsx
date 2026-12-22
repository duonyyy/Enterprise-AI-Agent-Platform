"use client";

import React from "react";
import { PageHeader, EmptyState } from "@enterprise/ui";

export default function KnowledgePage({
  params,
}: {
  params: { workspaceId: string };
}) {
  const workspaceId = params.workspaceId;

  return (
    <div>
      <PageHeader
        title="Knowledge Base"
        description="Tài liệu nguồn và các phiên bản dùng cho Agent tra cứu."
        breadcrumbs={[
          { label: "Workspace", href: `/w/${workspaceId}/overview` },
          { label: "Knowledge Base", isCurrent: true },
        ]}
      />
      <EmptyState
        title="Chưa kết nối Knowledge Base"
        description="Studio chưa kết nối luồng tải lên, theo dõi xử lý và công bố tài liệu. Bạn chưa thể quản lý tài liệu tại màn hình này."
      />
    </div>
  );
}
