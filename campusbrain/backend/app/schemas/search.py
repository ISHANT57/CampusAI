from typing import Literal

from pydantic import BaseModel, Field


# P1-12: both were unbounded. top_k drives Qdrant and Postgres result sizes
# and the response body; query is embedded (a paid call) and audit-logged.
# The agent sends query <= 500 chars and top_k <= 20, well inside these.
MAX_SEARCH_QUERY_CHARS = 2000
MAX_SEARCH_TOP_K = 50


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=MAX_SEARCH_QUERY_CHARS)
    top_k: int = Field(default=5, ge=1, le=MAX_SEARCH_TOP_K)
    mode: Literal["semantic", "keyword", "hybrid"] = "hybrid"


class SearchHit(BaseModel):
    score: float
    chunk_id: int
    document_id: int
    page_number: int
    text: str


class SearchResponse(BaseModel):
    hits: list[SearchHit]
