"""State definitions and stable identifier generators for the LangGraph execution engine."""

from __future__ import annotations

import uuid
from typing import Any, Final, TypedDict
from uuid import UUID

from agent_runtime.persistence.checkpoint_crypto import GRAPH_VERSION

NAMESPACE_STEP_KEY: Final[UUID] = uuid.UUID(
    "6ba7b810-9dad-11d1-80b4-00c04fd430c8"
)  # standard DNS namespace or UUIDv5 namespace


def build_model_request_id(run_id: str, step_key: str = "generate_answer") -> UUID:
    """Generate deterministic, stable UUIDv5 request_id from run_id, graph_version, and step_key (DEC-07 D7-08).

    Must NOT contain claim attempt, fence token, checkpoint ID, or volatile timestamps.
    """
    name = f"{UUID(run_id)}:{GRAPH_VERSION}:{step_key}"
    return uuid.uuid5(UUID(run_id), name)


class ContextBinding(TypedDict):
    policy_revision: str
    profile_ref: str
    profile_revision: str
    renderer_revision: str
    evidence_ref: str


class AgentRunState(TypedDict, total=False):
    """Execution state for single-turn fixed_plan execution in LangGraph.

    Restricted strictly to identifiers, typed inputs, specs, prompts, and outputs.
    Secrets, session tokens, SDK client handles, and raw credentials are NEVER placed here.
    """

    # Identifiers & Provenance
    tenant_id: str
    workspace_id: str
    run_id: str
    job_id: str
    agent_version_id: str
    graph_revision: str
    context_binding: ContextBinding
    context_compaction_v1: dict[str, object]
    knowledge_context: dict[str, object]
    step_key: str

    # Spec & Inputs
    spec: dict[str, Any]
    inputs: dict[str, Any]

    # Model Configuration
    model_config_id: str
    requested_provider: str
    requested_model: str
    settings: dict[str, Any]

    # Prepared Prompts
    system_prompt: str
    user_message: str

    # Execution Outcomes
    generation_output: dict[str, Any] | None
    finalization_intent: dict[str, Any] | None

    # Status & Error Handling
    status: str  # "pending", "running", "completed", "failed"
    error_code: str | None
    error_message: str | None
