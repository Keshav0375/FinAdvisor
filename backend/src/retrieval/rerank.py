"""Rerank the RRF candidates and keep the best (arch 12.2 stage 7, 12.12).

When the reranker fails, the RRF order is kept and the result is marked degraded.
"""

from __future__ import annotations

import structlog
from pydantic import BaseModel, ConfigDict

from src.config import Settings
from src.retrieval.embeddings import RerankUnavailable, VoyageClient
from src.retrieval.interfaces import Passage

log = structlog.get_logger()


class RerankResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    passages: list[Passage]
    degraded: bool


async def rerank_passages(
    query: str, passages: list[Passage], client: VoyageClient, settings: Settings
) -> RerankResult:
    """The RERANK_TOP_N best of `passages` (given in RRF order); `degraded` means RRF order."""
    top_n = settings.rerank_top_n
    try:
        scores = dict(await client.rerank(query, [p.text for p in passages]))
    except RerankUnavailable as exc:
        # The text holds a status or a class name only, never the query or a document.
        log.warning("retrieval_degraded", reason="rerank_unavailable", error=str(exc))
        update = {"rerank_score": None, "retrieval_degraded": True}
        kept = [p.model_copy(update=update) for p in passages[:top_n]]
        return RerankResult(passages=kept, degraded=True)
    # A stable sort: equal scores keep their RRF order.
    best = sorted(range(len(passages)), key=scores.__getitem__, reverse=True)[:top_n]
    kept = [passages[i].model_copy(update={"rerank_score": scores[i]}) for i in best]
    return RerankResult(passages=kept, degraded=False)
