"""The committed SSE contract is the generated one (E2-T11)."""

from __future__ import annotations

import json

import pytest

from src.chat_pipeline.sse_schema import export_schema
from tests.spikes import IN_CHECKOUT, REPO_ROOT


@pytest.mark.skipif(not IN_CHECKOUT, reason="needs the repo checkout")
def test_export_is_current() -> None:
    committed = (REPO_ROOT / "docs/contracts/sse-events.json").read_text(encoding="utf-8")

    assert committed == export_schema()
    assert set(json.loads(committed)) == {
        "meta",
        "status",
        "delta",
        "citation",
        "refusal",
        "degraded",
        "error",
        "done",
    }
