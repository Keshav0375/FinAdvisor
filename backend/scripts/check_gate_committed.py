"""Release check: gate_thresholds.json was fitted with the configured RERANK_MODEL.

python scripts/check_gate_committed.py   # from backend/
"""

from __future__ import annotations

import sys
from pathlib import Path

from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import Settings  # noqa: E402
from src.model_lifecycle import invalid_env_names  # noqa: E402
from src.retrieval.gate import THRESHOLDS_PATH, load_config  # noqa: E402


def main(path: Path = THRESHOLDS_PATH) -> int:
    try:
        configured = Settings().rerank_model
        fitted = load_config(path=path).rerank_model
    except ValidationError as exc:
        names = ", ".join(invalid_env_names(exc))
        print(f"gate-committed: config invalid: {names}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"gate-committed: {exc}", file=sys.stderr)
        return 1
    if fitted != configured:
        print(
            f"gate-committed: thresholds were fitted with {fitted!r} but RERANK_MODEL is "
            f"{configured!r}; run scripts/fit_gate.py with scores from that model",
            file=sys.stderr,
        )
        return 1
    print(f"gate-committed: thresholds match RERANK_MODEL={configured}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
