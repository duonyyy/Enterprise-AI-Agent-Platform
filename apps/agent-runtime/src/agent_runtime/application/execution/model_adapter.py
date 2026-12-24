"""Bind a run's trusted identity to the existing Model05 gateway."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, TypedDict
from uuid import UUID

from agent_contracts.execution_validation import validate_execution_payload
from agent_contracts.model_contracts import ModelGenerationRequest, ModelMessage
from platform_common.execution import LeaseIdentity
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_runtime.auth import RuntimePrincipal
from agent_runtime.engines.langgraph.graph import ModelCaller
from agent_runtime.engines.langgraph.state import AgentRunState
from agent_runtime.llm.gateway import ModelGateway


class _ContextOptions(TypedDict, total=False):
    context_check: Callable[[], Awaitable[None]]


def bind_model_gateway(
    gateway: ModelGateway,
    session_factory: async_sessionmaker[AsyncSession],
    principal: RuntimePrincipal,
    lease: LeaseIdentity,
    *,
    context_check: Callable[[AgentRunState], Awaitable[None]] | None = None,
) -> ModelCaller:
    """Use Gateway05 authority, token admission and accounting for one generation."""

    async def call(state: AgentRunState, request_id: UUID) -> dict[str, Any]:
        validate_execution_payload("execution-state", state)
        if (state.get("tenant_id"), state.get("workspace_id"), state.get("run_id")) != (
            lease.tenant_id,
            lease.workspace_id,
            lease.run_id,
        ) or (principal.tenant_id, principal.workspace_id) != (lease.tenant_id, lease.workspace_id):
            raise ValueError("Model request scope mismatch")
        if lease.run_id is None:
            raise ValueError("Run identity required")
        limits = state.get("spec", {}).get("limits", {})
        max_steps = limits.get("maxSteps", 10)
        total_token_limit = limits.get("maxTotalTokens", 16000)
        if type(max_steps) is not int or max_steps < 1:
            raise ValueError("Published step budget is invalid")
        if type(total_token_limit) is not int or total_token_limit < 1:
            raise ValueError("Published token budget is invalid")
        request = ModelGenerationRequest(
            request_id=request_id,
            tenant_id=UUID(lease.tenant_id),
            workspace_id=UUID(lease.workspace_id),
            model_config_id=UUID(state["model_config_id"]),
            requested_provider=state["requested_provider"],
            requested_model=state["requested_model"],
            settings=state["settings"],
            messages=[
                ModelMessage(role="system", content=state["system_prompt"]),
                ModelMessage(role="user", content=state["user_message"]),
            ],
        )
        async with session_factory() as session:

            async def check() -> None:
                if context_check is not None:
                    await context_check(state)

            context_options: _ContextOptions = (
                {"context_check": check} if context_check is not None else {}
            )
            response = await gateway.generate(
                session,
                request,
                principal=principal,
                run_id=UUID(lease.run_id),
                job_id=UUID(lease.job_id),
                total_token_limit=total_token_limit,
                lease=lease,
                **context_options,
            )
        if response.request_id != request_id or response.returned_model != request.requested_model:
            raise ValueError("Model response identity mismatch")
        if response.message.tool_calls:
            return {"tool_calls": True, "finish_reason": response.finish_reason}
        outcome = "refusal" if response.finish_reason == "refusal" else "answer"
        text_value = response.message.refusal if outcome == "refusal" else response.message.content
        return {
            "outcome": outcome,
            "text": text_value,
            "finish_reason": response.finish_reason,
            "usage": response.usage.model_dump(mode="json"),
        }

    return call
