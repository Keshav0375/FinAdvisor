"""Backend import borders (arch 17.2), checked with `ast`.

Nothing imports `src.api` except `src/main.py` (and `api` itself). `llm_gateway` and `retrieval`
import neither `chat_pipeline` nor each other's internals (only `interfaces` or `types`).
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

BACKEND = Path(__file__).parents[2]


# shortcut: string imports are not followed; add them if src gains an importlib call
def _imports(root: Path) -> Iterator[tuple[str, int, str]]:
    for path in sorted((root / "src").rglob("*.py")):
        rel = path.relative_to(root)
        package = rel.with_suffix("").parts[:-1]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    yield rel.as_posix(), node.lineno, alias.name
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if node.level:
                    base = package[: len(package) - node.level + 1]
                    module = ".".join([*base, *([module] if module else [])])
                for alias in node.names:
                    yield rel.as_posix(), node.lineno, f"{module}.{alias.name}"


def _within(target: str, package: str) -> bool:
    return target == package or target.startswith(f"{package}.")


def _breaks(file: str, target: str) -> bool:
    if _within(target, "src.api") and file != "src/main.py" and not file.startswith("src/api/"):
        return True
    for own, other in (("llm_gateway", "retrieval"), ("retrieval", "llm_gateway")):
        if not file.startswith(f"src/{own}/"):
            continue
        if _within(target, "src.chat_pipeline"):
            return True
        public = (f"src.{other}.interfaces", f"src.{other}.types")
        if _within(target, f"src.{other}") and not any(_within(target, p) for p in public):
            return True
    return False


def _scan(root: Path) -> list[str]:
    return sorted(
        f"{file}:{line}" for file, line, target in _imports(root) if _breaks(file, target)
    )


def test_import_rules() -> None:
    seen = {(file, target) for file, _, target in _imports(BACKEND)}
    assert ("src/main.py", "src.api.probes.router") in seen, "the scan sees no imports"
    assert _scan(BACKEND) == []


def test_bad_import_fails(tmp_path: Path) -> None:
    files = {
        # bad
        "src/chat_pipeline/pipeline.py": "from src import api\n",
        "src/llm_gateway/gateway.py": (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
            "    from ..chat_pipeline import sse\n"
        ),
        "src/llm_gateway/parser.py": "from src.retrieval.gate import gate\n",
        "src/retrieval/gate.py": "def f() -> None:\n    import src.chat_pipeline.pipeline\n",
        "src/retrieval/rerank.py": "from src.llm_gateway.transport import KongTransport\n",
        # good
        "src/main.py": "from src.api.probes import router\n",
        "src/api/chat.py": "from . import probes\n",
        "src/retrieval/embeddings.py": "from src.llm_gateway.types import GatewayRequest\n",
        "src/llm_gateway/types.py": "from src.retrieval import interfaces\n",
    }
    for name, text in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    assert _scan(tmp_path) == [
        "src/chat_pipeline/pipeline.py:1",
        "src/llm_gateway/gateway.py:3",
        "src/llm_gateway/parser.py:1",
        "src/retrieval/gate.py:2",
        "src/retrieval/rerank.py:1",
    ]
