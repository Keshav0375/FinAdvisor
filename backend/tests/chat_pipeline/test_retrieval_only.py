"""Passages only: stored source text, no model text (E2-T11)."""

from __future__ import annotations

from typing import Any

import pytest

from src.llm_gateway.types import DegradedEvent, DoneEvent
from tests.chat_pipeline.support import (
    PASSAGES,
    FakeEmbedder,
    FakeGateway,
    FakeReranker,
    FakeRetriever,
    build_deps,
    cache_names,
    make_passage,
    of,
    run,
    title_of,
    version_of,
)


def _gateway() -> FakeGateway:
    return FakeGateway(
        [DegradedEvent(reason="retrieval_only"), DoneEvent(stop_reason="retrieval_only")]
    )


SOURCES: dict[str, Any] = {
    "gateway": lambda: {"gateway": _gateway()},
    "gateway, no query vector": lambda: {
        "gateway": _gateway(),
        "embedder": FakeEmbedder(fail=True),
    },
    "no rerank score": lambda: {"reranker": FakeReranker(top=None)},
}


async def test_passages_only() -> None:
    for name, overrides in SOURCES.items():
        calls: list[str] = []
        built = overrides()
        if "gateway" in built:
            built["gateway"].calls = calls
        deps = build_deps(calls=calls, **built)
        events = await run(deps)

        assert [e.event for e in events if e.event not in ("status", "meta")] == [
            "degraded",
            "delta",
            "citation",
            "delta",
            "citation",
            "done",
        ], name
        assert of(events, "degraded") == [{"reason": "retrieval_only"}]
        assert of(events, "delta") == [
            {"sentence": i, "text": p.text} for i, p in enumerate(PASSAGES)
        ]
        assert of(events, "citation") == [
            {
                "sentence": i,
                "chunk_id": str(p.chunk_id),
                "doc_version": str(version_of(p.chunk_id)),
                "title": title_of(p),
                "section_path": p.section_path,
                "quote": p.text,
                "cited_text": p.text,
                "start": 0,
                "end": len(p.text),
                "licence_class": "open",
            }
            for i, p in enumerate(PASSAGES)
        ], name
        assert of(events, "done") == [{"finish_reason": "retrieval_only"}]
        assert cache_names(deps) == []
        assert "set" not in calls
        [saved] = deps.store.saved  # type: ignore[attr-defined]
        assert (saved.status, saved.model) == ("complete", None), name
        if name == "no rerank score":
            assert "gateway" not in calls


async def test_at_most_six_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RERANK_TOP_N", "7")
    passages = [
        make_passage(f"{i:08d}-0000-0000-0000-000000000000", PASSAGES[0].doc_version, str(i), "T.")
        for i in range(1, 8)
    ]
    gateway = _gateway()
    deps = build_deps(gateway=gateway, make_retriever=FakeRetriever(passages))
    events = await run(deps)

    assert [p.label for p in gateway.requests[0].passages] == ["S1", "S2", "S3", "S4", "S5", "S6"]
    assert [d["sentence"] for d in of(events, "delta")] == [0, 1, 2, 3, 4, 5]
    assert len(of(events, "citation")) == 6
