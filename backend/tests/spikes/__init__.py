from pathlib import Path

# The dev image and the api container hold `tests` but no `scripts/` or repo-root `docs/`.
REPO_ROOT = Path(__file__).resolve().parents[3]
IN_CHECKOUT = (REPO_ROOT / "Makefile").is_file()
