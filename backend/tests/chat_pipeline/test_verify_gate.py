"""Only checked sentences go out; too many dropped is a refusal (E2-T11)."""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import pytest
import structlog
from structlog.testing import capture_logs

from src.chat_pipeline import pipeline
from src.llm_gateway.budget import AlwaysAllowBudget
from src.llm_gateway.gateway import LLMGateway
from src.llm_gateway.transport import KongTransport, build_http_client
from src.llm_gateway.types import CitationEvent
from tests.chat_pipeline.support import (
    DONE,
    FakeGateway,
    build_deps,
    cache_names,
    cited,
    facts,
    of,
    run,
    uncited,
)
from tests.helpers.http_replay import replay  # noqa: F401  (fixture)
from tests.llm_gateway.support import CHUNK_1, DOC_1, FakeLedger, build_settings, passage


def _four(dropped: int) -> list[Any]:
    """Four sentences, the first `dropped` of them with no citation."""
    events: list[Any] = []
    for i in range(4):
        events += uncited(i, f"Bad {i}.") if i < dropped else cited(i, f"Good {i}.")
    return [*events, DONE]


async def test_dropped_sentences() -> None:
    deps = build_deps(gateway=FakeGateway(_four(3)))
    events = await run(deps)
    assert of(events, "refusal") == [{"reason": "UNVERIFIED"}]
    assert of(events, "done") == [{"finish_reason": "refusal"}]
    assert facts(events, "verifying") == {"kept": 1, "dropped": 3}
    assert [d["text"] for d in of(events, "delta")] == ["Good 3."]
    assert deps.store.saved[0].status == "refused"  # type: ignore[attr-defined]
    assert cache_names(deps) == []

    for dropped in (1, 2):  # half dropped is not yet more than half
        deps = build_deps(gateway=FakeGateway(_four(dropped)))
        events = await run(deps)
        assert of(events, "refusal") == []
        assert of(events, "done") == [{"finish_reason": "stop", "verification": "partial"}]
        assert [d["sentence"] for d in of(events, "delta")] == list(range(dropped, 4))
        assert not any("Bad" in d["text"] for d in of(events, "delta"))
        assert {d["sentence"] for d in of(events, "citation")} == set(range(dropped, 4))
        assert facts(events, "verifying") == {"kept": 4 - dropped, "dropped": dropped}
        assert cache_names(deps) == []


def _citation(source: str) -> CitationEvent:
    return CitationEvent(
        source=source,
        chunk_id=UUID(CHUNK_1),
        doc_version=UUID(DOC_1),
        quote="q one",
        sentence=0,
    )


async def test_default_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    retrieved = [passage("S1"), passage("S2")]
    given = [_citation("S1"), _citation("S2")]
    result = await pipeline.verify_sentence("A.", given, retrieved)
    assert (result.ok, result.citations) == (True, tuple(given))
    result = await pipeline.verify_sentence("A.", [], retrieved)
    assert (result.ok, result.reason) == (False, "no_citation")
    result = await pipeline.verify_sentence("A.", [_citation("S1"), _citation("S3")], retrieved)
    assert (result.ok, result.reason) == (False, "unknown_source")

    monkeypatch.setattr(pipeline, "log", structlog.get_logger())
    events = [
        *cited(0, "Kept."),
        *cited(1, "SECRETSENTENCE.", source="S3", quote="SECRETQUOTE"),
        DONE,
    ]
    with capture_logs() as logs:
        released = await run(build_deps(gateway=FakeGateway(events)))
    assert [d["text"] for d in of(released, "delta")] == ["Kept."]
    [fail] = [entry for entry in logs if entry["event"] == "verifier_fail"]
    assert (fail["reason"], fail["sentence"]) == ("unknown_source", 1)
    assert "SECRET" not in json.dumps(logs, default=str)


async def test_truncated_is_partial(replay) -> None:  # noqa: F811
    replay("openai_answer_truncated")
    settings = build_settings()
    calls: list[str] = []
    async with build_http_client() as http:
        transport = KongTransport(settings, http, FakeLedger())
        gateway = LLMGateway(transport, settings, AlwaysAllowBudget())
        deps = build_deps(calls=calls, gateway=gateway)
        events = await run(deps)

    assert [d["text"] for d in of(events, "delta")] == ["Alpha."]
    assert of(events, "done") == [{"finish_reason": "length", "verification": "partial"}]
    assert facts(events, "verifying") == {"kept": 1, "dropped": 1}
    assert "set" not in calls
    assert cache_names(deps) == []
