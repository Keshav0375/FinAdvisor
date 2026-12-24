"""The exact answer-cache key and its TTL setting (arch 12.6); no service needed."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from src.cache.answer_cache import cache_key
from src.config import Settings

BASE: dict[str, Any] = {
    "question": "What is the custody rule?",
    "tenant": uuid.UUID(int=1),
    "tier": 2,
    "jurisdictions": ["US", "UK"],
    "acl_version": 1,
    "user_corpus_epoch": 3,
    "public_corpus_epoch": 4,
    "as_of": date(2026, 1, 1),
    "embed_gen": 1,
    "prompt_version": "p1",
    "model": "claude-sonnet-5-5",
}
CHANGES: dict[str, Any] = {
    "question": "What is the marketing rule?",
    "tenant": uuid.UUID(int=2),
    "tier": 3,
    "jurisdictions": ["US"],
    "acl_version": 2,
    "user_corpus_epoch": 4,
    "public_corpus_epoch": 5,
    "as_of": date(2026, 1, 2),
    "embed_gen": 2,
    "prompt_version": "p2",
    "model": "claude-haiku-5-5",
}


def key(**changes: Any) -> str:
    return cache_key(**{**BASE, **changes})


def test_each_field_changes_key() -> None:
    assert CHANGES.keys() == BASE.keys()
    keys = [key()] + [key(**{name: value}) for name, value in CHANGES.items()]
    assert len(set(keys)) == len(BASE) + 1
    assert all(len(found) == 64 and int(found, 16) >= 0 for found in keys)
    assert key(question="  WHAT is\tthe\n custody   RULE? ") == key()


def test_field_borders_cannot_collide() -> None:
    assert key(prompt_version="1", model="2x") != key(prompt_version="12", model="x")
    assert key(user_corpus_epoch=1, public_corpus_epoch=23) != key(
        user_corpus_epoch=12, public_corpus_epoch=3
    )
    assert key(jurisdictions=["US", "UK"]) != key(jurisdictions=["US,UK"])


def test_jurisdictions_are_a_set() -> None:
    assert key(jurisdictions=["UK", "US", "UK"]) == key()


def test_as_of_is_a_date_not_an_instant() -> None:
    with pytest.raises(TypeError, match="as_of"):
        key(as_of=datetime(2026, 1, 1, tzinfo=UTC))


def test_ttl_setting_defaults_to_a_day_and_must_be_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert Settings(_env_file=None).answer_cache_ttl_s == 86400  # type: ignore[call-arg]
    monkeypatch.setenv("ANSWER_CACHE_TTL_S", "0")
    with pytest.raises(ValidationError, match="ANSWER_CACHE_TTL_S"):
        Settings(_env_file=None)  # type: ignore[call-arg]
