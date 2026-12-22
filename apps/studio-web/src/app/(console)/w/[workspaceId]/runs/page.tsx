"use client";

import React from "react";
import { PageHeader, EmptyState } from "@enterprise/ui";

export default function RunsPage({
  params,
}: {
  params: { workspaceId: string };
}) {
  const workspaceId = params.workspaceId;

  return (
    <div>
      <PageHeader
        title="Runs & Traces"
        description="Theo dõi trạng thái, kết quả và các bước thực thi của Run."
        breadcrumbs={[
          { label: "Workspace", href: `/w/${workspaceId}/overview` },
          { label: "Runs & Traces", isCurrent: true },
        ]}
      />
      <EmptyState
        title="Chưa kết nối lịch sử Run"
        description="Studio chưa tải lịch sử và sự kiện Run của Workspace này. Bạn chưa thể xem kết quả hoặc theo dõi Run tại đây."
      />
    </div>
  );
}
