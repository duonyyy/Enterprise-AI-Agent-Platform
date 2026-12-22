"""CloudEvents wire contract for the Knowledge publication pilot."""

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict

from .knowledge_indexing import DocumentPublishedEvent


class KnowledgePublicationCloudEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    specversion: Literal["1.0"]
    id: UUID
    source: Literal["/enterprise/control-api/knowledge"]
    type: Literal["knowledge.document.published.v1"]
    datacontenttype: Literal["application/json"] = "application/json"
    time: AwareDatetime
    data: DocumentPublishedEvent
