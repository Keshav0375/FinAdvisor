from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError

from src.config import Settings
from src.retrieval import gate as gate_module
from src.retrieval.gate import GateConfig, GateDecision, gate, load_config
from src.retrieval.interfaces import Passage
from tests.spikes import IN_CHECKOUT, REPO_ROOT

CONFIG = GateConfig(
    GATE_SCORE_MIN=0.5,
    GATE_GAP_MIN=0.25,
    rerank_model="gpt-6-luna",
    fitted_on="sha256:unit",
    demo_set=True,
    precision=1.0,
    date="2026-12-24",
)


def passages(scores: Sequence[float | None]) -> list[Passage]:
    return [
        Passage(
            chunk_id=UUID(int=i),
            doc_version=UUID(int=0),
            section_path="s",
            text="t",
            rrf=0.0,
            rerank_score=score,
            parent_id=None,
        )
        for i, score in enumerate(scores)
    ]


def refused(decision: GateDecision) -> bool:
    return not decision.answer and decision.reason == "LOW_CONFIDENCE"


def test_refuse_and_answer_cases() -> None:
    answered = gate(passages([0.875, 0.75, 0.75, 0.75, 0.75, 0.5]), CONFIG)
    assert (answered.answer, answered.reason) == (True, "OK")
    assert (answered.score, answered.gap) == (0.875, 0.375)
    # top score below the minimum, gap fine
    assert refused(gate(passages([0.375, 0.25, 0.25, 0.25, 0.25, 0.0]), CONFIG))
    # gap below the minimum, top score fine
    assert refused(gate(passages([0.875, 0.75, 0.75, 0.75, 0.75, 0.75]), CONFIG))


@pytest.mark.parametrize(
    ("scores", "answer"),
    [
        ([0.5, 0.25], True),  # both exactly at the threshold: not below
        ([0.4999, 0.0], False),
        ([0.75, 0.5001], False),
        # the sixth passage sets the gap, not the seventh
        ([0.875, 0.75, 0.75, 0.75, 0.75, 0.75, 0.0], False),
        # the sixth, not the fifth
        ([0.875, 0.875, 0.875, 0.875, 0.875, 0.5], True),
        ([0.875, 0.5], True),  # fewer than six: the last one
        ([0.875], False),  # one passage has gap 0
        ([float("nan"), 0.0], False),
    ],
)
def test_boundaries(scores: list[float], answer: bool) -> None:
    assert gate(passages(scores), CONFIG).answer is answer


def test_degraded_and_empty() -> None:
    assert refused(gate([], CONFIG))
    decision = gate(passages([None] * 7), CONFIG)
    assert decision == GateDecision(answer=False, reason="retrieval_only", score=None, gap=None)


def test_retrieval_only_branch() -> None:
    unscored = passages([None] * 3)
    only = GateDecision(answer=False, reason="retrieval_only", score=None, gap=None)
    low = GateDecision(answer=False, reason="LOW_CONFIDENCE", score=None, gap=None)
    degraded = GateDecision(answer=True, reason="DEGRADED", score=None, gap=None)
    assert gate(unscored, CONFIG, similarity=0.9, floor=None) == only
    assert gate(unscored, CONFIG, similarity=None, floor=0.5) == only
    assert gate(unscored, CONFIG, similarity=0.4, floor=0.5) == low
    assert gate(unscored, CONFIG, similarity=0.5, floor=0.5) == degraded
    assert gate(unscored, CONFIG, similarity=0.6, floor=0.5) == degraded
    assert gate(unscored, CONFIG, similarity=float("nan"), floor=0.5) == low
    assert gate(passages([0.9, None]), CONFIG, similarity=0.9, floor=0.5) == low
    assert gate([], CONFIG, similarity=0.9, floor=0.5) == low


@pytest.mark.parametrize(
    "scores",
    [
        [None, 0.75, 0.5],  # top
        [0.875, None, 0.5],  # middle
        [0.875, 0.5, None],  # last
        [0.875, None],
        [0.01, 0.0, 0.0, 0.0, 0.0, None],
        [0.875, 0.75, 0.75, 0.75, 0.75, 0.5, None],  # beyond the gap passage
    ],
)
def test_partly_missing_rerank_scores_refuse(scores: list[float | None]) -> None:
    decision = gate(passages(scores), CONFIG)
    assert decision == GateDecision(answer=False, reason="LOW_CONFIDENCE", score=None, gap=None)


def test_committed_config_loads_and_is_labelled_demo() -> None:
    config = load_config()
    assert config.demo_set is True
    assert config.rerank_model == "gpt-6-luna"
    assert config.fitted_on.startswith("sha256:")


def test_env_overrides_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    file = load_config()
    assert load_config(Settings(_env_file=None)) == file  # type: ignore[call-arg]
    monkeypatch.setenv("GATE_SCORE_MIN", "0.99")
    overridden = load_config(Settings(_env_file=None))  # type: ignore[call-arg]
    assert (overridden.GATE_SCORE_MIN, overridden.GATE_GAP_MIN) == (0.99, file.GATE_GAP_MIN)
    monkeypatch.setenv("GATE_GAP_MIN", "0")
    assert load_config(Settings(_env_file=None)).GATE_GAP_MIN == 0  # type: ignore[call-arg]


def test_gate_without_config_uses_file_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATE_SCORE_MIN", "1")
    gate_module.default_config.cache_clear()
    try:
        assert refused(gate(passages([0.99, 0.0])))
    finally:
        gate_module.default_config.cache_clear()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("GATE_SCORE_MIN", "high"),
        ("GATE_SCORE_MIN", "1.5"),
        ("GATE_SCORE_MIN", "nan"),
        ("GATE_GAP_MIN", "-0.1"),
        ("GATE_GAP_MIN", ""),
        ("RERANK_MODEL", " "),
    ],
)
def test_bad_env_value_fails_at_load(monkeypatch: pytest.MonkeyPatch, key: str, value: str) -> None:
    monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError, match=key):
        Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "content",
    [None, "not json", "{}", json.dumps({**CONFIG.model_dump(mode="json"), "GATE_SCORE_MIN": 7})],
)
def test_bad_file_fails_at_load(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "gate_thresholds.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="gate thresholds file"):
        load_config(path=path)


@pytest.mark.skipif(not IN_CHECKOUT, reason="needs the repo checkout")
def test_stale_thresholds_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "scripts/check_gate_committed.py"],
            cwd=REPO_ROOT / "backend",
            capture_output=True,
            text=True,
            timeout=60,
        )

    monkeypatch.setenv("RERANK_MODEL", load_config().rerank_model)
    monkeypatch.setenv("AUX_MODEL", load_config().rerank_model)
    fresh = run()
    assert fresh.returncode == 0, fresh.stderr
    monkeypatch.setenv("RERANK_MODEL", "rerank-unit-other")
    monkeypatch.setenv("AUX_MODEL", "rerank-unit-other")
    stale = run()
    assert stale.returncode == 1
    assert "rerank-unit-other" in stale.stderr


@pytest.mark.skipif(not IN_CHECKOUT, reason="needs the repo checkout")
def test_release_check_fails_on_bad_config_or_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import check_gate_committed

    assert check_gate_committed.main(tmp_path / "missing.json") == 1
    assert "gate thresholds file" in capsys.readouterr().err
    monkeypatch.setenv("GATE_SCORE_MIN", "high")
    monkeypatch.chdir(tmp_path)
    assert check_gate_committed.main() == 1
    assert "GATE_SCORE_MIN" in capsys.readouterr().err
