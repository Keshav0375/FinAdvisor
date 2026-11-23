"""Tests for scripts/check_no_skips.sh (E0-T13): the integration job fails when pytest skipped."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_no_skips.sh"


class CheckNoSkipsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.log = Path(self._tmp.name) / "pytest.log"

    def run_script(self, text: str | None) -> subprocess.CompletedProcess[str]:
        if text is not None:
            self.log.write_text(text)
        return subprocess.run(
            ["bash", str(SCRIPT), str(self.log)], capture_output=True, text=True, check=False
        )

    def test_all_passed_exits_0(self) -> None:
        result = self.run_script("test_a PASSED\n====== 31 passed, 250 deselected in 12.3s ======\n")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_quiet_summary_exits_0(self) -> None:
        self.assertEqual(self.run_script("..\n31 passed in 5.20s\n").returncode, 0)

    def test_skipped_exits_1(self) -> None:
        result = self.run_script("====== 30 passed, 1 skipped in 12.3s ======\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("skipped", result.stderr)

    def test_skip_word_in_test_name_does_not_fail(self) -> None:
        text = "test_skipped_is_reported PASSED\n====== 5 passed in 1.0s ======\n"
        self.assertEqual(self.run_script(text).returncode, 0)

    def test_failed_exits_1(self) -> None:
        self.assertEqual(self.run_script("== 1 failed, 2 passed in 1s ==\n").returncode, 1)

    def test_error_exits_1(self) -> None:
        self.assertEqual(self.run_script("== 2 passed, 1 error in 1s ==\n").returncode, 1)

    def test_no_tests_ran_exits_1(self) -> None:
        self.assertEqual(self.run_script("== no tests ran in 0.1s ==\n").returncode, 1)

    def test_empty_log_exits_1(self) -> None:
        self.assertEqual(self.run_script("").returncode, 1)

    def test_missing_log_exits_2(self) -> None:
        self.assertEqual(self.run_script(None).returncode, 2)

    def test_missing_argument_exits_2(self) -> None:
        result = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
