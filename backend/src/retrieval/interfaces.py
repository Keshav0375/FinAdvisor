"""Frozen contracts between the retrieval modules (E1-T5 to E1-T10)."""

from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class EmbedUnavailable(Exception):
    """The embedding provider failed for good; retrieval degrades to FTS only."""


class Embedder(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class Passage(BaseModel):
    """One retrieved child chunk; `text` is the text of its parent chunk."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    chunk_id: UUID
    doc_version: UUID
    section_path: str
    text: str
    rrf: float
    rerank_score: float | None = None
    parent_id: UUID | None
    retrieval_degraded: bool = False


class RetrievalResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    passages: list[Passage]
    degraded: bool
    embed_gen: int | None = None
    top_similarity: float | None = None  # 1 - smallest cosine distance of the dense leg
