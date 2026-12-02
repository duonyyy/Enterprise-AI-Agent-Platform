"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  defaultApiClient,
  ApiClientError,
  type AgentDraftMetadata,
} from "@enterprise/api-client";
import { AgentRequestScope } from "../../lib/agent-draft-state";
import type {
  AgentListViewState as ViewState,
  AgentWorkflowContext,
} from "./types";

export function useAgentList({
  workspaceId,
  actorId,
  router,
  requestScope,
  showToast,
}: AgentWorkflowContext & {
  actorId: string;
  router: { replace(href: string): void };
}) {
  const listScope = useRef(new AgentRequestScope());

  const [agents, setAgents] = useState<AgentDraftMetadata[]>([]);

  const [viewState, setViewState] = useState<ViewState>("loading");

  const [errorMessage, setErrorMessage] = useState<string>("");

  const [errorStatus, setErrorStatus] = useState<number | undefined>(undefined);

  const [requestId, setRequestId] = useState<string | undefined>(undefined);

  const [searchQuery, setSearchQuery] = useState("");

  const [statusFilter, setStatusFilter] = useState("ALL");

  const [isRefreshing, setIsRefreshing] = useState(false);

  const [currentPage, setCurrentPage] = useState(1);

  const [nextCursor, setNextCursor] = useState<string | null>(null);

  const [isLoadingMore, setIsLoadingMore] = useState(false);

  const itemsPerPage = 8;

  const fetchAgents = useCallback(async () => {
    if (!workspaceId || !actorId) return;
    listScope.current.reset();
    const request = listScope.current.capture();
    const workspace = requestScope.current.capture();

    setIsRefreshing(true);
    setViewState("loading");
    setErrorMessage("");
    setErrorStatus(undefined);
    setRequestId(undefined);

    try {
      const page = await defaultApiClient.listAgents(workspaceId, {
        signal: request.signal,
      });
      if (!workspace.isCurrent() || !request.isCurrent()) return;

      const items = page.items || [];
      setAgents(items);
      setNextCursor(page.next_cursor);
      setCurrentPage(1);
      setViewState(items.length === 0 ? "empty" : "ready");
    } catch (err: unknown) {
      if (!workspace.isCurrent() || !request.isCurrent()) return;

      if (err instanceof ApiClientError) {
        if (err.isUnauthorized) {
          router.replace(
            `/login?error=session_expired&return_to=${encodeURIComponent(
              window.location.pathname,
            )}`,
          );
          return;
        }
        if (err.isForbidden) {
          setViewState("forbidden");
          return;
        }
        setErrorStatus(err.status);
        setRequestId(err.requestId);
        setErrorMessage(
          typeof err.body === "object" &&
            err.body !== null &&
            "detail" in err.body
            ? (err.body as { detail: { message?: string } }).detail?.message ||
                err.message
            : err.message,
        );
      } else {
        setErrorMessage(
          err instanceof Error
            ? err.message
            : "Không thể kết nối tới máy chủ Control Plane.",
        );
      }
      setAgents([]);
      setViewState("error");
    } finally {
      if (workspace.isCurrent() && request.isCurrent()) {
        setIsRefreshing(false);
      }
    }
  }, [workspaceId, actorId, router, requestScope]);

  const handleLoadMoreAgents = async () => {
    if (!nextCursor || isLoadingMore) return;
    const request = listScope.current.capture();
    const workspace = requestScope.current.capture();
    setIsLoadingMore(true);

    try {
      const page = await defaultApiClient.listAgents(workspaceId, {
        cursor: nextCursor,
        signal: request.signal,
      });
      if (!workspace.isCurrent() || !request.isCurrent()) return;

      setAgents((previous) => {
        const known = new Set(previous.map((a) => a.agent_id));
        return [
          ...previous,
          ...page.items.filter((a) => !known.has(a.agent_id)),
        ];
      });
      setNextCursor(page.next_cursor);
    } catch {
      if (workspace.isCurrent() && request.isCurrent()) {
        showToast("Không thể tải thêm tác tử. Hãy thử lại.", "error");
      }
    } finally {
      if (workspace.isCurrent() && request.isCurrent()) {
        setIsLoadingMore(false);
      }
    }
  };

  const filteredAgents = useMemo(() => {
    return agents.filter((item) => {
      const query = searchQuery.trim().toLowerCase();
      const matchQuery =
        !query ||
        item.display_name.toLowerCase().includes(query) ||
        item.slug.toLowerCase().includes(query);

      const matchStatus =
        statusFilter === "ALL" ||
        (statusFilter === "DRAFT" && !item.archived_at) ||
        (statusFilter === "ARCHIVED" && Boolean(item.archived_at));

      return matchQuery && matchStatus;
    });
  }, [agents, searchQuery, statusFilter]);

  const totalPages = Math.max(
    1,
    Math.ceil(filteredAgents.length / itemsPerPage),
  );

  useEffect(() => {
    setCurrentPage(1);
  }, [searchQuery, statusFilter]);

  useEffect(() => {
    if (currentPage > totalPages) {
      setCurrentPage(totalPages);
    }
  }, [currentPage, totalPages]);

  const handleResetFilters = () => {
    setSearchQuery("");
    setStatusFilter("ALL");
  };

  const resetListState = useCallback(() => {
    setAgents([]);
    setViewState("loading");
    setIsRefreshing(false);
    setErrorMessage("");
    setErrorStatus(undefined);
    setRequestId(undefined);
    setSearchQuery("");
    setStatusFilter("ALL");
    setCurrentPage(1);
    setNextCursor(null);
    setIsLoadingMore(false);
  }, []);

  return {
    resetListState,
    listScope,
    agents,
    setAgents,
    viewState,
    setViewState,
    errorMessage,
    errorStatus,
    requestId,
    searchQuery,
    setSearchQuery,
    statusFilter,
    setStatusFilter,
    isRefreshing,
    currentPage,
    setCurrentPage,
    nextCursor,
    isLoadingMore,
    itemsPerPage,
    fetchAgents,
    handleLoadMoreAgents,
    filteredAgents,
    totalPages,
    handleResetFilters,
  };
}
