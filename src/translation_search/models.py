import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StringConstraints, field_validator

Query = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: Query
    need_content: StrictBool = False
    span_id: int | None = Field(None, ge=0)

    @field_validator("query")
    @classmethod
    def no_operators(cls, value: str) -> str:
        if re.search(r"(?i)(?:^|\s)-?(?:site|lang|ori_question|after|before):", value):
            raise ValueError("Use natural language with source context, without search operators")
        return value


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    queries: list[SearchRequest] = Field(min_length=1, max_length=256)


class SearchResponse(BaseModel):
    results: list[dict]
    filtered_count: int
    meta: dict


class BatchResponse(BaseModel):
    results_by_span: list[dict]
