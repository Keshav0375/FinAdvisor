"""The data of the eight SSE events; `docs/contracts/sse-events.json` is generated from here.

Regenerate with `python -m src.chat_pipeline.sse_schema`.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

Stage = Literal["checking", "searching", "reranking", "deciding", "answering", "verifying"]
State = Literal["start", "done", "skipped", "failed"]
_OFFSET = "offsets in Unicode code points into the passage text sent"


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class Meta(_Payload):
    turn_id: UUID
    message_id: UUID
    conversation_id: UUID
    as_of: date
    retrieval_degraded: bool


class SourceRef(_Payload):
    title: str
    section_path: str


class StatusFacts(_Payload):
    cached: bool | None = None
    passages: int | None = None
    scored: int | None = None
    kept: int | None = None
    answer: bool | None = None
    sources: list[SourceRef] | None = None
    dropped: int | None = None


class Status(_Payload):
    stage: Stage
    state: State
    duration_ms: int | None = None
    facts: StatusFacts | None = None


class Delta(_Payload):
    sentence: int
    text: str


class Citation(_Payload):
    sentence: int
    chunk_id: UUID
    doc_version: UUID
    title: str
    section_path: str
    quote: str
    cited_text: str | None
    start: int | None = Field(description=_OFFSET)
    end: int | None = Field(description=_OFFSET)
    licence_class: str


class Refusal(_Payload):
    reason: Literal["NO_FIRM_DOCUMENTATION", "INSUFFICIENT_CONTEXT", "UNVERIFIED", "POLICY"]


class Degraded(_Payload):
    reason: Literal["answer_model_unavailable", "retrieval_only"]


class ErrorPayload(_Payload):
    code: str
    retryable: bool


class Done(_Payload):
    finish_reason: Literal["stop", "refusal", "length", "retrieval_only"]
    verification: Literal["partial"] | None = None


EVENTS: dict[str, type[BaseModel]] = {
    "meta": Meta,
    "status": Status,
    "delta": Delta,
    "citation": Citation,
    "refusal": Refusal,
    "degraded": Degraded,
    "error": ErrorPayload,
    "done": Done,
}


def export_schema() -> str:
    schemas = {name: model.model_json_schema() for name, model in EVENTS.items()}
    return json.dumps(schemas, indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    sys.stdout.write(export_schema())
