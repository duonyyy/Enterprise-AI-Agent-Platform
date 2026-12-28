"""Pure Agent spec payloads for integration tests with independent dependency seeds."""

from __future__ import annotations

from typing import Any


def make_agent_spec(
    name: str,
    deps: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schemaVersion": "1.0",
        "kind": "Agent",
        "metadata": {
            "name": name,
            "displayName": "Enterprise Agent",
            "description": "Assistant for enterprise workflows",
        },
        "mode": "fixed_plan",
        "modelRef": str(deps["model_id"]),
        "persona": {
            "role": "Assistant",
            "instructions": "Helpful enterprise assistant.",
        },
        "toolRefs": [str(deps["tool_version_id"])],
        "skillRefs": [
            {
                "skillId": str(deps["skill_id"]),
                "skillVersionId": str(deps["skill_version_id"]),
            }
        ],
        "knowledgeRefs": [str(deps["kb_id"])],
        "limits": {
            "maxSteps": 10,
            "maxWallTimeSeconds": 300,
            "maxTotalTokens": 50000,
        },
    }
