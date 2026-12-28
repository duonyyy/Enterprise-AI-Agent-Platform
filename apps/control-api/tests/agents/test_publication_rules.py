"""Shared decisions retain the existing publication capability/error contract."""

import pytest
from control_api.modules.agents.models.errors import AgentValidationError
from control_api.modules.agents.models.publication_rules import require_supported_publication_tool


@pytest.mark.parametrize("kind", ["builtin", "http"])
def test_existing_publication_tool_kinds_remain_supported(kind: str) -> None:
    require_supported_publication_tool(kind)


@pytest.mark.parametrize("kind", ["mcp", "unknown", "HTTP", ""])
def test_unsupported_publication_tool_kinds_keep_error_contract(kind: str) -> None:
    with pytest.raises(AgentValidationError) as error:
        require_supported_publication_tool(kind)
    assert error.value.code == "unsupported_capability"
    assert str(error.value) == (
        "MCP tools are not supported" if kind == "mcp" else f"Tool kind '{kind}' is not supported"
    )
