"""Linear 3-node LangGraph execution graph for single-turn fixed_plan agents (DEC-07 D7-08).

START -> prepare_context -> generate_answer -> finalize_result -> END
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from agent_runtime.engines.langgraph.context import (
    ExecutionCapabilityError,
    compose_prompts,
    validate_fixed_plan_spec,
    validate_inputs,
)
from agent_runtime.engines.langgraph.state import (
    AgentRunState,
    build_model_request_id,
)
from agent_runtime.llm.errors import ModelContextTooLargeError, ModelOutcomeUnknownError
from agent_runtime.persistence.execution_repository import LostLeaseError

logger = logging.getLogger(__name__)

ModelCaller = Callable[[AgentRunState, UUID], Awaitable[dict[str, Any]]]
ResultStager = Callable[[AgentRunState], Awaitable[dict[str, Any]]]


class GenerationNode(Protocol):
    async def __call__(self, state: AgentRunState) -> dict[str, Any]: ...


async def prepare_context_node(
    state: AgentRunState, *, knowledge_enabled: bool = False
) -> dict[str, Any]:
    """Node 1: Validate input, verify fixed_plan spec, and compose prompts (DEC-07 D7-01)."""
    spec = state.get("spec", {})
    inputs = state.get("inputs", {})

    try:
        validate_fixed_plan_spec(spec, knowledge_enabled=knowledge_enabled)
        validate_inputs(inputs)
        system_prompt, user_message = compose_prompts(spec, inputs)
    except ExecutionCapabilityError as exc:
        logger.warning("Context preparation failed with code %s: %s", exc.error_code, exc.message)
        return {
            "status": "failed",
            "error_code": exc.error_code,
            "error_message": exc.message,
        }

    return {
        "status": "running",
        "system_prompt": system_prompt,
        "user_message": user_message,
        "step_key": "generate_answer",
    }


def create_generate_answer_node(
    model_caller: ModelCaller | None = None,
) -> GenerationNode:
    """Factory creating Node 2: generate answer through model gateway or fixture."""

    async def generate_answer_node(state: AgentRunState) -> dict[str, Any]:
        if state.get("status") == "failed":
            return {}

        run_id = state.get("run_id", "")
        step_key = state.get("step_key", "generate_answer")
        request_id = build_model_request_id(run_id, step_key=step_key)

        if model_caller is None:
            return {
                "status": "failed",
                "error_code": "execution_backend_unavailable",
                "error_message": "Model caller is unavailable",
            }

        try:
            call_res = await model_caller(state, request_id)
        except LostLeaseError:
            # The executor owns this disposition; a stale worker cannot turn it
            # into a terminal model error or finalize the run.
            raise
        except ModelOutcomeUnknownError:
            return {
                "status": "failed",
                "error_code": "model_outcome_unknown",
                "error_message": "Model outcome requires reconciliation",
            }
        except ModelContextTooLargeError:
            return {
                "status": "failed",
                "error_code": "context_budget_exceeded",
                "error_message": "Mandatory context exceeds the verified run or model token budget",
            }
        except ExecutionCapabilityError as exc:
            return {"status": "failed", "error_code": exc.error_code, "error_message": exc.message}
        except Exception:  # noqa: BLE001 - do not serialize provider errors into state
            logger.warning("Model generation failed during node execution")
            return {
                "status": "failed",
                "error_code": "execution_backend_unavailable",
                "error_message": "Model generation failed",
            }

        if call_res.get("error_code"):
            return {
                "status": "failed",
                "error_code": "execution_backend_unavailable",
                "error_message": "Model call rejected",
            }

        # Check for unsupported tool calls or truncation
        if call_res.get("tool_calls"):
            return {
                "status": "failed",
                "error_code": "model_tool_call_unsupported",
                "error_message": "Model generated tool calls which are unsupported in slice 07",
            }

        if call_res.get("finish_reason") == "length":
            return {
                "status": "failed",
                "error_code": "model_output_truncated",
                "error_message": "Model output truncated due to length limits",
            }

        if call_res.get("finish_reason") not in ("stop", "refusal"):
            return {
                "status": "failed",
                "error_code": "model_response_invalid",
                "error_message": "Model completion is invalid",
            }

        return {
            "generation_output": call_res,
            "status": "running",
        }

    return generate_answer_node


async def finalize_result_node(
    state: AgentRunState, stager: ResultStager | None = None
) -> dict[str, Any]:
    """Node 3: Stage/readback output and produce finalization intent (DEC-07 D7-08).

    MANDATORY BOUNDARY:
    Node finalize_result only stages and returns finalization intent.
    It does NOT commit terminal state to the database!
    The checkpointer commits the checkpoint for END while the lease is active;
    the executor closes the terminal state AFTER ainvoke completes.
    """
    if state.get("status") == "failed":
        return {
            "finalization_intent": {
                "success": False,
                "error_code": state.get("error_code", "execution_failed"),
                "error_message": state.get("error_message", "Execution failed"),
            },
            "status": "failed",
        }

    if stager is None:
        return {
            "status": "failed",
            "error_code": "execution_backend_unavailable",
            "error_message": "Result staging is unavailable",
        }
    finalization_intent = await stager(state)

    return {
        "finalization_intent": finalization_intent,
        "status": "completed",
    }


def build_execution_graph(
    model_caller: ModelCaller | None = None,
    result_stager: ResultStager | None = None,
    context_preparer: ResultStager | None = None,
) -> StateGraph[AgentRunState, None, AgentRunState, AgentRunState]:
    """Build linear 3-node StateGraph topology for fixed_plan execution."""
    builder: StateGraph[AgentRunState, None, AgentRunState, AgentRunState] = StateGraph(
        AgentRunState
    )

    builder.add_node("prepare_context", context_preparer or prepare_context_node)
    builder.add_node("generate_answer", create_generate_answer_node(model_caller))

    async def finalize(state: AgentRunState) -> dict[str, Any]:
        return await finalize_result_node(state, result_stager)

    builder.add_node("finalize_result", finalize)

    builder.add_edge(START, "prepare_context")
    builder.add_edge("prepare_context", "generate_answer")
    builder.add_edge("generate_answer", "finalize_result")
    builder.add_edge("finalize_result", END)

    return builder


def compile_execution_graph(
    checkpointer: BaseCheckpointSaver[Any],
    model_caller: ModelCaller | None = None,
    result_stager: ResultStager | None = None,
    context_preparer: ResultStager | None = None,
) -> CompiledStateGraph[AgentRunState, None, AgentRunState, AgentRunState]:
    """Compile execution graph with durability=sync and attached checkpointer."""
    builder = build_execution_graph(model_caller, result_stager, context_preparer)
    return builder.compile(checkpointer=checkpointer)
