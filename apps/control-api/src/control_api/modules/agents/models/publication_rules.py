"""Pure decisions over dependency facts already resolved under publication locks."""

from control_api.modules.agents.models.errors import AgentValidationError

SUPPORTED_PUBLICATION_TOOL_KINDS = frozenset({"builtin", "http"})


def require_supported_publication_tool(kind: str) -> None:
    """Keep publish and promotion on the same existing capability boundary."""
    if kind not in SUPPORTED_PUBLICATION_TOOL_KINDS:
        raise AgentValidationError(
            "MCP tools are not supported"
            if kind == "mcp"
            else f"Tool kind '{kind}' is not supported",
            code="unsupported_capability",
        )
