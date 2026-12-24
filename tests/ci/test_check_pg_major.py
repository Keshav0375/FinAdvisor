"""Tests for scripts/check_pg_major.sh (E0-T13, ADR-027).

The script compares the Postgres major of the CI service container with ci/pg_major and checks that
the compose file and the workflow use the same pgvector image for that major. A stub `psql` stands
in for the database: it prints the value of STUB_VERSION_NUM, or fails when STUB_PSQL_FAIL is set.
Stdlib only, so CI runs it with `python -m unittest` before any dependency is installed.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_pg_major.sh"

IMAGE_17 = "pgvector/pgvector:0.8.5-pg17"
IMAGE_18 = "pgvector/pgvector:0.8.5-pg18"

STUB_PSQL = """#!/usr/bin/env bash
[ -z "${STUB_PSQL_FAIL:-}" ] || { echo "psql: connection refused" >&2; exit 2; }
echo "${STUB_VERSION_NUM}"
"""


class CheckPgMajorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.psql = self.dir / "psql"
        self.psql.write_text(STUB_PSQL)
        self.psql.chmod(self.psql.stat().st_mode | stat.S_IXUSR)
        self.major_file = self.dir / "pg_major"
        self.major_file.write_text("17\n")
        self.compose = self.dir / "docker-compose.yml"
        self.workflow = self.dir / "ci.yml"
        self.write_images(compose=IMAGE_17, workflow=IMAGE_17)

    def write_images(self, *, compose: str, workflow: str) -> None:
        self.compose.write_text(f"services:\n  postgres:\n    image: {compose}\n")
        self.workflow.write_text(f"services:\n  postgres:\n    image: {workflow}\n")

    def run_script(self, version_num: str = "170006", **extra: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": os.environ["PATH"],
            "PSQL": str(self.psql),
            "PG_MAJOR_FILE": str(self.major_file),
            "CHECK_COMPOSE_FILE": str(self.compose),
            "CHECK_WORKFLOW_FILE": str(self.workflow),
            "STUB_VERSION_NUM": version_num,
            **extra,
        }
        return subprocess.run(
            ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False
        )

    def test_major_17_passes(self) -> None:
        result = self.run_script("170006")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("17", result.stdout)

    def test_major_16_fails(self) -> None:
        result = self.run_script("160009")
        self.assertEqual(result.returncode, 1)
        self.assertIn("16", result.stderr)

    def test_major_18_fails(self) -> None:
        result = self.run_script("180001")
        self.assertEqual(result.returncode, 1)
        self.assertIn("18", result.stderr)

    def test_workflow_image_pg18_fails(self) -> None:
        self.write_images(compose=IMAGE_17, workflow=IMAGE_18)
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn("workflow", result.stderr)

    def test_compose_image_pg18_fails(self) -> None:
        self.write_images(compose=IMAGE_18, workflow=IMAGE_17)
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn("compose", result.stderr)

    def test_images_that_differ_in_pgvector_version_fail(self) -> None:
        self.write_images(compose=IMAGE_17, workflow="pgvector/pgvector:0.8.6-pg17")
        result = self.run_script()
        self.assertEqual(result.returncode, 1)
        self.assertIn("differ", result.stderr)

    def test_two_images_in_one_file_fail(self) -> None:
        self.workflow.write_text(f"image: {IMAGE_17}\nother: {IMAGE_18}\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 1)

    def test_expected_major_follows_the_file(self) -> None:
        self.major_file.write_text("18\n")
        self.write_images(compose=IMAGE_18, workflow=IMAGE_18)
        self.assertEqual(self.run_script("180001").returncode, 0)
        self.assertEqual(self.run_script("170006").returncode, 1)

    def test_missing_major_file_is_a_usage_error(self) -> None:
        self.major_file.unlink()
        result = self.run_script()
        self.assertEqual(result.returncode, 2)
        self.assertIn("pg_major", result.stderr)

    def test_bad_major_file_is_a_usage_error(self) -> None:
        self.major_file.write_text("sixteen\n")
        self.assertEqual(self.run_script().returncode, 2)

    def test_missing_image_in_workflow_is_a_usage_error(self) -> None:
        self.workflow.write_text("services: {}\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 2)

    def test_psql_failure_is_a_usage_error(self) -> None:
        result = self.run_script(STUB_PSQL_FAIL="1")
        self.assertEqual(result.returncode, 2)

    def test_non_numeric_version_is_a_usage_error(self) -> None:
        self.assertEqual(self.run_script("sixteen").returncode, 2)

    def test_db_env_maps_to_libpq_env(self) -> None:
        recorder = self.dir / "psql_env"
        recorder.write_text(
            '#!/usr/bin/env bash\necho "$PGHOST $PGPORT $PGUSER $PGDATABASE $PGPASSWORD"'
            f' > "{self.dir}/seen"\necho 170006\n'
        )
        recorder.chmod(recorder.stat().st_mode | stat.S_IXUSR)
        result = self.run_script(
            PSQL=str(recorder),
            DB_HOST="db.example.test",
            DB_PORT="6543",
            DB_USER="u1",
            DB_NAME="n1",
            DB_PASSWORD="p1",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dir / "seen").read_text().strip(), "db.example.test 6543 u1 n1 p1")


class RepoFilesTest(unittest.TestCase):
    def test_expected_major_file_holds_17(self) -> None:
        self.assertEqual((ROOT / "ci" / "pg_major").read_text().strip(), "17")


if __name__ == "__main__":
    unittest.main()
