"""Tests of .github/scripts/branch_rules.py (E2-T3). `gh` is a stub; no network.

PATH holds only the stub folder and HOME and GH_CONFIG_DIR are empty, so the real `gh` and the
owner's login cannot be reached.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github" / "scripts" / "branch_rules.py"
BASE_ENV = {k: os.environ[k] for k in ("LD_LIBRARY_PATH",) if k in os.environ}
GATES = ["backend-gate", "security-gate", "compose-gate"]

STUB_GH = f"""#!{sys.executable}
import json, os, sys

argv = sys.argv[1:]
stdin = sys.stdin.read() if "--input" in argv else None
with open(os.environ["GH_LOG"], "a") as log:
    log.write(json.dumps({{"argv": argv, "stdin": stdin}}) + "\\n")
if "PUT" in argv:
    print(stdin)
    sys.exit(0)
path = next(a for a in argv if a.startswith("repos/"))
reply = json.loads(os.environ["GH_REPLIES"])[path.split("/")[-2]]
print(json.dumps(reply["body"]))
if "error" in reply:
    print(reply["error"], file=sys.stderr)
    sys.exit(1)
"""

# `master` protection as read on 2026-12-30, with two values flipped to prove they are kept.
MASTER = {
    "required_status_checks": {
        "strict": True,
        "contexts": ["compose", "ticket-title", "backend-static", "backend-unit",
                     "backend-integration", "pip-audit", "gitleaks", "trivy"],
    },
    "enforce_admins": {"enabled": False},
    "required_signatures": {"enabled": False},
    "required_linear_history": {"enabled": False},
    "allow_force_pushes": {"enabled": False},
    "allow_deletions": {"enabled": False},
    "block_creations": {"enabled": False},
    "required_conversation_resolution": {"enabled": True},
    "lock_branch": {"enabled": False},
    "allow_fork_syncing": {"enabled": False},
}
NOT_PROTECTED = {
    "body": {"message": "Branch not protected", "status": "404"},
    "error": "gh: Branch not protected (HTTP 404)",
}
REPLIES = {"master": {"body": MASTER}, "main": NOT_PROTECTED}


def protection_path(branch: str) -> str:
    return f"repos/Keshav0375/FinAdvisor/branches/{branch}/protection"


class BranchRulesTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(STUB_GH)
        gh.chmod(0o755)
        self.log = self.dir / "gh.log"

    def run_script(self, replies: dict) -> tuple[subprocess.CompletedProcess[str], list[dict]]:
        self.assertTrue(SCRIPT.is_file(), ".github/scripts/branch_rules.py is missing")
        self.log.write_text("")
        env = {
            **BASE_ENV,
            "PATH": str(self.bin),
            "HOME": str(self.dir),
            "GH_CONFIG_DIR": str(self.dir),
            "GH_LOG": str(self.log),
            "GH_REPLIES": json.dumps(replies),
        }
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return result, [json.loads(line) for line in self.log.read_text().splitlines()]

    def put_body(self, branch: str) -> dict:
        result, calls = self.run_script(REPLIES)
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = ["api", "--method", "PUT", protection_path(branch), "--input", "-"]
        puts = [c for c in calls if c["argv"] == argv]
        self.assertEqual(len(puts), 1, calls)
        return json.loads(puts[0]["stdin"])

    def test_payload_master(self) -> None:
        self.assertEqual(
            self.put_body("master"),
            {
                "required_status_checks": {"strict": True, "contexts": ["ticket-title", *GATES]},
                "enforce_admins": True,
                "required_pull_request_reviews": {"required_approving_review_count": 0},
                "restrictions": None,
                "allow_force_pushes": False,
                "allow_deletions": False,
                "required_linear_history": False,
                "block_creations": False,
                "required_conversation_resolution": True,
                "lock_branch": False,
                "allow_fork_syncing": False,
            },
        )

    def test_payload_main_has_no_ticket_title(self) -> None:
        body = self.put_body("main")
        self.assertEqual(body["required_status_checks"], {"strict": False, "contexts": GATES})
        self.assertIs(body["enforce_admins"], True)
        self.assertEqual(body["required_pull_request_reviews"], {"required_approving_review_count": 0})

    def test_unexpected_get_stops_before_any_put(self) -> None:
        server_error = {"body": {"message": "Server Error"}, "error": "gh: Server Error (HTTP 500)"}
        restricted = {"body": {**MASTER, "restrictions": {"users": [], "teams": [], "apps": []}}}
        for label, replies in (
            ("500 on main", {**REPLIES, "main": server_error}),
            ("restrictions on master", {**REPLIES, "master": restricted}),
        ):
            with self.subTest(label):
                result, calls = self.run_script(replies)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(calls, "the script never called gh")
                self.assertEqual([c for c in calls if "PUT" in c["argv"]], [])

    def test_required_checks_are_job_ids(self) -> None:
        self.assertTrue(SCRIPT.is_file(), ".github/scripts/branch_rules.py is missing")
        spec = importlib.util.spec_from_file_location("branch_rules", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        # No .pyc under .github (test_ci_workflow reads it as text); the stub PATH holds even if
        # the script lost its __main__ guard.
        env = {"PATH": str(self.bin), "HOME": str(self.dir), "GH_CONFIG_DIR": str(self.dir),
               "GH_LOG": str(self.log), "GH_REPLIES": json.dumps(REPLIES)}
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(module)

        blocks: dict[str, str] = {}
        for path in (ROOT / ".github" / "workflows").glob("*.yml"):
            body = path.read_text().split("\njobs:\n", 1)[-1]
            parts = re.split(r"(?m)^  ([A-Za-z0-9_-]+):[ \t]*\n", body)
            blocks.update(zip(parts[1::2], parts[2::2]))
        self.assertTrue(module.REQUIRED_CHECKS)
        for check in module.REQUIRED_CHECKS:
            with self.subTest(check):
                self.assertIn(check, blocks)
                self.assertNotRegex(blocks[check], r"(?m)^    name:")


if __name__ == "__main__":
    unittest.main()
