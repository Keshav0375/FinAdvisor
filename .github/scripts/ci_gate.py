"""Path detection and gate results for the PR workflows (E2-T3, arch 14.3.1).

ci_gate.py changed: writes run=true|false to GITHUB_OUTPUT (needs a checkout with fetch-depth: 0).
ci_gate.py results: reads NEEDS (toJSON(needs)) and exits 0 only if the gate may pass.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping

BACKEND = ("backend/", "docs/contracts/", "prompts/", "eval/", "warehouse/")


def needs_run(paths: list[str]) -> bool:
    """False only if every path is surely outside the backend; an empty list runs the jobs."""
    return not paths or any(
        p.startswith(BACKEND) or not (p.startswith(("frontend/", "docs/")) or p.endswith(".md"))
        for p in paths
    )


def changed(env: Mapping[str, str]) -> None:
    run = True
    if env.get("GITHUB_EVENT_NAME") == "pull_request":
        # --no-renames: a move out of backend/ must still show the old path.
        diff = subprocess.run(
            [
                "git",
                "diff",
                "--name-only",
                "--no-renames",
                "-z",
                f"origin/{env['GITHUB_BASE_REF']}...HEAD",
            ],
            stdout=subprocess.PIPE,
            text=True,
            check=True,
        ).stdout
        run = needs_run([p for p in diff.split("\0") if p])
    with open(env["GITHUB_OUTPUT"], "a") as output:
        output.write(f"run={'true' if run else 'false'}\n")


def results(env: Mapping[str, str]) -> bool:
    needs = json.loads(env.get("NEEDS") or "{}")
    changes = needs.get("changes")
    if changes and changes["result"] != "success":
        print(f"changes: {changes['result']}")
        return False
    may_skip = bool(changes) and changes.get("outputs", {}).get("run") == "false"
    jobs = {job: need["result"] for job, need in needs.items() if job != "changes"}
    bad = {
        job: result
        for job, result in jobs.items()
        if not (result == "success" or (result == "skipped" and may_skip))
    }
    for job, result in bad.items():
        print(f"{job}: {result}")
    return bool(jobs) and not bad


def main(argv: list[str]) -> int:
    if argv == ["changed"]:
        changed(os.environ)
        return 0
    if argv == ["results"]:
        return 0 if results(os.environ) else 1
    print("usage: ci_gate.py changed|results", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
