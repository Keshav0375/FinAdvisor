"""`passage.v1.json` is the frozen contract of `Passage` (consumed by rerank, gate and chat)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from src.retrieval.interfaces import Passage

SCHEMA = Path(__file__).parents[2] / "src/retrieval/schema/passage.v1.json"
# JSON type name to Python types; only what the Passage schema uses (no jsonschema dependency).
TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "number": (int, float),
    "boolean": (bool,),
    "null": (type(None),),
}


def _validate(data: dict[str, Any], schema: dict[str, Any]) -> None:
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) <= set(data) <= set(schema["properties"])
    for name, value in data.items():
        rule = schema["properties"][name]
        allowed = [option["type"] for option in rule.get("anyOf", [rule])]
        assert any(type(value) in TYPES[kind] for kind in allowed), name


def test_schema_frozen() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    # A renamed, added, removed or retyped field changes the generated schema.
    assert Passage.model_json_schema() == schema

    for parent_id, score in ((uuid.uuid4(), 0.5), (None, None)):
        passage = Passage(
            chunk_id=uuid.uuid4(),
            doc_version=uuid.uuid4(),
            section_path="1.2",
            text="t",
            rrf=1 / 61,
            rerank_score=score,
            parent_id=parent_id,
        )
        _validate(json.loads(passage.model_dump_json()), schema)
