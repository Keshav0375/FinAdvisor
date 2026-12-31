"""With no rerank score the similarity floor rules (E2-T11, arch 12.11)."""

from __future__ import annotations

import pytest

from tests.chat_pipeline.support import (
    FakeReranker,
    FakeRetriever,
    build_deps,
    cache_names,
    of,
    run,
)


@pytest.mark.parametrize(
    ("floor", "similarity", "outcome"),
    [
        (None, 0.9, "passages"),
        ("0.5", None, "passages"),
        ("0.5", 0.4, "refusal"),
        ("0.5", 0.5, "answer"),
        ("0.5", 0.7, "answer"),
    ],
)
async def test_similarity_floor(
    monkeypatch: pytest.MonkeyPatch, floor: str | None, similarity: float | None, outcome: str
) -> None:
    if floor is not None:
        monkeypatch.setenv("SIMILARITY_FLOOR", floor)
    calls: list[str] = []
    deps = build_deps(
        calls=calls,
        make_retriever=FakeRetriever(similarity=similarity),
        reranker=FakeReranker(top=None),
    )
    events = await run(deps)

    assert cache_names(deps) == []
    assert ("gateway" in calls) is (outcome == "answer")
    if outcome == "passages":
        assert of(events, "done") == [{"finish_reason": "retrieval_only"}]
        assert of(events, "refusal") == []
    elif outcome == "refusal":
        assert of(events, "refusal") == [{"reason": "NO_FIRM_DOCUMENTATION"}]
        assert of(events, "delta") == []
    else:
        assert of(events, "meta")[0]["retrieval_degraded"] is True
        assert of(events, "done") == [{"finish_reason": "stop"}]
        assert [d["text"] for d in of(events, "delta")] == ["Alpha.", "Beta."]
