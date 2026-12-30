"""One door to Kong: only the settings and the transport know its URL."""

from __future__ import annotations

from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent


def test_only_transport_calls_kong() -> None:
    users = {
        path.relative_to(BACKEND_DIR).as_posix()
        for path in (BACKEND_DIR / "src").rglob("*.py")
        if "kong_llm_base_url" in path.read_text(encoding="utf-8")
    }
    # Equality, not a subset: a scan that sees nothing fails too.
    assert users == {"src/config.py", "src/llm_gateway/transport.py"}
