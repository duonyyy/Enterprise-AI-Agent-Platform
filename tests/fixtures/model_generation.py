"""A default generation request for adapter contract fixtures."""

from uuid import uuid4

from agent_contracts.model_contracts import ModelGenerationRequest, ModelMessage


def make_generation_request(**kwargs) -> ModelGenerationRequest:
    defaults = {
        "request_id": uuid4(),
        "tenant_id": uuid4(),
        "workspace_id": uuid4(),
        "model_config_id": uuid4(),
        "requested_provider": "openai",
        "requested_model": "gpt-4o",
        "messages": [ModelMessage(role="user", content="Hello, world!")],
    }
    defaults.update(kwargs)
    return ModelGenerationRequest(**defaults)
