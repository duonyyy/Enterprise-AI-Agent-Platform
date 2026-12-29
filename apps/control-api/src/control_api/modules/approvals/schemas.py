from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class DecisionInputDTO(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    decision: Literal["APPROVED", "REJECTED"]
    expected_action_hash: Annotated[str, Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")]
    expected_revision: Annotated[int, Field(ge=1, le=2147483647)]
