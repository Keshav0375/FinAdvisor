import pytest

from .otlp_sink import spans_from_bodies


def test_spans_from_bodies_rejects_garbage() -> None:
    with pytest.raises(ValueError, match="not a valid OTLP request"):
        spans_from_bodies([b"\xff\xff\xff"])


def test_spans_from_bodies_of_nothing_is_empty() -> None:
    assert spans_from_bodies([]) == []
