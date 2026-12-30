"""The frozen interface of the gateway (arch 12.1, 06 6.3); later tickets build on these types."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

Role = Literal["answer", "degrade", "aux", "offline", "embeddings"]

ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["sufficient", "sentences"],
    "properties": {
        "sufficient": {"type": "boolean"},
        "sentences": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["text", "citations"],
                "properties": {
                    "text": {"type": "string"},
                    "citations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["source", "quote"],
                            "properties": {
                                "source": {
                                    "type": "string",
                                    "enum": ["S1", "S2", "S3", "S4", "S5", "S6"],
                                },
                                "quote": {"type": "string"},
                            },
                        },
                    },
                },
            },
        },
    },
}


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class GatewayMessage(_Frozen):
    role: Literal["user", "assistant"]
    content: str


class GatewayPassage(_Frozen):
    label: Literal["S1", "S2", "S3", "S4", "S5", "S6"]
    chunk_id: UUID
    doc_version: UUID
    title: str
    section_path: str
    text: str


class GatewayRequest(_Frozen):
    request_id: str
    tenant_id: UUID
    turn_id: UUID  # the budget and ledger key
    role: Role
    model: str
    system: str
    messages: list[GatewayMessage]
    passages: list[GatewayPassage] = Field(max_length=6)
    question: str
    as_of: date
    max_completion_tokens: int = Field(1200, gt=0)
    response_schema: dict[str, Any] = ANSWER_SCHEMA
    stream: Literal[True] = True
    prompt_version: str
    jurisdiction: str

    @model_validator(mode="after")
    def _unique_labels(self) -> GatewayRequest:
        if len({passage.label for passage in self.passages}) != len(self.passages):
            raise ValueError("passage labels must be unique")
        return self


class DeltaEvent(_Frozen):
    type: Literal["delta"] = "delta"
    text: str
    sentence: int  # 0-based
    citation_count: int  # the citation events that follow for this sentence


class CitationEvent(_Frozen):
    type: Literal["citation"] = "citation"
    source: str
    chunk_id: UUID
    doc_version: UUID
    quote: str
    sentence: int


class RefusalEvent(_Frozen):
    type: Literal["refusal"] = "refusal"
    reason: str


class DegradedEvent(_Frozen):
    type: Literal["degraded"] = "degraded"
    reason: Literal["answer_model_unavailable", "retrieval_only"]


class UsageEvent(_Frozen):
    type: Literal["usage"] = "usage"
    tokens_in: int
    tokens_cached_in: int
    cache_write_tokens: int
    tokens_out: int
    ratelimit_limit_tokens: int | None
    ratelimit_remaining_tokens: int | None
    ratelimit_reset_tokens: str | None


class ErrorEvent(_Frozen):
    """Ends the stream; no `done` follows it."""

    type: Literal["error"] = "error"
    code: str


class DoneEvent(_Frozen):
    type: Literal["done"] = "done"
    stop_reason: Literal["stop", "refusal", "length", "retrieval_only"]


GatewayEvent = Annotated[
    DeltaEvent | CitationEvent | RefusalEvent | DegradedEvent | UsageEvent | ErrorEvent | DoneEvent,
    Field(discriminator="type"),
]


class KongPost(Protocol):
    """One non-streamed call to a Kong route (embeddings, rerank); implemented by the transport."""

    async def post_json(
        self, role: Role, body: dict[str, Any], timeout_s: float
    ) -> dict[str, Any]: ...
