"""Rules for the GitHub workflows and for .github/scripts/ci_gate.py (E2-T3, arch 14.3.1).

Text checks only, no YAML parser. Each rule returns a list of problems, so it runs on the real
files and on bad samples.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
CI_GATE = ROOT / ".github" / "scripts" / "ci_gate.py"
NEW_FILES = {"ci-backend.yml", "ci-security.yml", "ci-compose.yml", "ci-kong.yml"}
# Never the whole os.environ: these tests run inside a GitHub job with a real GITHUB_OUTPUT.
BASE_ENV = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ}
SHA = "11bd71901bbe5b1630ceea73d27597364c9af683"

GOOD = f"""name: ci-x
on:
  pull_request:
    branches: [main, master]
  push:
    branches: [main, master]
permissions:
  contents: read
concurrency:
  group: x-${{{{ github.ref }}}}
jobs:
  work:
    runs-on: ubuntu-24.04
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@{SHA} # v4.2.2
  other:
    runs-on: ubuntu-24.04
    timeout-minutes: 5
    steps:
      - run: true
  x-gate:
    if: always()
    needs: [work, other]
    runs-on: ubuntu-24.04
    timeout-minutes: 5
    steps:
      - env:
          NEEDS: ${{{{ toJSON(needs) }}}}
        run: python3 .github/scripts/ci_gate.py results
