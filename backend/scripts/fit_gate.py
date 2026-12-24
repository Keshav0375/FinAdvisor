"""Fit the confidence gate thresholds, or check the committed ones (arch 12 §12.11).

    python backend/scripts/fit_gate.py           # fit and write gate_thresholds.json
    python backend/scripts/fit_gate.py --check   # write nothing; non-zero when stale or weak

Candidates and their rerank scores come from the set file. A live run through the Retriever is
not built. The committed set is a synthetic demo until the golden set (E5-T3) exists.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import sys
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError, field_validator

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.retrieval.gate import THRESHOLDS_PATH, GateConfig, decide, load_config  # noqa: E402
from src.retrieval.interfaces import Passage  # noqa: E402

DEFAULT_SET = Path(__file__).with_name("gate_demo_set.json")
# The release bar of arch 12 §12.11, not a knob.
MIN_REFUSAL_PRECISION = 0.9


class Item(BaseModel):
    id: str
    question: str
    answerable: bool
    sentinel: bool = False  # must be refused, whatever `answerable` says
    rerank_scores: list[float | None]  # one per candidate

    @field_validator("rerank_scores")
    @classmethod
    def _in_range(cls, scores: list[float | None]) -> list[float | None]:
        scored = [score for score in scores if score is not None]
        if not all(0 <= score <= 1 for score in scored):
            raise ValueError("rerank scores must be between 0 and 1")
        # Best first; a partly scored list has no rerank order and is refused anyway.
        return [*sorted(scored, reverse=True), *[None] * (len(scores) - len(scored))]

    @property
    def must_refuse(self) -> bool:
        return self.sentinel or not self.answerable

    @property
    def decided_by_thresholds(self) -> bool:
        """Without candidates, or with any score missing, no threshold changes the outcome."""
        return bool(self.rerank_scores) and None not in self.rerank_scores

    def passages(self) -> list[Passage]:
        blank = UUID(int=0)
        return [
            Passage(
                chunk_id=blank,
                doc_version=blank,
                section_path="",
                text="",
                rrf=0.0,
                rerank_score=score,
                parent_id=None,
            )
            for score in self.rerank_scores
        ]


class GateSet(BaseModel):
    demo: bool
    note: str
    rerank_model: str = Field(min_length=1)
    items: list[Item]

    @field_validator("items")
    @classmethod
    def _has_answerable(cls, items: list[Item]) -> list[Item]:
        if all(item.must_refuse for item in items):
            raise ValueError("needs at least one answerable item")
        return items


def score_point(items: list[Item], score_min: float, gap_min: float) -> tuple[int, int, float]:
    """(correct refusals, all refusals, answered-recall) of one threshold pair."""
    correct = total = answered = 0
    for item in items:
        if decide(item.passages(), score_min, gap_min).answer:
            answered += not item.must_refuse
        elif item.decided_by_thresholds:
            total += 1
            correct += item.must_refuse
    return correct, total, answered / sum(not item.must_refuse for item in items)


def fit(items: list[Item]) -> tuple[float, float, float]:
    """(score_min, gap_min, precision) with the best answered-recall at the precision bar.

    Ties: most correct refusals, then the higher thresholds. The grid is every observed top
    score and gap, so no other value can change a decision on this set.
    """
    observed = [decide(item.passages(), 0, 0) for item in items]
    scores = sorted({d.score for d in observed if d.score is not None})
    gaps = sorted({d.gap for d in observed if d.gap is not None})
    best: tuple[float, int, float, float, float] | None = None
    any_refusal = False
    for score_min in scores:
        for gap_min in gaps:
            correct, total, recall = score_point(items, score_min, gap_min)
            if not total:
                continue
            any_refusal = True
            precision = correct / total
            key = (recall, correct, score_min, gap_min, precision)
            if precision >= MIN_REFUSAL_PRECISION and (best is None or key > best):
                best = key
    if best is None:
        if not any_refusal:
            raise ValueError("zero refusals at every grid point, so precision is undefined")
        raise ValueError(f"no grid point reaches refusal precision {MIN_REFUSAL_PRECISION}")
    return best[2], best[3], best[4]


def check(items: list[Item], set_hash: str, config: GateConfig) -> str:
    """Raise when the committed thresholds are stale or weak on the set; else a summary."""
    if config.fitted_on != set_hash:
        raise ValueError("fitted_on differs from the set file: the set changed, fit again")
    correct, total, recall = score_point(items, config.GATE_SCORE_MIN, config.GATE_GAP_MIN)
    if not total:
        raise ValueError("zero refusals, so precision is undefined")
    if correct / total < MIN_REFUSAL_PRECISION:
        raise ValueError(f"refusal precision {correct}/{total} is below {MIN_REFUSAL_PRECISION}")
    return summary(items, config, correct, total, recall)


def summary(items: list[Item], config: GateConfig, correct: int, total: int, recall: float) -> str:
    refuse_class = sum(item.must_refuse and item.decided_by_thresholds for item in items)
    demo = " (synthetic DEMO set, not a quality measurement)" if config.demo_set else ""
    return (
        f"GATE_SCORE_MIN={config.GATE_SCORE_MIN} GATE_GAP_MIN={config.GATE_GAP_MIN} "
        f"refusal precision {correct}/{total}, refused {correct}/{refuse_class} of the refuse "
        f"class, answered-recall {recall:.2f}{demo}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--set", type=Path, default=DEFAULT_SET, dest="set_path")
    parser.add_argument("--thresholds", type=Path, default=THRESHOLDS_PATH)
    args = parser.parse_args(argv)
    try:
        raw = args.set_path.read_bytes()
        gate_set = GateSet.model_validate_json(raw)
        set_hash = f"sha256:{hashlib.sha256(raw).hexdigest()}"
        if args.check:
            print(check(gate_set.items, set_hash, load_config(path=args.thresholds)))
            return 0
        score_min, gap_min, precision = fit(gate_set.items)
        config = GateConfig(
            GATE_SCORE_MIN=score_min,
            GATE_GAP_MIN=gap_min,
            rerank_model=gate_set.rerank_model,
            fitted_on=set_hash,
            demo_set=gate_set.demo,
            precision=precision,
            date=datetime.datetime.now(datetime.UTC).date(),
        )
        args.thresholds.write_text(config.model_dump_json(indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, ValidationError) as exc:
        print(f"fit-gate: {exc}", file=sys.stderr)
        return 1
    print(summary(gate_set.items, config, *score_point(gate_set.items, score_min, gap_min)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
