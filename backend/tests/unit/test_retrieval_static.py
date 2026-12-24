"""CI rule of arch 05-1 5.11: every SQL read of `chunks` in the retrieval module filters on
validity and on the current system version. RLS is isolation, not time."""

from __future__ import annotations

import ast
import re
from pathlib import Path

RETRIEVAL = Path(__file__).parents[2] / "src/retrieval"
# Only SQL that reads chunks is bound by the rule (the tenants lookup has no such columns).
CHUNK_READ = re.compile(r"\b(?:from|join)\s+(?:public\.)?chunks\b", re.IGNORECASE)
PREDICATES = ("valid_range @>", "upper_inf(system_range)")


def _scan(root: Path) -> tuple[int, list[str]]:
    """(chunk reads found, strings that lack a predicate for one of their reads)."""
    reads, bad = 0, []
    for path in sorted(root.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            found = len(CHUNK_READ.findall(node.value))
            reads += found
            if any(node.value.count(predicate) < found for predicate in PREDICATES):
                bad.append(f"{path.name}:{node.lineno}")
    return reads, bad


def test_every_sql_has_valid_range(tmp_path: Path) -> None:
    reads, bad = _scan(RETRIEVAL)
    assert reads >= 3, "the dense leg, the FTS leg and the parent text read chunks"
    assert bad == []

    good = "SELECT 1 FROM chunks WHERE valid_range @> $1 AND upper_inf(system_range)"
    planted = {
        "none": "SELECT content FROM chunks",
        "no_system": "SELECT 1 FROM chunks WHERE valid_range @> $1",
        "no_valid": "SELECT 1 FROM chunks WHERE upper_inf(system_range)",
        "unfiltered_parent": good + " AND EXISTS (SELECT 1 FROM x JOIN chunks p ON true)",
    }
    for name, sql in {**planted, "good": good}.items():
        (tmp_path / f"{name}.py").write_text(f"SQL = {sql!r}\n", encoding="utf-8")
    assert _scan(tmp_path)[1] == sorted(f"{name}.py:1" for name in planted)