"""


def workflow_texts() -> dict[str, str]:
    return {p.name: p.read_text() for p in sorted(WORKFLOWS.iterdir()) if p.suffix in (".yml", ".yaml")}


def jobs(text: str) -> dict[str, str]:
    body = re.split(r"(?m)^jobs:\n", text, maxsplit=1)[-1]
    # Any line at indent 2 that is not a comment is a job key, however YAML lets it be written.
    parts = re.split(r"(?m)^  ([^ #\n][^:\n]*):.*\n", body)
    return {key.strip(" \t\"'"): block for key, block in zip(parts[1::2], parts[2::2], strict=True)}


def shown_name(job_id: str, block: str) -> str:
    match = re.search(r"(?m)^    name:[ \t]*(.+?)[ \t]*$", block)
    return match.group(1).strip("\"'") if match else job_id


def gate_problems(text: str) -> list[str]:
    found = jobs(text)
    gates = [job for job in found if job.endswith("-gate")]
    if len(gates) != 1:
        return [f"expected one gate job, found {gates}"]
    block = found[gates[0]]
    problems = []
    if not re.search(r"(?m)^    if: always\(\)$", block):
        problems.append("gate has no if: always()")
    if "continue-on-error" in text:
        problems.append("continue-on-error can pass off a failed job as a success")
    if "||" in block:
        problems.append("gate can hide a failure with ||")
    if re.search(r"\bif[\"']?[ \t]*:", block.replace("    if: always()\n", "", 1)):
        problems.append("gate has a condition besides if: always()")
    needs = re.search(r"(?m)^    needs: \[([^\]]*)\]$", block)
    listed = {n.strip() for n in needs.group(1).split(",")} if needs else set()
    if listed != set(found) - set(gates):
        problems.append(f"gate needs {sorted(listed)}, jobs are {sorted(set(found) - set(gates))}")
    for needle in ("NEEDS: ${{ toJSON(needs) }}", "ci_gate.py results"):
        if needle not in block:
            problems.append(f"gate lacks {needle}")
    return problems


def path_filter_problems(text: str) -> list[str]:
    on = re.search(r"(?m)^on:.*(?:\n(?:[ \t#].*)?)*", text)
    if on is None:
        return ["no on: block"]
    return [m.group(0).strip() for m in re.finditer(r"(?m)^[ \t]+paths(-ignore)?:", on.group(0))]


# shortcut: reusable-workflow call jobs (no timeout-minutes, local ./ uses) are not exempt;
# exempt them when E7 adds the first one
def basics_problems(filename: str, text: str) -> list[str]:
    problems = []
    permissions = re.search(r"(?m)^permissions:[ \t]*\n((?:[ \t]+.*\n)+)", text)
    if permissions is None:
        problems.append("no top-level permissions block")
    elif filename != "pr-ticket.yml" and re.search(r":[ \t]*write\b", permissions.group(1)):
        problems.append("top-level permissions can write")
    if "write-all" in text:
        problems.append("write-all")
    if not re.search(r"(?m)^concurrency:\n  group: \S", text):
        problems.append("no concurrency group")
    found = jobs(text)
    if not found:
        problems.append("no jobs found")
    for job, block in found.items():
        if not re.search(r"(?m)^    timeout-minutes:", block):
            problems.append(f"job {job} has no timeout-minutes")
    for use in re.findall(r"(?m)^\s*(?:-\s+)?uses:\s*(\S.*)$", text):
        if not re.fullmatch(r"[\w./-]+@[0-9a-f]{40} # v\d+(\.\d+){1,2}", use):
            problems.append(f"not pinned: {use}")
    return problems


# shortcut: matches file names only; a dispatch by workflow name is not seen
def deploy_problems(filename: str, text: str) -> list[str]:
    code = re.sub(r"(?m)(^|\s)#.*$", "", text)
    if filename.startswith(("deploy-", "_deploy")):
        banned = r"(?<![\w-])(index|eval-run)\.yml"
    elif filename in ("index.yml", "eval-run.yml"):
        banned = r"(?<![\w-])(deploy-|_deploy)[\w-]*\.yml"
    else:
        return []
    return [f"{filename} calls {m.group(0)}" for m in re.finditer(banned, code)]


def changes_name_problems(filename: str, text: str) -> list[str]:
    block = jobs(text).get("changes")
    if block is None:
        return []
    want = f"{Path(filename).stem.removeprefix('ci-')}-changes"
    got = shown_name("changes", block)
    return [] if got == want else [f"{filename}: changes job shown as {got}, not {want}"]


def duplicate_names(texts: dict[str, str]) -> list[str]:
    names = [shown_name(j, b) for text in texts.values() for j, b in jobs(text).items()]
    return sorted({n for n in names if names.count(n) > 1})


class WorkflowRulesTest(unittest.TestCase):
    def gated(self) -> dict[str, str]:
        found = {
            name: text
            for name, text in workflow_texts().items()
            if (name.startswith("ci-") and name.endswith(".yml")) or name == "eval-smoke.yml"
        }
        self.assertLessEqual(NEW_FILES, set(found), "the PR workflows are missing")
        return found

    def test_gate_needs_all_jobs(self) -> None:
        self.assertEqual(gate_problems(GOOD), [])
        self.assertTrue(gate_problems(GOOD.replace("needs: [work, other]", "needs: [work]")))
        self.assertTrue(gate_problems(GOOD.replace("    if: always()\n", "")))
        missed = "gate needs ['other', 'work'], jobs are ['extra', 'other', 'work']"
        for key in ("extra: # E2-T4", '"extra":', "'extra':", "extra: {}"):
            with self.subTest(key=key):
                bad = GOOD.replace("  x-gate:\n", f"  {key}\n  x-gate:\n")
                self.assertEqual(gate_problems(bad), [missed])
        hidden = {
            "continue-on-error": GOOD.replace(
                "  work:\n", "  work:\n    continue-on-error: true\n"
            ),
            "|| true": GOOD.replace("ci_gate.py results", "ci_gate.py results || true"),
            "step if": GOOD.replace("      - env:\n", "      - if: false\n        env:\n"),
        }
        for label, bad in hidden.items():
            with self.subTest(label):
                self.assertNotEqual(bad, GOOD)
                self.assertEqual(len(gate_problems(bad)), 1)
        for name, text in self.gated().items():
            with self.subTest(file=name):
                self.assertEqual(gate_problems(text), [])

    def test_kong_gate_runs_tracer_check(self) -> None:
        found = jobs(workflow_texts()["ci-kong.yml"])
        self.assertIn("kong-plugin", found)
        self.assertRegex(
            found["kong-plugin"], r"(?m)^      - run: bash tests/kong/check_langfuse_tracer\.sh$"
        )
        self.assertRegex(found["kong-plugin"], r"(?m)^    needs: changes$")
        self.assertRegex(found["kong-gate"], r"(?m)^    needs: \[.*\bkong-plugin\b.*\]$")

    def test_no_workflow_path_filter(self) -> None:
        self.assertEqual(path_filter_problems(GOOD), [])
        for key in ("paths", "paths-ignore"):
            bad = GOOD.replace("  push:\n", f"    {key}:\n      - docs/**\n  push:\n")
            self.assertTrue(path_filter_problems(bad), key)
        for name, text in self.gated().items():
            with self.subTest(file=name):
                self.assertEqual(path_filter_problems(text), [])

    def run_results(self, needs: str | None) -> subprocess.CompletedProcess[str]:
        env = dict(BASE_ENV) if needs is None else {**BASE_ENV, "NEEDS": needs}
        return subprocess.run(
            [sys.executable, "-B", str(CI_GATE), "results"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_gate_results(self) -> None:
        self.assertTrue(CI_GATE.is_file(), ".github/scripts/ci_gate.py is missing")

        def job(result: str, **outputs: str) -> dict:
            return {"result": result, "outputs": outputs}

        ok, skipped = job("success"), job("skipped")
        passing = {
            "all success, no changes job": {"a": ok, "b": ok},
            "all success with changes": {"changes": job("success", run="true"), "a": ok},
            "skipped, run=false": {"changes": job("success", run="false"), "a": skipped, "b": skipped},
            "mix, run=false": {"changes": job("success", run="false"), "a": ok, "b": skipped},
        }
        failing = {
            "failure": {"a": ok, "b": job("failure")},
            "cancelled": {"a": job("cancelled")},
            "changes failed": {"changes": job("failure"), "a": skipped},
            "skipped, run=true": {"changes": job("success", run="true"), "a": skipped},
            "skipped, no changes job": {"a": ok, "b": skipped},
            "skipped, no run output": {"changes": job("success"), "a": skipped},
        }
        for want, cases in ((0, passing), (1, failing)):
            for label, needs in cases.items():
                with self.subTest(label):
                    result = self.run_results(json.dumps(needs))
                    self.assertEqual(result.returncode, want, result.stdout + result.stderr)
        for label, raw in (("{}", "{}"), ("empty", ""), ("unset", None), ("invalid", "{nope")):
            with self.subTest(label):
                result = self.run_results(raw)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_changed_paths(self) -> None:
        self.assertTrue(CI_GATE.is_file(), ".github/scripts/ci_gate.py is missing")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name) / "repo"
        repo.mkdir()
        output = Path(tmp.name) / "output"

        def git(*args: str) -> None:
            config = ("user.email=t@t.invalid", "user.name=t", "commit.gpgsign=false")
            flags = [x for c in config for x in ("-c", c)]
            subprocess.run(
                ["git", *flags, *args], cwd=repo, env=BASE_ENV, check=True, capture_output=True
            )

        def write(name: str) -> None:
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(f"{name}\n")

        def changed(event: str, base: str | None = "master") -> tuple[int, str]:
            output.write_text("")
            env = {**BASE_ENV, "GITHUB_EVENT_NAME": event, "GITHUB_OUTPUT": str(output)}
            if base is not None:
                env["GITHUB_BASE_REF"] = base
            result = subprocess.run(
                [sys.executable, "-B", str(CI_GATE), "changed"],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            return result.returncode, output.read_text()

        git("init", "-q")
        write("backend/moved.py")
        git("add", "-A")
        git("commit", "-q", "-m", "base")
        git("update-ref", "refs/remotes/origin/master", "HEAD")

        def branch() -> None:
            git("checkout", "-q", "-B", "case", "origin/master")

        cases: list[tuple[str, tuple[str, ...]]] = [
            ("false", ("frontend/src/a.ts",)),
            ("false", ("docs/ci.md",)),
            ("false", ("docs/img.png",)),
            ("false", ("README.md",)),
            ("false", ("kong/README.md",)),
            ("false", ("frontend/a.ts", "docs/a.md", "x.md")),
            ("true", ("backend/a.py",)),
            ("true", ("backend/README.md",)),
            ("true", ("docs/contracts/api.json",)),
            ("true", ("docs/contracts/a.md",)),
            ("true", ("prompts/a.md",)),
            ("true", ("eval/a.jsonl",)),
            ("true", ("warehouse/a.sql",)),
            ("true", ("warehouse/a.md",)),
            ("true", (".github/workflows/ci-backend.yml",)),
            ("true", ("docker-compose.yml",)),
            ("true", ("tools/x",)),
            ("true", ("docs/a.md", "backend/a.py")),
        ]
        for want, files in cases:
            with self.subTest(files=files):
                branch()
                for name in files:
                    write(name)
                git("add", "-A")
                git("commit", "-q", "-m", "case")
                self.assertEqual(changed("pull_request"), (0, f"run={want}\n"))
        with self.subTest("move out of backend/"):
            branch()
            (repo / "docs").mkdir(exist_ok=True)
            git("mv", "backend/moved.py", "docs/moved.py")
            git("commit", "-q", "-m", "move")
            self.assertEqual(changed("pull_request"), (0, "run=true\n"))
        with self.subTest("empty diff"):
            branch()
            git("commit", "-q", "--allow-empty", "-m", "empty")
            self.assertEqual(changed("pull_request"), (0, "run=true\n"))
        for event in ("push", "schedule"):
            with self.subTest(event):
                self.assertEqual(changed(event, base=None), (0, "run=true\n"))
        with self.subTest("git error"):
            code, written = changed("pull_request", base="missing")
            self.assertNotEqual(code, 0)
            self.assertNotIn("run=", written)

    def test_workflow_basics(self) -> None:
        self.assertEqual(basics_problems("ci-x.yml", GOOD), [])
        bad = {
            "no permissions": GOOD.replace("permissions:\n  contents: read\n", ""),
            "write": GOOD.replace("contents: read", "contents: write"),
            "no concurrency": GOOD.replace("concurrency:\n  group: x-${{ github.ref }}\n", ""),
            "no timeout": GOOD.replace("    timeout-minutes: 5\n", "", 1),
            "tag pin": GOOD.replace(f"checkout@{SHA} # v4.2.2", "checkout@v4"),
        }
        for label, text in bad.items():
            with self.subTest(label):
                self.assertNotEqual(text, GOOD)
                self.assertTrue(basics_problems("ci-x.yml", text))
        texts = workflow_texts()
        self.assertLessEqual(NEW_FILES, set(texts), "the PR workflows are missing")
        for name, text in texts.items():
            with self.subTest(file=name):
                self.assertEqual(basics_problems(name, text), [])

    def test_deploy_files_call_no_ingest_or_eval(self) -> None:
        bad = {
            "deploy-x.yml": "    uses: ./.github/workflows/index.yml\n",
            "_deploy.yml": "      - run: gh workflow run eval-run.yml\n",
            "index.yml": "    uses: ./.github/workflows/_deploy.yml\n",
            "eval-run.yml": "      - run: gh workflow run deploy-demo.yml\n",
        }
        for name, text in bad.items():
            with self.subTest(bad=name):
                self.assertTrue(deploy_problems(name, text))
        good = {
            "deploy-x.yml": "    uses: ./.github/workflows/_deploy.yml\n",
            "index.yml": "# deploy-demo.yml runs apart from this file\n",
        }
        for name, text in good.items():
            with self.subTest(good=name):
                self.assertEqual(deploy_problems(name, text), [])
        for name, text in workflow_texts().items():
            with self.subTest(file=name):
                self.assertEqual(deploy_problems(name, text), [])

    def test_changes_job_name(self) -> None:
        def sample(name: str | None) -> str:
            line = f"    name: {name}\n" if name else ""
            return f"jobs:\n  changes:\n{line}    runs-on: ubuntu-24.04\n"

        self.assertEqual(changes_name_problems("ci-backend.yml", sample("backend-changes")), [])
        self.assertEqual(changes_name_problems("eval-smoke.yml", sample("eval-smoke-changes")), [])
        self.assertTrue(changes_name_problems("ci-backend.yml", sample(None)))
        self.assertTrue(changes_name_problems("ci-backend.yml", sample("changes")))
        for name, text in self.gated().items():
            with self.subTest(file=name):
                self.assertEqual(changes_name_problems(name, text), [])

    def test_job_names_unique(self) -> None:
        clash = {"a.yml": "jobs:\n  lint:\n    x: 1\n", "b.yml": "jobs:\n  b:\n    name: lint\n"}
        self.assertEqual(duplicate_names(clash), ["lint"])
        self.assertEqual(duplicate_names(workflow_texts()), [])


if __name__ == "__main__":
    unittest.main()
