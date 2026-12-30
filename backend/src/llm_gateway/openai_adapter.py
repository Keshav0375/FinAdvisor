"""The OpenAI chat shape: the request body, one stream chunk and the usage numbers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx

from src.config import Settings
from src.llm_gateway.types import GatewayRequest, UsageEvent


def build_body(request: GatewayRequest, settings: Settings) -> dict[str, Any]:
    """The body in the order it is sent; the static policy first and volatile text last."""
    system: str | list[dict[str, Any]] = request.system
    # Only the answer routes cache the policy (arch 12.4, D43).
    if request.role in ("answer", "degrade"):
        system = [
            {
                "type": "text",
                "text": request.system,
                "prompt_cache_breakpoint": {"mode": "explicit"},
            }
        ]
    sources = "".join(
        f"[{p.label}] {p.title} | {p.section_path}\n{p.text}\n\n" for p in request.passages
    )
    question = (
        f"{request.question} (as_of={request.as_of.isoformat()}, "
        f"jurisdiction={request.jurisdiction}, answer only from the sources)"
    )
    return {
        "model": request.model,
        "reasoning_effort": settings.offline_reasoning_effort
        if request.role == "offline"
        else settings.llm_reasoning_effort,
        "max_completion_tokens": request.max_completion_tokens,
        "stream": request.stream,
        "stream_options": {"include_usage": True},
        "store": False,
        "prompt_cache_options": {"mode": "explicit"},
        "messages": [
            {"role": "system", "content": system},
            *(message.model_dump() for message in request.messages),
            {"role": "user", "content": sources + question},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "cited_answer",
                "strict": True,
                "schema": request.response_schema,
            },
        },
    }


@dataclass
class Chunk:
    content: str = ""
    refusal: str = ""
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None


def _text(value: object) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise ValueError("a chunk field is not a string")


def read_chunk(payload: str) -> Chunk:
    """One `data:` payload. Raises ValueError for anything that is not a chat chunk."""
    try:
        data = json.loads(payload)
    except RecursionError:
        raise ValueError("chunk is nested too deeply") from None
    if not isinstance(data, dict) or data.get("error"):
        raise ValueError("chunk is not an object or reports an error")
    usage = data.get("usage")
    chunk = Chunk(usage=usage if isinstance(usage, dict) else None)
    choices = data.get("choices", [])
    if not isinstance(choices, list):
        raise ValueError("choices is not a list")
    for choice in choices:
        if not isinstance(choice, dict):
            raise ValueError("a choice is not an object")
        if choice.get("index", 0) != 0:
            continue
        delta = choice.get("delta")
        if delta is None:
            delta = {}
        if not isinstance(delta, dict):
            raise ValueError("delta is not an object")
        chunk.content = _text(delta.get("content")) or ""
        chunk.refusal = _text(delta.get("refusal")) or ""
        chunk.finish_reason = _text(choice.get("finish_reason"))
    return chunk


def _count(source: object, key: str) -> int:
    value = source.get(key) if isinstance(source, dict) else None
    return value if type(value) is int else 0


def _header_int(headers: httpx.Headers, name: str) -> int | None:
    try:
        return int(headers[name])
    except (KeyError, ValueError):
        return None


def usage_event(usage: dict[str, Any], headers: httpx.Headers) -> UsageEvent:
    details = usage.get("prompt_tokens_details")
    return UsageEvent(
        tokens_in=_count(usage, "prompt_tokens"),
        tokens_cached_in=_count(details, "cached_tokens"),
        cache_write_tokens=_count(details, "cache_write_tokens"),
        tokens_out=_count(usage, "completion_tokens"),
        ratelimit_limit_tokens=_header_int(headers, "x-ratelimit-limit-tokens"),
        ratelimit_remaining_tokens=_header_int(headers, "x-ratelimit-remaining-tokens"),
        ratelimit_reset_tokens=headers.get("x-ratelimit-reset-tokens"),
    )
