"use client";

import { useCallback, useEffect, useRef } from "react";
import { ApiClientError, type KnowledgeLocator } from "@enterprise/api-client";
import styles from "./knowledge.module.css";

export function useKnowledgeRequest(parent: AbortSignal) {
  const active = useRef<AbortController | null>(null);
  const cancel = useCallback(() => active.current?.abort(), []);
  useEffect(() => cancel, [cancel, parent]);
  const start = useCallback(() => {
    cancel();
    const controller = new AbortController();
    active.current = controller;
    return AbortSignal.any([parent, controller.signal]);
  }, [cancel, parent]);
  return { start, cancel };
}

const errors: Record<string, string> = {
  unsupported_format: "Định dạng này chưa được hỗ trợ.",
  mime_mismatch: "Kiểu nội dung không khớp với định dạng tệp.",
  invalid_encoding: "Hãy lưu tệp văn bản dưới dạng UTF-8 rồi tải lại.",
  empty_document: "Tệp không có nội dung để xử lý.",
  corrupt_document: "Không thể đọc tệp. Hãy kiểm tra lại tệp gốc.",
  unsupported_content: "Tệp chứa nội dung nằm ngoài phạm vi xử lý.",
  parser_limit: "Tệp vượt giới hạn xử lý của định dạng này.",
  incomplete_extraction: "Tệp còn thiếu nội dung bắt buộc và chưa thể xuất bản.",
  embedding_limit: "Nội dung vượt giới hạn xử lý của mô hình.",
  authority_denied: "Quyền xử lý đã hết hiệu lực hoặc bị thu hồi.",
  authority_expired: "Lượt xử lý đã hết hạn. Có thể yêu cầu xử lý lại nếu bạn còn quyền.",
  receipt_in_progress: "Máy chủ đang tiếp nhận lượt tải lên này.",
  receipt_expired: "Lượt tiếp nhận này đã hết hạn.",
  idempotency_hash_conflict: "Lượt tải lên này đã được ghi nhận với nội dung khác.",
  version_not_ready: "Phiên bản chưa sẵn sàng để xem lại hoặc xuất bản.",
  publication_incomplete: "Phiên bản thiếu dữ liệu bắt buộc để xuất bản.",
  restore_not_ready: "Chưa thể khôi phục. Máy chủ chưa xác nhận đủ dữ liệu hoặc chỉ mục của tài liệu.",
  restore_unavailable: "Tài liệu không còn trong cửa sổ khôi phục.",
  purge_in_progress: "Nội dung đã được đưa vào đợt dọn vật lý.",
  stale_version: "Dữ liệu đã thay đổi. Hãy tải lại danh sách từ đầu.",
  index_integrity: "Dữ liệu nguồn hoặc chỉ mục không còn đầy đủ.",
  retrieval_capacity_exceeded: "Kho vượt giới hạn tìm kiếm hiện tại.",
};

export function knowledgeError(error: unknown, notFound = "Không tìm thấy dữ liệu hoặc quyền truy cập đã thay đổi.") {
  if (!(error instanceof ApiClientError)) return "Không nhận được phản hồi. Hãy kiểm tra kết nối rồi thử lại.";
  if (error.status === 401) return "Phiên đăng nhập đã hết hiệu lực.";
  if (error.status === 403) return "Bạn không có quyền thực hiện thao tác này.";
  if (error.status === 404) return notFound;
  if (error.status === 412) return "Tài liệu đã thay đổi. Hãy xem lại phiên bản trước khi xuất bản.";
  if (error.status === 428 || error.status === 400) return "Yêu cầu không hợp lệ. Hãy tải lại dữ liệu trước khi tiếp tục.";
  if (error.status === 413) return "Dữ liệu gửi lên vượt giới hạn máy chủ.";
  if (error.status === 429) return "Dịch vụ đang bận hoặc đã đạt giới hạn sử dụng. Hãy thử lại sau.";
  return (error.errorCode && errors[error.errorCode])
    || (error.status >= 500 ? "Dịch vụ Knowledge hiện không phản hồi hoặc chưa được bật." : "Máy chủ không chấp nhận yêu cầu.");
}

export function processingError(code: string | null) {
  return (code && errors[code]) || "Máy chủ báo xử lý thất bại. Kiểm tra chi tiết trước khi gửi phiên bản khác.";
}

export function isDenied(error: unknown) {
  return error instanceof ApiClientError && (error.status === 401 || error.status === 403 || error.status === 404);
}

export function LocationList({ locators }: { locators: KnowledgeLocator[] }) {
  if (!locators.length) return null;
  return (
    <details className={styles.details}>
      <summary>Vị trí trong tài liệu</summary>
      <ul>
        {locators.map((location, index) => (
          <li key={index}>
            {location.kind === "normalized_span" && <>Văn bản chuẩn hóa</>}
            {location.kind === "office_unit_span" && <>Đơn vị {location.unit_id}</>}
            {location.kind === "pdf_page_span" && <>Trang {location.page}, khối {location.block_ordinal}</>}
            {location.kind === "pdf_ocr_span" && <>Trang {location.page}, vùng {location.region_ordinal}, dòng {location.line}, từ {location.word}</>}
            {" · "}[{location.start}, {location.end})
            {"box" in location && <> · Khung [{location.box.x0}, {location.box.y0}, {location.box.x1}, {location.box.y1}]</>}
            {"frame" in location && <details><summary>Hệ tọa độ</summary><pre>{JSON.stringify(location.frame, null, 2)}</pre></details>}
          </li>
        ))}
      </ul>
    </details>
  );
}

export const VERSION_ID_PATTERN = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}";
export const versionIdPattern = new RegExp(`^${VERSION_ID_PATTERN}$`);
