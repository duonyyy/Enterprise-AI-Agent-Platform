"""Typed result boundary. Operational metadata confers no content authority."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from agent_contracts.document_qa import KnowledgeSourceDTO
from pydantic import BaseModel, ConfigDict, Field


class ResultOutputDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4194304)


class EvidenceResultOutputDTO(ResultOutputDTO):
    sources: list[KnowledgeSourceDTO] = Field(min_length=1, max_length=5)


class RunResultResponseDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str
    status: Literal["succeeded"] = "succeeded"
    outcome: Literal["answer", "refusal"]
    output: ResultOutputDTO | EvidenceResultOutputDTO
    finished_at: datetime


class RunResultError(RuntimeError):
    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


@dataclass(frozen=True, slots=True)
class ResultPointer:
    ref: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class VerifiedFinalization:
    output: ResultPointer
    checkpoint_id: str
    reservation_id: str
    model_attempt_id: str
    response_ref: str
    response_sha256: str
    agent_version_id: str
    model_config_id: str
    requested_provider: str
    requested_model: str


@dataclass(frozen=True, slots=True)
class VerifiedToolFinalization:
    output: ResultPointer
    checkpoint_id: str
    operation_id: str
    receipt_sha256: str
    receipt_ref: str
    receipt_size_bytes: int
    grant_id: str
    tool_version_id: str
    request_hash: str
    approval_id: str | None
    parent_id: str | None
