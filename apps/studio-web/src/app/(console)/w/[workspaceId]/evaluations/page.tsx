"use client";

import React from "react";
import { PageHeader, EmptyState } from "@enterprise/ui";

export default function EvaluationsPage({
  params,
}: {
  params: { workspaceId: string };
}) {
  const workspaceId = params.workspaceId;

  return (
    <div>
      <PageHeader
        title="Evaluations"
        description="Kết quả đánh giá chất lượng và hiệu năng của Agent."
        breadcrumbs={[
          { label: "Workspace", href: `/w/${workspaceId}/overview` },
          { label: "Evaluations", isCurrent: true },
        ]}
      />
      <EmptyState
        title="Chưa kết nối kết quả đánh giá"
        description="Studio chưa tải kết quả đánh giá của Workspace này. Chưa có số liệu để hiển thị tại màn hình này."
      />
    </div>
  );
}
