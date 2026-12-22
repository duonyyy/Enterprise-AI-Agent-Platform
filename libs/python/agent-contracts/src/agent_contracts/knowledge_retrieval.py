"""Standalone user query. No client authority, URLs, model routes or allowlists."""

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(min_length=1, max_length=8192)
    top_k: int = Field(default=5, ge=1, le=20)

    @field_validator("query")
    @classmethod
    def bounded(cls, value: str) -> str:
        if not value.strip() or len(value.encode("utf8")) > 8192:
            raise ValueError("invalid_query")
        return value
