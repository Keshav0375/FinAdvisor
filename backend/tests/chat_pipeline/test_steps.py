"""One status per step start and end, and nothing of the content in it (E2-T11)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from src.chat_pipeline import pipeline
from src.llm_gateway.types import DegradedEvent, DoneEvent, ErrorEvent
from tests.chat_pipeline.support import (
    CITED_HEAD,
    PASSAGES,
    FakeBudget,
    FakeGateway,
    FakeReranker,
    FakeRetriever,
    FakeStore,
    build_deps,
    cited,
    facts,
    make_passage,
    of,
    pairs,
    ran,
    run,
    shape,
    status,
    title_of,
    uncited,
)
from tests.helpers.fake_clock import FakeClock

SOURCES = [{"title": title_of(p), "section_path": p.section_path} for p in PASSAGES]


async def test_each_stage_starts_and_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock(monkeypatch)

    def takes(seconds: float) -> Any:
        def pass_time() -> None:
            clock.now += seconds

        return pass_time

    async def check(text: str, as_of: Any) -> pipeline.GuardResult:
        takes(0.01)()
        return pipeline.GuardResult(text=text, as_of=as_of)

    async def verify(sentence: str, citations: Any, retrieved: Any) -> pipeline.VerifyResult:
        takes(0.06)()
        return pipeline.VerifyResult(True, citations=tuple(citations))

    deps = build_deps(
        check_input=check,
        make_retriever=FakeRetriever(on_retrieve=takes(0.02)),
        reranker=FakeReranker(on_rerank=takes(0.03)),
        store=FakeStore(on_source_meta=takes(0.04)),
        gateway=FakeGateway(on_start=takes(0.05)),
        make_verifier=lambda principal, as_of: verify,
    )
    events = await run(deps)

    statuses = of(events, "status")
    assert [(d["stage"], d["state"]) for d in statuses] == [
        row[1:]
        for row in [
            *ran("checking", "searching", "reranking", "deciding"),
            status("answering", "start"),
            status("verifying", "start"),
            status("answering", "done"),
            status("verifying", "done"),
        ]
    ]
    assert all(d.get("duration_ms") is None for d in statuses if d["state"] == "start")
    assert {d["stage"]: d["duration_ms"] for d in statuses if d["state"] == "done"} == {
        "checking": 10,
        "searching": 20,
        "reranking": 30,
        "deciding": 40,
        "answering": 170,  # the model call and the two sentence checks inside it
        "verifying": 120,
    }
    assert facts(events, "checking") == {}
    assert facts(events, "searching") == {"cached": False, "passages": 2}
    assert facts(events, "reranking") == {"scored": 2, "kept": 2}
    assert facts(events, "deciding") == {"answer": True, "sources": SOURCES}
    assert facts(events, "answering") == {}
    assert facts(events, "verifying") == {"kept": 2, "dropped": 0}


async def test_cache_hit_skips() -> None:
    calls: list[str] = []
    deps = build_deps(calls=calls)
    first = await run(deps)
    calls.clear()
    events = await run(deps, key="k2")

    assert shape(events) == [
        *ran("checking", "searching"),
        ("meta",),
        status("reranking", "skipped"),
        status("deciding", "skipped"),
        status("answering", "skipped"),
        status("verifying", "start"),
        *pairs(2),
        status("verifying", "done"),
        ("done",),
    ]
    assert facts(events, "searching") == {"cached": True, "passages": 2}
    assert [d["duration_ms"] for d in of(events, "status") if d["state"] == "skipped"] == [0, 0, 0]
    assert facts(events, "verifying") == {"kept": 2, "dropped": 0}
    assert of(events, "delta") == of(first, "delta")
    assert of(events, "citation") == of(first, "citation")
    assert of(events, "done") == [{"finish_reason": "stop"}]
    assert "gateway" not in calls
    assert "rerank" not in calls


PASSAGES_ONLY_TAIL = [("degraded",), *pairs(2), ("done",)]
RERANK_FAILED = [status("reranking", "start"), status("reranking", "failed")]


def _no_passages() -> dict[str, Any]:
    return {"make_retriever": FakeRetriever([])}


def _low_scores() -> dict[str, Any]:
    return {"reranker": FakeReranker(top=0.1)}


def _no_score() -> dict[str, Any]:
    return {"reranker": FakeReranker(top=None)}


def _refused_reserve() -> dict[str, Any]:
    return {"budget": FakeBudget(refused=True)}


def _refused_top_up() -> dict[str, Any]:
    return {"budget": FakeBudget(refuse_top_up=True)}


def _gateway_passages_only() -> dict[str, Any]:
    events = [DegradedEvent(reason="retrieval_only"), DoneEvent(stop_reason="retrieval_only")]
    return {"gateway": FakeGateway(events)}


def _gateway_error() -> dict[str, Any]:
    return {"gateway": FakeGateway([*cited(0, "Alpha."), ErrorEvent(code="UNAVAILABLE")])}


ROWS = {
    "refusal: no passages": (
        _no_passages,
        [
            *ran("checking", "searching"),
            ("meta",),
            *ran("deciding"),
            ("refusal",),
            ("done",),
        ],
    ),
    "refusal: gate": (
        _low_scores,
        [
            *ran("checking", "searching", "reranking"),
            ("meta",),
            *ran("deciding"),
            ("refusal",),
            ("done",),
        ],
    ),
    "no rerank score, passages only": (
        _no_score,
        [
            *ran("checking", "searching"),
            *RERANK_FAILED,
            ("meta",),
            *ran("deciding"),
            status("answering", "skipped"),
            status("verifying", "skipped"),
            *PASSAGES_ONLY_TAIL,
        ],
    ),
    "reserve refused, no hit": (
        _refused_reserve,
        [
            *ran("checking", "searching"),
            status("reranking", "skipped"),
            ("meta",),
            *ran("deciding"),
            status("answering", "skipped"),
            status("verifying", "skipped"),
            *PASSAGES_ONLY_TAIL,
        ],
    ),
    "answer top_up refused": (
        _refused_top_up,
        [
            *ran("checking", "searching", "reranking"),
            ("meta",),
            *ran("deciding"),
            status("answering", "skipped"),
            status("verifying", "skipped"),
            *PASSAGES_ONLY_TAIL,
        ],
    ),
    "passages only from the gateway": (
        _gateway_passages_only,
        [
            *CITED_HEAD,
            status("answering", "skipped"),
            status("verifying", "skipped"),
            *PASSAGES_ONLY_TAIL,
        ],
    ),
    "error": (
        _gateway_error,
        [
            *CITED_HEAD,
            status("verifying", "start"),
            *pairs(1),
            status("answering", "failed"),
            status("verifying", "failed"),
            ("error",),
        ],
    ),
}


@pytest.mark.parametrize("row", list(ROWS))
async def test_refusal_and_passages_only(row: str) -> None:
    overrides, expected = ROWS[row]
    events = await run(build_deps(**overrides()))

    assert shape(events) == expected
    if row.startswith("refusal"):
        assert facts(events, "deciding") == {"answer": False}
    if row in ("no rerank score, passages only", "reserve refused, no hit"):
        assert facts(events, "deciding") == {"answer": False}
    if row == "answer top_up refused":
        assert facts(events, "deciding")["answer"] is True
    if row == "error":
        assert of(events, "error") == [{"code": "UNAVAILABLE", "retryable": True}]
        failed = [d for d in of(events, "status") if d["state"] == "failed"]
        assert all(isinstance(d["duration_ms"], int) for d in failed)


async def test_facts_hold_no_text(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = "MARKPROMPT static policy"
    monkeypatch.setattr(pipeline, "load_static_policy", lambda: prompt)
    passages = [
        make_passage(p.chunk_id, p.doc_version, p.section_path, f"MARKPASSAGE {p.text}")
        for p in PASSAGES
    ]
    gateway = FakeGateway(
        [*cited(0, "MARKANSWER."), *uncited(1, "MARKDROPPED."), DoneEvent(stop_reason="stop")]
    )
    deps = build_deps(gateway=gateway, make_retriever=FakeRetriever(passages))
    request = pipeline.ChatRequest(message="MARKQUESTION please?")
    events = await run(deps, request)

    assert gateway.requests[0].system == prompt
    assert [d["text"] for d in of(events, "delta")] == ["MARKANSWER."]
    assert facts(events, "verifying") == {"kept": 1, "dropped": 1}
    assert "MARK" not in json.dumps(of(events, "status"))

    refused = await run(
        build_deps(reranker=FakeReranker(top=0.1), make_retriever=FakeRetriever(passages)), request
    )
    assert "sources" not in facts(refused, "deciding")
    assert "MARK" not in json.dumps(of(refused, "status"))
