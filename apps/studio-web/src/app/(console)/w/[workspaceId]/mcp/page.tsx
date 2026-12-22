"use client";

import React from "react";
import { PageHeader, EmptyState } from "@enterprise/ui";

export default function McpPage({
  params,
}: {
  params: { workspaceId: string };
}) {
  const workspaceId = params.workspaceId;

  return (
    <div>
      <PageHeader
        title="MCP Servers"
        description="Các kết nối MCP và công cụ do máy chủ cung cấp."
        breadcrumbs={[
          { label: "Workspace", href: `/w/${workspaceId}/overview` },
          { label: "MCP Servers", isCurrent: true },
        ]}
      />
      <EmptyState
        title="Chưa kết nối danh sách MCP Servers"
        description="Studio chưa tải các kết nối MCP của Workspace này. Trạng thái kết nối và danh sách công cụ chưa có để hiển thị."
      />
    </div>
  );
}
