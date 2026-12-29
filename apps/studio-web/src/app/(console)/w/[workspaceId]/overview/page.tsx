"use client";

import { useParams } from "next/navigation";

import React from "react";
import Link from "next/link";
import { PageHeader } from "@enterprise/ui";

export default function OverviewPage() {
  const { workspaceId } = useParams<{ workspaceId: string }>();

  return (
    <div>
      <PageHeader
        title="Overview"
        description="Chọn công việc bạn muốn thực hiện trong Workspace này."
        breadcrumbs={[{ label: "Workspace", isCurrent: true }]}
      />
      <section aria-labelledby="workspace-tasks" style={{ padding: "24px", backgroundColor: "var(--bg-surface)", border: "1px solid var(--border-subtle)", borderRadius: "var(--radius-lg)" }}>
        <h2 id="workspace-tasks" style={{ fontSize: "16px", marginTop: 0 }}>Bắt đầu làm việc</h2>
        <ul style={{ display: "grid", gap: "16px", paddingLeft: "20px" }}>
          <li>
            <Link href={`/w/${workspaceId}/agents`}>Mở AI Agents</Link>
            <p>Tạo bản nháp, chỉnh sửa hướng dẫn và kiểm tra cấu hình trước khi xuất bản.</p>
          </li>
          <li>
            <Link href={`/w/${workspaceId}/settings`}>Mở Workspace Settings</Link>
            <p>Xem thông tin Workspace. Owner và Admin có thể quản lý thành viên.</p>
          </li>
        </ul>
        <p style={{ fontSize: "13px", color: "var(--text-secondary)", marginBottom: 0 }}>
          Studio chưa kết nối số liệu tổng quan và nhật ký hoạt động của Workspace này.
        </p>
      </section>
    </div>
  );
}
