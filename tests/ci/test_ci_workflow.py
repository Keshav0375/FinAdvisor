"""Policy tests for .github/workflows/ci-backend.yml, ci-security.yml, ci-compose.yml and
ci-kong.yml (E0-T13, E2-T3, E2-T5).

Text-level checks with the standard library only (no YAML parser is installed before the backend
install step). They pin what the ticket requires: read-only token, SHA-pinned actions, lockfile
installs, the job list, one postgres image across compose and workflow, and one throwaway
password expression in the service block and the job env.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"


def _read(name: str) -> str:
    """Empty text for a missing file, so each test fails on its own assertion, not on import."""
    path = WORKFLOWS / name
    return path.read_text() if path.is_file() else ""


BACKEND = _read("ci-backend.yml")
SECURITY = _read("ci-security.yml")
COMPOSE = _read("ci-compose.yml")
KONG = _read("ci-kong.yml")
FILES = (BACKEND, SECURITY, COMPOSE, KONG)
ALL = "\n".join(FILES)

MOVED_JOBS = (
    "backend-static",
    "backend-unit",
    "backend-integration",
    "compose",
    "pip-audit",
    "gitleaks",
    "trivy",
)
GATES = ("backend-gate", "security-gate", "compose-gate", "kong-gate")
JOBS = MOVED_JOBS + GATES + ("kong-config", "kong-integration", "kong-plugin")


def job_block(name: str) -> str:
    """Text of one top-level job: from its key to the next job key or the end of the file."""
    pattern = rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z][a-z0-9-]*:\n|\Z)"
    for text in FILES:  # one file at a time: in joined text a last job runs into the next file
        match = re.search(pattern, text, re.M | re.S)
        if match is not None:
            return match.group(1)
    raise AssertionError(f"job {name} not found in ci-backend, ci-security, ci-compose or ci-kong")


class WorkflowPolicyTest(unittest.TestCase):
    def test_triggers_are_pull_request_and_push_to_main_and_master(self) -> None:
        branches = r"    branches: \[main, master\]\n"
        for number, text in enumerate(FILES):
            with self.subTest(file=number):
                self.assertRegex(text, rf"(?m)^on:\n  pull_request:\n{branches}  push:\n{branches}")
        self.assertRegex(SECURITY, r'(?m)^  schedule:\n    - cron: "\d+ \d+ \* \* \d"')

    def test_top_level_permissions_are_read_only(self) -> None:
        for number, text in enumerate(FILES):
            with self.subTest(file=number):
                self.assertRegex(text, r"(?m)^permissions:\n  contents: read\n")
                self.assertNotRegex(text, r"(?m)^\s+permissions:\s*write-all")
                self.assertNotRegex(text, r"(?m): write\s*$")

    def test_concurrency_cancels_superseded_pull_request_runs(self) -> None:
        for number, text in enumerate(FILES):
            with self.subTest(file=number):
                self.assertRegex(
                    text, r"(?m)^concurrency:\n  group: .*\n  cancel-in-progress: .*pull_request"
                )

    def test_every_job_is_present(self) -> None:
        for name in JOBS:
            job_block(name)
        self.assertFalse((WORKFLOWS / "ci.yml").exists())

    def test_removed_v2_jobs_stay_out(self) -> None:
        self.assertNotRegex(ALL, r"(?m)^  (frontend|stub-chat-api|terraform-edge):")

    def test_every_job_has_a_timeout(self) -> None:
        for name in JOBS:
            self.assertIn("timeout-minutes:", job_block(name), name)

    def test_every_uses_is_pinned_to_a_full_sha_with_a_tag_comment(self) -> None:
        uses = re.findall(r"^\s*(?:-\s+)?uses:\s*(\S.*)$", ALL, re.M)
        self.assertGreaterEqual(len(uses), 6)
        for line in uses:
            self.assertRegex(line, r"^[\w./-]+@[0-9a-f]{40} # v\d+(\.\d+){1,2}$", line)

    def test_installs_come_from_lock_files(self) -> None:
        self.assertNotRegex(ALL, r"pip install -e")
        self.assertNotIn("poetry install --no-root", ALL)
        for name in ("backend-static", "backend-unit", "backend-integration", "backend-coverage"):
            block = job_block(name)
            self.assertIn("poetry check --lock", block, name)
            self.assertIn("poetry install --with dev --no-interaction", block, name)
        self.assertNotRegex(ALL, r"npm (ci|install|i)\b")

    def test_no_dev_extra_anywhere_under_github(self) -> None:
        for path in (ROOT / ".github").rglob("*"):
            if path.is_file():
                self.assertNotIn(".[dev]", path.read_text(), str(path))

    def test_eval_gate_workflow_is_gone(self) -> None:
        self.assertFalse((WORKFLOWS / "eval-gate.yml").exists())

    def test_static_job_runs_model_check_and_tooling(self) -> None:
        block = job_block("backend-static")
        for command in (
            "ruff check .",
            "ruff format --check .",
            "mypy src/",
            "python -m src.model_lifecycle",
            "python scripts/fit_gate.py --check",
            "python scripts/check_gate_committed.py",
            "scripts/check_no_litellm.sh",
            "tests/unit/test_import_rules.py",
        ):
            self.assertIn(command, block)
        self.assertNotRegex(block, r"(ANSWER|DEGRADE|AUX|OFFLINE)_MODEL")

    def test_unit_job_excludes_integration(self) -> None:
        self.assertIn('pytest -m "not integration"', job_block("backend-unit"))

    def test_integration_job_requires_services_and_checks_skips_and_major(self) -> None:
        block = job_block("backend-integration")
        for needle in (
            'REQUIRE_SERVICES: "1"',
            "postgresql-client-17",
            "scripts/check_pg_major.sh",
            "python -m src.entrypoint jobs migrate",
            "pytest -m integration",
            "scripts/check_no_skips.sh",
            "set -o pipefail",
            "apache/kafka:4.4.0",
            "--health-cmd",
        ):
            self.assertIn(needle, block)
        self.assertLess(block.index("scripts/check_pg_major.sh"), block.index("pytest -m integration"))
        self.assertLess(block.index("jobs migrate"), block.index("pytest -m integration"))

    def test_postgres_image_matches_compose_and_major_file(self) -> None:
        compose = (ROOT / "docker-compose.yml").read_text()
        pattern = r"pgvector/pgvector:[A-Za-z0-9._-]+"
        self.assertEqual(set(re.findall(pattern, ALL)), set(re.findall(pattern, compose)))
        major = (ROOT / "ci" / "pg_major").read_text().strip()
        for image in re.findall(pattern, ALL):
            self.assertTrue(image.endswith(f"-pg{major}"), image)

    def test_integration_password_expression_is_the_same_in_service_and_env(self) -> None:
        block = job_block("backend-integration")
        service = re.search(r"POSTGRES_PASSWORD: (.+)", block)
        env = re.search(r"DB_PASSWORD: (.+)", block)
        self.assertIsNotNone(service)
        self.assertIsNotNone(env)
        assert service is not None and env is not None
        self.assertEqual(service.group(1), env.group(1))
        self.assertIn("${{ github.run_id }}", service.group(1))
        user = re.search(r"POSTGRES_USER: (\S+)", block)
        self.assertIsNotNone(user)
        assert user is not None
        self.assertRegex(block, rf"DB_USER: {re.escape(user.group(1))}\b")

    def test_no_secrets_context_and_no_gitleaks_ignore(self) -> None:
        self.assertIsNone(re.search(r"\$\{\{\s*secrets\.", ALL))
        self.assertFalse((ROOT / ".gitleaksignore").exists())

    def test_security_jobs_fail_on_a_finding_and_scan_what_the_ticket_names(self) -> None:
        self.assertIn("pip-audit -r", job_block("pip-audit"))
        self.assertIn("--strict", job_block("pip-audit"))
        self.assertIn("--without-hashes", job_block("pip-audit"))
        for vuln in re.findall(r"--ignore-vuln (\S+)", SECURITY):
            self.assertRegex(SECURITY, rf"#\s+{vuln} \S+ \(", vuln)
        self.assertIn("expire 2027-", job_block("pip-audit"))
        block = job_block("gitleaks")
        self.assertIn("fetch-depth: 0", block)
        self.assertIn("git --log-opts=HEAD --config .gitleaks.toml", block)
        self.assertNotIn("--exit-code 0", block)
        block = job_block("trivy")
        self.assertEqual(block.count("--severity HIGH,CRITICAL --exit-code 1 --ignore-unfixed"), 3)
        for needle in (" fs ", "--target runtime"):
            self.assertIn(needle, block)

    def test_gitleaks_config_extends_the_defaults(self) -> None:
        self.assertRegex((ROOT / ".gitleaks.toml").read_text(), r"(?m)^\[extend\]\nuseDefault = true$")

    def test_trivy_ignore_entries_have_an_expiry_and_a_reason(self) -> None:
        for block in (ROOT / ".trivyignore").read_text().split("\n\n"):
            lines = [line for line in block.splitlines() if line]
            found = [line for line in lines if not line.startswith("#")]
            if found:
                self.assertTrue(lines[0].startswith("#"), f"entry without a reason: {found[0]}")
            for line in found:
                self.assertRegex(line, r"^[A-Z][A-Za-z0-9-]+ exp:20\d\d-\d\d-\d\d$", line)

    def test_compose_teardown_names_the_compose_file(self) -> None:
        block = job_block("compose")
        self.assertEqual(block.count("docker compose -f docker-compose.yml"), 2)

    def test_move_has_no_path_skip(self) -> None:
        """PR 1 of the split (E2-T3): every moved job always runs."""
        for name in MOVED_JOBS:
            self.assertNotRegex(job_block(name), r"(?m)^    (needs|if):", name)
        moved = "\n".join((BACKEND, SECURITY, COMPOSE))
        self.assertNotRegex(moved, r"(?m)^  changes:")
        self.assertNotIn("needs.changes", moved)

    def test_trivy_scans_kong_image(self) -> None:
        block = job_block("trivy")
        not_comment = r"(?m)^(?![ \t]*#).*"
        self.assertRegex(block, not_comment + r"docker build -t finadvisor-kong:scan kong$")
        self.assertRegex(
            block,
            not_comment
            + r" image --severity HIGH,CRITICAL --exit-code 1 --ignore-unfixed finadvisor-kong:scan$",
        )

    def test_kong_jobs_run_the_checks(self) -> None:
        block = job_block("kong-config")
        self.assertRegex(block, r"(?m)^    runs-on: ubuntu-24\.04-arm$")
        for job, command in (
            ("kong-config", 'python -m unittest discover -s tests/kong -p "test_*.py"'),
            ("kong-config", "bash tests/kong/check_kong.sh config"),
            ("kong-integration", "bash tests/kong/check_kong.sh http"),
        ):
            self.assertRegex(job_block(job), rf"(?m)^      - run: {re.escape(command)}$")

    def test_valkey_image_is_digest_pinned_and_matches_compose(self) -> None:
        pattern = r"image: (valkey/valkey:[\w.-]+@sha256:[0-9a-f]{64})"
        compose = re.findall(pattern, (ROOT / "docker-compose.yml").read_text())
        self.assertEqual(len(compose), 1)
        self.assertEqual(re.findall(pattern, job_block("backend-integration")), compose)


if __name__ == "__main__":
    unittest.main()
