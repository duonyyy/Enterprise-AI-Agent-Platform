"use client";

import React, { useState, useCallback, useMemo } from "react";
import { Modal, Button, Input } from "@enterprise/ui";
import { CreateAgentDraftDTO, defaultApiClient, KnowledgeBase } from "@enterprise/api-client";
import { slugifyAgentName } from "../../../../../lib/agent-draft-state";
import { ExecutionMode, StarterTemplate } from "./agent-list";

export interface AgentCreateModalProps {
  workspaceId: string;
  isOpen: boolean;
  onClose: () => void;
  onSubmit: (dto: CreateAgentDraftDTO) => Promise<boolean>;
  isSubmitting: boolean;
  errorMessage?: string;
  onClearError: () => void;
  initialTemplate?: StarterTemplate | null;
}

export function AgentCreateModal({
  workspaceId,
  isOpen,
  onClose,
  onSubmit,
  isSubmitting,
  errorMessage,
  onClearError,
  initialTemplate,
}: AgentCreateModalProps) {
  const [name, setName] = useState(initialTemplate?.name ?? "");
  const [slug, setSlug] = useState(initialTemplate?.slug ?? "");
  const [instructions, setInstructions] = useState(initialTemplate?.instructions ?? "");
  const [modelRef, setModelRef] = useState(initialTemplate?.modelRef ?? "");
  const [mode, setMode] = useState<ExecutionMode>(initialTemplate?.mode ?? "fixed_plan");
  const [maxSteps, setMaxSteps] = useState<number | string>(initialTemplate?.maxSteps ?? 10);
  const [maxWallTime, setMaxWallTime] = useState<number | string>(initialTemplate?.maxWallTime ?? 180);
  const [maxTokens, setMaxTokens] = useState<number | string>(initialTemplate?.maxTokens ?? 16000);
  const [validationErrors, setValidationErrors] = useState<Record<string, string>>({});
  const [knowledgeRefs, setKnowledgeRefs] = useState<string[]>([]);
  const [bases, setBases] = useState<KnowledgeBase[]>([]);
  const [baseCursor, setBaseCursor] = useState<string | null>(null);
  const [baseStatus, setBaseStatus] = useState<"loading" | "ready" | "error">("loading");
  const baseRequest = React.useRef<AbortController | null>(null);

  React.useEffect(() => {
    if (!isOpen) return;
    const controller = new AbortController();
    baseRequest.current = controller;
    setKnowledgeRefs([]);
    setBases([]);
    setBaseCursor(null);
    setBaseStatus("loading");
    void defaultApiClient.listKnowledgeBases(workspaceId, { signal: controller.signal }).then(
      (page) => {
        if (controller.signal.aborted) return;
        setBases(page.items.filter((base) => base.effective_actions.includes("read")));
        setBaseCursor(page.next_cursor);
        setBaseStatus("ready");
      },
      () => { if (!controller.signal.aborted) setBaseStatus("error"); },
    );
    return () => controller.abort();
  }, [isOpen, workspaceId]);

  const loadMoreBases = async () => {
    const controller = baseRequest.current;
    if (!controller || controller.signal.aborted || !baseCursor || baseStatus === "loading") return;
    setBaseStatus("loading");
    try {
      const page = await defaultApiClient.listKnowledgeBases(workspaceId, {
        signal: controller.signal, cursor: baseCursor,
      });
      if (controller.signal.aborted) return;
      setBases((previous) => [...new Map([...previous, ...page.items.filter(
        (base) => base.effective_actions.includes("read"),
      )].map((base) => [base.id, base])).values()]);
      setBaseCursor(page.next_cursor);
      setBaseStatus("ready");
    } catch {
      if (!controller.signal.aborted) setBaseStatus("error");
    }
  };

  // Sync with template when opened with a template
  React.useEffect(() => {
    if (initialTemplate) {
      setName(initialTemplate.name);
      setSlug(initialTemplate.slug);
      setInstructions(initialTemplate.instructions);
      setModelRef(initialTemplate.modelRef);
      setMode(initialTemplate.mode);
      setMaxSteps(initialTemplate.maxSteps);
      setMaxWallTime(initialTemplate.maxWallTime);
      setMaxTokens(initialTemplate.maxTokens);
      setValidationErrors({});
    }
  }, [initialTemplate]);

  const isDirty = useMemo(() => {
    return Boolean(
      name.trim() ||
        slug.trim() ||
        instructions.trim() ||
        modelRef.trim() || knowledgeRefs.length
    );
  }, [name, slug, instructions, modelRef, knowledgeRefs]);

  const handleNameChange = (val: string) => {
    setName(val);
    onClearError();
    setValidationErrors((prev) => {
      const next = { ...prev };
      delete next.name;
      delete next.slug;
      return next;
    });
    setSlug(slugifyAgentName(val));
  };

  const handleSlugChange = (val: string) => {
    setSlug(val);
    onClearError();
    setValidationErrors((prev) => {
      const next = { ...prev };
      delete next.slug;
      return next;
    });
  };

  const handleSafeClose = useCallback(() => {
    if (isSubmitting) return;
    if (isDirty) {
      const confirmed = window.confirm(
        "Bạn có thông tin chưa lưu trong biểu mẫu tạo tác tử. Bạn có chắc chắn muốn hủy và đóng?"
      );
      if (!confirmed) return;
    }
    setValidationErrors({});
    onClearError();
    onClose();
  }, [isSubmitting, isDirty, onClose, onClearError]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (isSubmitting) return;

    const trimmedName = name.trim();
    const trimmedSlug = slug.trim();
    const trimmedInstructions = instructions.trim();
    const trimmedModelRef = modelRef.trim();

    const errors: Record<string, string> = {};

    if (!trimmedName) {
      errors.name = "Nhập tên hiển thị của Agent.";
    }

    if (!trimmedSlug) {
      errors.slug = "Nhập slug cho Agent.";
    } else if (!/^[a-z0-9_-]+$/.test(trimmedSlug)) {
      errors.slug = "Định danh Slug chỉ được chứa chữ thường không dấu, số, gạch ngang và gạch dưới.";
    }

    if (!trimmedInstructions) {
      errors.instructions = "Nhập hướng dẫn cho Agent.";
    }

    if (!trimmedModelRef) {
      errors.modelRef = "Nhập UUID của Model Config trong Workspace này.";
    }

    const stepsNum = Number(maxSteps);
    if (!Number.isInteger(stepsNum) || isNaN(stepsNum) || stepsNum < 1 || stepsNum > 50) {
      errors.maxSteps = "Số bước tối đa phải là số nguyên từ 1 đến 50.";
    }

    const wallTimeNum = Number(maxWallTime);
    if (!Number.isInteger(wallTimeNum) || isNaN(wallTimeNum) || wallTimeNum < 10 || wallTimeNum > 600) {
      errors.maxWallTime = "Thời gian chạy tối đa phải từ 10 đến 600 giây.";
    }

    const tokensNum = Number(maxTokens);
    if (!Number.isInteger(tokensNum) || isNaN(tokensNum) || tokensNum < 1000 || tokensNum > 128000) {
      errors.maxTokens = "Ngân sách Token phải từ 1,000 đến 128,000 tokens.";
    }

    if (Object.keys(errors).length > 0) {
      setValidationErrors(errors);
      return;
    }

    setValidationErrors({});

    const fullSpec = {
      schemaVersion: "1.0",
      kind: "Agent",
      metadata: {
        name: trimmedSlug,
        displayName: trimmedName,
      },
      mode,
      modelRef: trimmedModelRef,
      persona: {
        instructions: trimmedInstructions,
      },
      toolRefs: [],
      skillRefs: [],
      knowledgeRefs,
      limits: {
        maxSteps: stepsNum,
        maxWallTimeSeconds: wallTimeNum,
        maxTotalTokens: tokensNum,
      },
    };

    const success = await onSubmit({
      slug: trimmedSlug,
      display_name: trimmedName,
      spec: fullSpec,
    });

    if (success) {
      setName("");
      setSlug("");
      setInstructions("");
      setModelRef("");
      setMode("fixed_plan");
      setMaxSteps(10);
      setMaxWallTime(180);
      setMaxTokens(16000);
      setValidationErrors({});
      setKnowledgeRefs([]);
    }
  };

  return (
    <Modal
      isOpen={isOpen}
      onClose={handleSafeClose}
      title="Tạo bản nháp Agent"
      description="Bản nháp chưa được xuất bản. Sau khi tạo, mở Chỉnh sửa để kiểm tra cấu hình và các phụ thuộc."
      maxWidth="560px"
      footer={
        <>
          <Button
            variant="secondary"
            size="md"
            type="button"
            onClick={handleSafeClose}
            disabled={isSubmitting}
          >
            Hủy
          </Button>
          <Button
            variant="primary"
            size="md"
            type="submit"
            form="create-agent-form"
            isLoading={isSubmitting}
          >
            Tạo bản nháp
          </Button>
        </>
      }
    >
      <form id="create-agent-form" onSubmit={handleSubmit} className="modal-form-vertical" style={{ display: "flex", flexDirection: "column", gap: "16px" }}>
        <fieldset disabled={isSubmitting} className="rounded-md border border-[var(--border-strong)] p-3">
          <legend>Knowledge Bases</legend>
          <p>Chọn tối đa 5 kho có quyền đọc để Agent trả lời từ tài liệu đã xuất bản.</p>
          {baseStatus === "loading" && <p role="status">Đang tải kho tài liệu…</p>}
          {baseStatus === "error" && <p role="alert">Chưa tải được kho tài liệu. Đóng và mở lại biểu mẫu để thử lại.</p>}
          {baseStatus === "ready" && bases.length === 0 && <p>Chưa có kho tài liệu có quyền đọc.</p>}
          {bases.map((base) => <label key={base.id} className="flex items-center gap-2 py-1">
            <input type="checkbox" checked={knowledgeRefs.includes(base.id)}
              disabled={!knowledgeRefs.includes(base.id) && knowledgeRefs.length >= 5}
              onChange={(event) => setKnowledgeRefs((previous) => event.target.checked
                ? [...previous, base.id] : previous.filter((id) => id !== base.id))} />
            {base.name}
          </label>)}
          {baseCursor && <Button type="button" variant="secondary" disabled={baseStatus === "loading"}
            onClick={() => void loadMoreBases()}>Xem thêm kho</Button>}
        </fieldset>
        <Input
          id="new-agent-name"
          label="Tên Agent *"
          placeholder="Ví dụ: Trợ lý Soạn thảo Báo giá"
          value={name}
          onChange={(e) => handleNameChange(e.target.value)}
          errorText={validationErrors.name}
          required
          autoFocus
        />

        <Input
          id="new-agent-slug"
          label="Slug *"
          placeholder="tro-ly-soan-thao-bao-gia"
          value={slug}
          onChange={(e) => handleSlugChange(e.target.value)}
          helperText="Tự điền từ tên Agent. Có thể sửa trước khi tạo; dùng chữ thường không dấu, số, gạch ngang hoặc gạch dưới. Slug không đổi sau khi tạo."
          errorText={validationErrors.slug}
          required
        />

        <div className="form-field-group" style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
          <label htmlFor="agent-instructions" className="form-field-label">
            Hướng dẫn cho Agent *
          </label>
          <textarea
            id="agent-instructions"
            rows={4}
            placeholder="Nhập chỉ lệnh hoạt động, mục tiêu và ranh giới an toàn cho tác tử..."
            value={instructions}
            onChange={(e) => {
              setInstructions(e.target.value);
              onClearError();
              if (validationErrors.instructions) {
                setValidationErrors((prev) => {
                  const next = { ...prev };
                  delete next.instructions;
                  return next;
                });
              }
            }}
            required
            aria-required="true"
            aria-invalid={Boolean(validationErrors.instructions)}
            aria-describedby={validationErrors.instructions ? "agent-instructions-error" : undefined}
            className="form-textarea-control"
            style={{ width: "100%", padding: "10px 12px", border: "1px solid var(--border-strong)", borderRadius: "var(--radius-sm)", font: "inherit", resize: "vertical" }}
          />
          {validationErrors.instructions && (
            <span id="agent-instructions-error" className="form-field-error" role="alert">
              {validationErrors.instructions}
            </span>
          )}
        </div>

        <Input
          id="new-model-ref"
          label="Model Config UUID *"
          placeholder="Nhập UUID của cấu hình mô hình"
          value={modelRef}
          onChange={(e) => {
            setModelRef(e.target.value);
            onClearError();
            if (validationErrors.modelRef) {
              setValidationErrors((prev) => {
                const next = { ...prev };
                delete next.modelRef;
                return next;
              });
            }
          }}
          helperText="Nhập UUID do người quản trị mô hình cung cấp. Studio chưa có bộ chọn Model Config. Có thể lưu bản nháp với tham chiếu chưa phân giải; trước khi xuất bản, cấu hình phải hợp lệ và đang hoạt động trong Workspace này."
          errorText={validationErrors.modelRef}
          required
        />

        <div className="form-row-2col" style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(180px, 100%), 1fr))", gap: "16px" }}>
          <div className="form-field-group" style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
            <label htmlFor="agent-mode" className="form-field-label">
              Chế độ thực thi
            </label>
            <select
              id="agent-mode"
              value={mode}
              onChange={(e) => setMode(e.target.value as ExecutionMode)}
              className="form-select-control"
              style={{ width: "100%", minHeight: "34px", border: "1px solid var(--border-strong)", borderRadius: "var(--radius-sm)", background: "var(--bg-surface)", color: "var(--text-primary)", padding: "6px 10px" }}
            >
              <option value="fixed_plan">fixed_plan (Đang hỗ trợ)</option>
              <option value="planner_based" disabled>
                planner_based (Chưa sẵn sàng)
              </option>
              <option value="react" disabled>
                react (Chưa sẵn sàng)
              </option>
            </select>
          </div>

          <div className="form-field-group" style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
            <Input
              id="new-max-steps"
              label="Số bước tối đa *"
              type="number"
              min={1}
              max={50}
              value={maxSteps}
              onChange={(e) => {
                setMaxSteps(e.target.value);
                if (validationErrors.maxSteps) {
                  setValidationErrors((prev) => {
                    const next = { ...prev };
                    delete next.maxSteps;
                    return next;
                  });
                }
              }}
              errorText={validationErrors.maxSteps}
              required
            />
          </div>
        </div>

        <div className="form-row-2col" style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(min(180px, 100%), 1fr))", gap: "16px" }}>
          <div className="form-field-group" style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
            <Input
              id="new-max-walltime"
              label="Thời gian tối đa (giây) *"
              type="number"
              min={10}
              max={600}
              step={10}
              value={maxWallTime}
              onChange={(e) => {
                setMaxWallTime(e.target.value);
                if (validationErrors.maxWallTime) {
                  setValidationErrors((prev) => {
                    const next = { ...prev };
                    delete next.maxWallTime;
                    return next;
                  });
                }
              }}
              errorText={validationErrors.maxWallTime}
              required
            />
          </div>

          <div className="form-field-group" style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
            <Input
              id="new-max-tokens"
              label="Giới hạn token *"
              type="number"
              min={1000}
              max={128000}
              step={1000}
              value={maxTokens}
              onChange={(e) => {
                setMaxTokens(e.target.value);
                if (validationErrors.maxTokens) {
                  setValidationErrors((prev) => {
                    const next = { ...prev };
                    delete next.maxTokens;
                    return next;
                  });
                }
              }}
              helperText="Token là đơn vị mô hình dùng để tính độ dài văn bản, không phải số ký tự."
              errorText={validationErrors.maxTokens}
              required
            />
          </div>
        </div>

        {errorMessage && (
          <div className="form-error-banner" role="alert" aria-live="assertive">
            <span aria-hidden="true">✕</span> {errorMessage}
          </div>
        )}
      </form>
    </Modal>
  );
}
