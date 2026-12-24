from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from src.retrieval.gate import load_config
from tests.spikes import IN_CHECKOUT

if not IN_CHECKOUT:
    pytest.skip("needs the repo checkout", allow_module_level=True)

from scripts import fit_gate  # noqa: E402


def item(
    scores: list[float | None], answerable: bool = True, sentinel: bool = False
) -> dict[str, Any]:
    return {
        "id": f"demo-{scores}-{answerable}-{sentinel}",
        "question": "DEMO question",
        "answerable": answerable,
        "sentinel": sentinel,
        "rerank_scores": scores,
    }


ANSWERABLE = [item([0.875, 0.25]), item([0.75, 0.25]), item([0.625, 0.125])]
REFUSE = [
    item([0.25, 0.0], answerable=False),  # low top score
    item([0.875, 0.8125], answerable=False),  # flat: low gap
    item([0.5, 0.0], sentinel=True),  # marked answerable, but a sentinel
]


def write_set(path: Path, items: list[dict[str, Any]]) -> Path:
    content = {"demo": True, "note": "DEMO", "rerank_model": "rerank-demo", "items": items}
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


def run(set_path: Path, out: Path, *extra: str) -> int:
    return fit_gate.main(["--set", str(set_path), "--thresholds", str(out), *extra])


def test_fit_meets_precision(tmp_path: Path) -> None:
    golden = write_set(tmp_path / "demo.json", ANSWERABLE + REFUSE)
    out = tmp_path / "gate_thresholds.json"
    assert run(golden, out) == 0
    config = load_config(path=out)
    assert config.precision >= 0.9
    assert (config.GATE_SCORE_MIN, config.GATE_GAP_MIN) == (0.625, 0.5)
    assert config.rerank_model == "rerank-demo"
    assert config.fitted_on == "sha256:" + hashlib.sha256(golden.read_bytes()).hexdigest()
    assert config.demo_set is True
    assert run(golden, out, "--check") == 0

    # Overlapping scores: the point with the best recall (0.5) refuses only an answerable item,
    # so the precision bar must pick the stricter one (20 of 22 refusals correct).
    overlap = [item([0.875])] * 18 + [item([0.5]), item([0.375])]
    overlap += [item([0.625], answerable=False)] * 20
    assert run(write_set(golden, overlap), out) == 0
    config = load_config(path=out)
    assert (config.GATE_SCORE_MIN, config.precision) == (0.875, 20 / 22)


def test_fit_maximises_answered_recall(tmp_path: Path) -> None:
    # 0.875 would refuse 10 of 10 refuse-class items at precision 10/11, but drops one answerable
    # item; 0.5 answers all ten at precision 1, so it wins.
    items = [item([0.875, 0.0])] * 9 + [item([0.5, 0.0])]
    items += [item([0.625, 0.0], answerable=False)] * 9 + [item([0.25, 0.0], answerable=False)]
    out = tmp_path / "out.json"
    assert run(write_set(tmp_path / "demo.json", items), out) == 0
    assert load_config(path=out).GATE_SCORE_MIN == 0.5


@pytest.mark.parametrize(
    ("items", "message"),
    [
        ([item([0.875, 0.25])], "zero refusals"),
        (
            [item([0.5, 0.25]), item([0.875, 0.25]), item([0.875, 0.25], answerable=False)],
            "no grid point",
        ),
    ],
)
def test_fit_fails_without_a_precise_point(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], items: list[dict[str, Any]], message: str
) -> None:
    out = tmp_path / "out.json"
    assert run(write_set(tmp_path / "demo.json", items), out) == 1
    assert message in capsys.readouterr().err
    assert not out.exists()


def test_check_fails_when_thresholds_refuse_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The committed set holds an item with no candidates, refused whatever the thresholds are.
    out = tmp_path / "out.json"
    content = load_config().model_dump(mode="json")
    content.update(GATE_SCORE_MIN=0, GATE_GAP_MIN=0)
    out.write_text(json.dumps(content), encoding="utf-8")
    assert run(fit_gate.DEFAULT_SET, out, "--check") == 1
    assert "zero refusals" in capsys.readouterr().err


@pytest.mark.parametrize(
    "scores",
    [[], [None, None], [0.875, None]],
    ids=["no-candidates", "no-scores", "partly-scored"],
)
def test_items_the_thresholds_do_not_decide_are_not_refusals(
    tmp_path: Path, scores: list[float | None]
) -> None:
    # The only threshold refusal is wrong; ten undecided items must not lift it to 10/11.
    items = [item([0.5]), item([0.875]), item([0.875], answerable=False)]
    items += [item(scores, answerable=False)] * 10
    out = tmp_path / "out.json"
    assert run(write_set(tmp_path / "demo.json", items), out) == 1
    assert not out.exists()


@pytest.mark.parametrize(
    "scores",
    [[], [None, None], [0.875, None]],
    ids=["no-candidates", "no-scores", "partly-scored"],
)
def test_undecided_items_are_not_counted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], scores: list[float | None]
) -> None:
    items = [item([0.875]), item([0.25], answerable=False), item(scores, answerable=False)]
    assert run(write_set(tmp_path / "demo.json", items), tmp_path / "out.json") == 0
    assert "precision 1/1, refused 1/1 of the refuse class" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("score_min", "gap_min", "message"),
    [
        (0.0, 0.0, "zero refusals"),
        (0.875, 0.0, "below"),  # refuses two answerable items
    ],
)
def test_check_fails_on_weak_thresholds(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    score_min: float,
    gap_min: float,
    message: str,
) -> None:
    golden = write_set(tmp_path / "demo.json", ANSWERABLE + REFUSE)
    out = tmp_path / "out.json"
    assert run(golden, out) == 0
    content = json.loads(out.read_text(encoding="utf-8"))
    content.update(GATE_SCORE_MIN=score_min, GATE_GAP_MIN=gap_min)
    out.write_text(json.dumps(content), encoding="utf-8")
    before = out.read_bytes()
    assert run(golden, out, "--check") == 1
    assert message in capsys.readouterr().err
    assert out.read_bytes() == before


def test_check_fails_when_the_set_changed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    golden = write_set(tmp_path / "demo.json", ANSWERABLE + REFUSE)
    out = tmp_path / "out.json"
    assert run(golden, out) == 0
    golden.write_bytes(golden.read_bytes() + b"\n")  # same items, different file
    assert run(golden, out, "--check") == 1
    assert "fitted_on" in capsys.readouterr().err


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        '{"demo": true, "note": "DEMO", "rerank_model": "r", "items": []}',
        # no answerable item: answered-recall is undefined
        '{"demo": true, "note": "DEMO", "rerank_model": "r", "items": [{"id": "a",'
        ' "question": "q", "answerable": false, "rerank_scores": []}]}',
    ],
)
def test_bad_set_fails_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    golden = tmp_path / "demo.json"
    golden.write_text(content, encoding="utf-8")
    assert run(golden, tmp_path / "out.json") == 1
    assert "fit-gate:" in capsys.readouterr().err


def test_committed_thresholds_pass_the_check() -> None:
    assert "demo" in fit_gate.DEFAULT_SET.name
    assert "DEMO" in json.loads(fit_gate.DEFAULT_SET.read_text(encoding="utf-8"))["note"]
    assert fit_gate.main(["--check"]) == 0
