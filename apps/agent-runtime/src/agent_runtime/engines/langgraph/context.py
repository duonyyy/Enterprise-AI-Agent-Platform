"""Context preparation, single-turn validation, and token budget enforcement (DEC-07 D7-01)."""

from __future__ import annotations

from typing import Any, Final

from agent_contracts.manifest import canonicalize_json
from agent_contracts.model_contracts import ModelProfile

from agent_runtime.llm.ports import TokenProfilePort

MAX_INPUT_BYTES: Final[int] = 65536  # 64 KiB


class ExecutionCapabilityError(Exception):
    """Base error for execution capability and validation failures."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message


class UnsupportedCapabilityError(ExecutionCapabilityError):
    """Raised when an agent version requires capabilities not supported in this slice."""


class InvalidExecutionInputError(ExecutionCapabilityError):
    """Raised when inputs are malformed, empty, or exceed 64KiB."""


class ContextBudgetExceededError(ExecutionCapabilityError):
    """Raised when mandatory context exceeds model or run token budget."""


def validate_fixed_plan_spec(spec: dict[str, Any], *, knowledge_enabled: bool = False) -> None:
    """Validate that agent specification conforms strictly to the fixed_plan slice (DEC-07 D7-01).

    Rejects tools, skills, knowledge, workflows, approvals, and attachments.
    """
    if not isinstance(spec, dict):
        raise UnsupportedCapabilityError(
            "execution_capability_unsupported", "Agent spec must be a dictionary"
        )

    mode = spec.get("mode", "fixed_plan")
    if mode != "fixed_plan":
        raise UnsupportedCapabilityError(
            "execution_capability_unsupported",
            f"Execution mode '{mode}' is not supported in slice 07 (only 'fixed_plan' is enabled)",
        )

    # Check dependencies - all must be empty in slice 07
    if spec.get("toolRefs") or spec.get("tools"):
        raise UnsupportedCapabilityError(
            "execution_capability_unsupported",
            "Tool dependencies are not supported in execution slice 07",
        )
    if spec.get("skillRefs") or spec.get("skills"):
        raise UnsupportedCapabilityError(
            "execution_capability_unsupported",
            "Skill dependencies are not supported in execution slice 07",
        )
    if spec.get("knowledge_bases") or (spec.get("knowledgeRefs") and not knowledge_enabled):
        raise UnsupportedCapabilityError(
            "execution_capability_unsupported",
            "Knowledge retrieval dependencies are not supported in execution slice 07",
        )
    if spec.get("workflowRef") or spec.get("workflow_id"):
        raise UnsupportedCapabilityError(
            "execution_capability_unsupported",
            "Workflow references are not supported in execution slice 07",
        )
    if spec.get("approvalPolicyRef") or spec.get("approval_policy"):
        raise UnsupportedCapabilityError(
            "execution_capability_unsupported",
            "Approval policies are not supported in execution slice 07",
        )
    if spec.get("attachments"):
        raise UnsupportedCapabilityError(
            "execution_capability_unsupported",
            "Attachments are not supported in execution slice 07",
        )


def validate_inputs(inputs: dict[str, Any]) -> bytes:
    """Validate that inputs are non-empty valid JSON <= 64KiB (DEC-07 D7-01)."""
    if not isinstance(inputs, dict) or not inputs:
        raise InvalidExecutionInputError(
            "invalid_execution_input",
            "Run inputs must be a non-empty dictionary",
        )

    try:
        canonical_bytes = canonicalize_json(inputs)
    except Exception as exc:
        raise InvalidExecutionInputError(
            "invalid_execution_input",
            f"Run inputs must be canonical JSON: {exc}",
        ) from exc

    if len(canonical_bytes) > MAX_INPUT_BYTES:
        raise InvalidExecutionInputError(
            "invalid_execution_input",
            f"Run inputs size ({len(canonical_bytes)} bytes) exceeds maximum of {MAX_INPUT_BYTES} bytes (64KiB)",
        )

    return canonical_bytes


def compose_prompts(
    spec: dict[str, Any],
    inputs: dict[str, Any],
    *,
    max_context_tokens: int | None = None,
    token_profiler: TokenProfilePort | None = None,
    model_profile: ModelProfile | None = None,
) -> tuple[str, str]:
    """Compose system prompt and single-turn user prompt.

    Enforces mandatory context limits without truncating instructions.
    """
    persona = spec.get("persona", {})
    if isinstance(persona, dict):
        system_prompt = persona.get("instructions") or persona.get("system_prompt")
    elif isinstance(persona, str) and persona.strip():
        system_prompt = persona.strip()
    else:
        system_prompt = None

    if not isinstance(system_prompt, str) or not system_prompt.strip():
        raise InvalidExecutionInputError(
            "invalid_execution_input", "Published agent instructions are required"
        )

    user_payload_text = canonicalize_json(inputs).decode("utf-8")
    user_message = f"User input data:\n{user_payload_text}"

    # Composition does not admit a model call. Gateway05 performs authoritative
    # profile admission over the rendered request and the run's total budget.
    # Any caller asking for an earlier hard check must supply a verified profiler.
    if max_context_tokens is not None:
        if token_profiler is None or model_profile is None:
            raise ContextBudgetExceededError(
                "context_budget_exceeded", "Verified model profile required for context admission"
            )
        measurement = token_profiler.measure(
            model_profile,
            canonicalize_json(
                {
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_message},
                    ]
                }
            ).decode("utf-8"),
        )
        if measurement.basis == "unknown" or measurement.input_tokens > max_context_tokens:
            raise ContextBudgetExceededError(
                "context_budget_exceeded", "Mandatory context cannot fit the verified token budget"
            )

    return system_prompt, user_message
