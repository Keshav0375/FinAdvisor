"""Branch rules of `master` and `main` (E2-T3, arch 16.4 step 15; E7-T4 takes them over).

Run by hand with the owner's `gh` login: python3 .github/scripts/branch_rules.py
One PUT per branch replaces the protection. Both branches are read before the first PUT.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

REPO = "Keshav0375/FinAdvisor"
# Later gates are added here. `main` leaves out ticket-title because pr-ticket.yml runs only for
# PRs into master.
REQUIRED_CHECKS = ("ticket-title", "backend-gate", "security-gate", "compose-gate", "kong-gate")


def protection_path(branch: str) -> str:
    return f"repos/{REPO}/branches/{branch}/protection"


def present(branch: str) -> dict[str, Any]:
    result = subprocess.run(
        ["gh", "api", protection_path(branch)], capture_output=True, text=True, check=False
    )
    if result.returncode == 0:
        return json.loads(result.stdout)
    if "Branch not protected (HTTP 404)" in result.stderr:
        return {}
    sys.exit(f"cannot read the protection of {branch}: {result.stderr.strip()}")


def payload(branch: str, current: dict[str, Any]) -> dict[str, Any]:
    if current.get("restrictions"):
        sys.exit(f"{branch} has push restrictions, which this script would drop; nothing changed")
    reviews = current.get("required_pull_request_reviews") or {}
    kept_reviews = (
        "dismiss_stale_reviews",
        "require_code_owner_reviews",
        "require_last_push_approval",
    )
    kept_flags = (
        "required_linear_history",
        "block_creations",
        "required_conversation_resolution",
        "lock_branch",
        "allow_fork_syncing",
    )
    return {
        "required_status_checks": {
            "strict": (current.get("required_status_checks") or {}).get("strict", False),
            "contexts": [c for c in REQUIRED_CHECKS if branch == "master" or c != "ticket-title"],
        },
        "enforce_admins": True,
        "required_pull_request_reviews": {
            "required_approving_review_count": 0,
            **{key: reviews[key] for key in kept_reviews if key in reviews},
        },
        "restrictions": None,
        "allow_force_pushes": False,
        "allow_deletions": False,
        **{key: (current.get(key) or {}).get("enabled", False) for key in kept_flags},
    }


def main() -> None:
    bodies = {branch: payload(branch, present(branch)) for branch in ("master", "main")}
    for branch, body in bodies.items():
        result = subprocess.run(
            ["gh", "api", "--method", "PUT", protection_path(branch), "--input", "-"],
            input=json.dumps(body),
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            sys.exit(f"cannot set the protection of {branch}: {result.stderr.strip()}")
        print(f"{branch}: {result.stdout.strip()}")


if __name__ == "__main__":
    main()
