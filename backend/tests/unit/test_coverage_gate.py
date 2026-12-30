"""scripts/coverage_gate.sh in a temporary repo with the real pyproject. No network."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.spikes import IN_CHECKOUT, REPO_ROOT

pytestmark = pytest.mark.skipif(
    not IN_CHECKOUT or shutil.which("git") is None or shutil.which("bash") is None,
    reason="needs the repo checkout with git and bash",
)

SUITES = ("unit", "integration")


def _assignments(count: int, indent: str = "") -> str:
    return "".join(f"{indent}x{i} = {i}\n" for i in range(count))


def _run(repo: Path, cwd: str, *cmd: str) -> subprocess.CompletedProcess[str]:
    # Never all of os.environ: the CI job's COVERAGE_FILE would redirect the inner run.
    env = {
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(repo.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    return subprocess.run(
        list(cmd), cwd=repo / cwd, env=env, capture_output=True, text=True, check=False
    )


def _git(repo: Path, *args: str) -> None:
    identity = ("-c", "user.email=t@t.invalid", "-c", "user.name=t", "-c", "commit.gpgsign=false")
    result = _run(repo, ".", "git", *identity, *args)
    assert result.returncode == 0, result.stderr


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "c")


def _make_repo(tmp_path: Path, mod: str, unit: str = "", integration: str = "") -> Path:
    repo = tmp_path / "repo"
    for name in ("backend/pyproject.toml", "backend/scripts/coverage_gate.sh"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / name, repo / name)
    (repo / "backend/src").mkdir()
    (repo / "backend/src/__init__.py").touch()
    (repo / "backend/src/mod.py").write_text(mod)
    for suite, calls in zip(SUITES, (unit, integration), strict=True):
        (repo / f"backend/{suite}_driver.py").write_text(f"from src import mod\n{calls}")
    _git(repo, "init", "-q")
    return repo


def _set_base(repo: Path) -> None:
    _git(repo, "update-ref", "refs/remotes/origin/master", "HEAD")


def _measure(repo: Path, *suites: str) -> None:
    for suite in suites:
        cmd = ("-m", "coverage", "run", f"--data-file=.coverage.{suite}", f"{suite}_driver.py")
        result = _run(repo, "backend", sys.executable, *cmd)
        assert result.returncode == 0, result.stderr


def _gate(repo: Path, *args: str) -> tuple[int, str]:
    result = _run(repo, ".", "bash", "backend/scripts/coverage_gate.sh", *args)
    return result.returncode, result.stdout + result.stderr


def test_combine_counts_both_jobs(tmp_path: Path) -> None:
    mod = "".join(f"def {suite}_path():\n" + _assignments(20, "    ") for suite in SUITES)
    repo = _make_repo(tmp_path, mod, "mod.unit_path()\n", "mod.integration_path()\n")
    _commit(repo)
    _measure(repo, *SUITES)
    for suite in SUITES:
        alone = _run(
            repo, "backend", sys.executable, "-m", "coverage", "report",
            f"--data-file=.coverage.{suite}",
        )  # fmt: skip
        assert alone.returncode == 2, alone.stdout + alone.stderr
    code, out = _gate(repo)
    assert code == 0, out


def test_total_below_limit_fails(tmp_path: Path) -> None:
    # 39 of 49 statements = 79.59%, which only `precision = 2` keeps below 80.
    repo = _make_repo(tmp_path, _assignments(38) + "def never():\n" + _assignments(10, "    "))
    _commit(repo)
    _measure(repo, *SUITES)
    code, out = _gate(repo)
    assert code == 2, out
    assert "79.59" in out


def test_uncovered_changed_lines_fail(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, _assignments(40))
    _commit(repo)
    _set_base(repo)
    with (repo / "backend/src/mod.py").open("a") as mod:
        mod.write("def added(x):\n    y = x + 1\n    z = y + 1\n    return z\n")
    _commit(repo)
    _measure(repo, *SUITES)
    code, out = _gate(repo, "origin/master")
    assert code == 1, out
    assert "93.18" in out  # the total passed, so the changed lines are what failed
    assert "Missing lines" in out
    assert "src/mod.py" in out
    assert "No lines with coverage information" not in out


def test_missing_data_file_fails(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, _assignments(5))
    _commit(repo)
    _measure(repo, "unit")
    code, out = _gate(repo)
    assert code != 0, out
    assert ".coverage.integration" in out


def test_changed_file_missing_from_report_fails(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, _assignments(5))
    pyproject = repo / "backend/pyproject.toml"
    section = "[tool.coverage.run]\n"
    text = pyproject.read_text()
    assert section in text
    pyproject.write_text(text.replace(section, section + 'omit = ["*/skipped.py"]\n'))
    _commit(repo)
    _set_base(repo)
    (repo / "backend/src/skipped.py").write_text("x = 1\n")
    _commit(repo)
    _measure(repo, *SUITES)
    code, out = _gate(repo, "origin/master")
    assert code == 1, out
    assert "src/skipped.py is not in coverage.xml" in out
