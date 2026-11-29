from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class CreateJobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["compare_teams", "predict_outcome"]
    match_id: Annotated[int, Field(strict=True, gt=0)]