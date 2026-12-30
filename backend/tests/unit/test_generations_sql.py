"""The owner SQL inlines its values, so they are checked."""

from __future__ import annotations

from typing import Any

import pytest

from src.retrieval.generations import GenerationError, owner_sql


@pytest.mark.parametrize(
    ("gen", "model_id", "dim"),
    [
        (0, "text-embedding-3-small", 1024),
        (32768, "text-embedding-3-small", 1024),
        ("2; DROP TABLE chunks", "text-embedding-3-small", 1024),
        (True, "text-embedding-3-small", 1024),
        (2, "x', 1, 'active') --", 1024),
        (2, "", 1024),
        (2, "text-embedding-3-small", "1024"),
    ],
)
def test_owner_sql_refuses(gen: Any, model_id: str, dim: Any) -> None:
    with pytest.raises(GenerationError):
        owner_sql(gen, model_id, dim)


@pytest.mark.parametrize("lock_timeout_ms", [0, -1, True, "2000", "1ms'; DROP TABLE chunks; --"])
def test_owner_sql_refuses_a_bad_lock_timeout(lock_timeout_ms: Any) -> None:
    with pytest.raises(GenerationError):
        owner_sql(2, "text-embedding-3-small", 1024, lock_timeout_ms=lock_timeout_ms)


def test_owner_sql_takes_a_lock_timeout() -> None:
    register, _ = owner_sql(2, "text-embedding-3-small", 1024, lock_timeout_ms=500)
    assert "SET LOCAL lock_timeout = '500ms'; " in register


def test_owner_sql_inlines_the_checked_values() -> None:
    register, index = owner_sql(7, "text-embedding-3-small", 1024)
    assert "VALUES (7, 'text-embedding-3-small', 1024, 'building')" in register
    assert register.startswith("BEGIN; SET LOCAL lock_timeout = '2000ms'; ALTER TABLE ")
    assert register.endswith("COMMIT")
    assert "FORCE ROW LEVEL SECURITY" in register
    assert "chunks_embedding_gen7_hnsw" in index
    assert "WHERE kind = 'child' AND embed_gen = 7" in index
    assert "m = 16, ef_construction = 64" in index
