from __future__ import annotations

from typing import Any, get_args

import pytest
from pydantic import TypeAdapter, ValidationError

from src.llm_gateway.types import (
    CitationEvent,
    DegradedEvent,
    DeltaEvent,
    DoneEvent,
    ErrorEvent,
    GatewayEvent,
    GatewayMessage,
    GatewayPassage,
    GatewayRequest,
    KongPost,
    RefusalEvent,
    UsageEvent,
)
from tests.llm_gateway.support import SCHEMA, passage, request_fields

FIELDS = {
    GatewayRequest: [
        "request_id",
        "tenant_id",
        "turn_id",
        "role",
        "model",
        "system",
        "messages",
        "passages",
        "question",
        "as_of",
        "max_completion_tokens",
        "response_schema",
        "stream",
        "prompt_version",
        "jurisdiction",
    ],
    GatewayMessage: ["role", "content"],
    GatewayPassage: ["label", "chunk_id", "doc_version", "title", "section_path", "text"],
    DeltaEvent: ["type", "text", "sentence", "citation_count"],
    CitationEvent: ["type", "source", "chunk_id", "doc_version", "quote", "sentence"],
    RefusalEvent: ["type", "reason"],
    DegradedEvent: ["type", "reason"],
    UsageEvent: [
        "type",
        "tokens_in",
        "tokens_cached_in",
        "cache_write_tokens",
        "tokens_out",
        "ratelimit_limit_tokens",
        "ratelimit_remaining_tokens",
        "ratelimit_reset_tokens",
    ],
    ErrorEvent: ["type", "code"],
    DoneEvent: ["type", "stop_reason"],
}


def test_field_names_frozen() -> None:
    for model, names in FIELDS.items():
        assert list(model.model_fields) == names, model.__name__

    events = TypeAdapter(GatewayEvent)
    assert isinstance(events.validate_python({"type": "done", "stop_reason": "stop"}), DoneEvent)
    degraded = events.validate_python({"type": "degraded", "reason": "retrieval_only"})
    assert isinstance(degraded, DegradedEvent)
    assert get_args(DegradedEvent.model_fields["reason"].annotation) == (
        "answer_model_unavailable",
        "retrieval_only",
    )
    assert get_args(DoneEvent.model_fields["stop_reason"].annotation) == (
        "stop",
        "refusal",
        "length",
        "retrieval_only",
    )
    assert hasattr(KongPost, "post_json")

    fields = request_fields()
    del fields["turn_id"]
    with pytest.raises(ValidationError) as exc:
        GatewayRequest(**fields)
    assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [(("turn_id",), "missing")]


def test_limits() -> None:
    request = GatewayRequest(**request_fields())
    assert request.max_completion_tokens == 1200
    assert request.response_schema == SCHEMA
    assert request.stream is True

    six = [passage(f"S{n}") for n in range(1, 7)]
    assert len(GatewayRequest(**request_fields(passages=six)).passages) == 6
    with pytest.raises(ValidationError) as exc:
        GatewayRequest(**request_fields(passages=[*six, passage("S1")]))
    assert [e["type"] for e in exc.value.errors()] == ["too_long"]
    with pytest.raises(ValidationError):
        GatewayRequest(**request_fields(passages=[passage("S1"), passage("S1")]))
    with pytest.raises(ValidationError):
        GatewayRequest(**request_fields(surprise=1))
    with pytest.raises(ValidationError):
        request.question = "changed"  # type: ignore[misc]


MARKER = "zebra-secret"


@pytest.mark.parametrize(
    "overrides",
    [
        {"passages": [passage("S1", MARKER)] * 7},
        {"question": [MARKER]},
        {"surprise": MARKER},
    ],
    ids=["seven_passages", "question_not_a_string", "extra_field"],
)
def test_errors_hide_input(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as exc:
        GatewayRequest(**request_fields(**overrides))
    assert MARKER not in str(exc.value)


def test_passage_errors_hide_input() -> None:
    with pytest.raises(ValidationError) as exc:
        passage("S1", [MARKER])  # type: ignore[arg-type]
    assert MARKER not in str(exc.value)
