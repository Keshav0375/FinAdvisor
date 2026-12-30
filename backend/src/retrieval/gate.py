"""Confidence gate (arch 12 §12.11): refuse before the LLM call when retrieval is weak.

Signals: the top rerank score and the top1-top6 rerank gap. Thresholds are fitted by
scripts/fit_gate.py into gate_thresholds.json; GATE_SCORE_MIN and GATE_GAP_MIN override them.
"""

from __future__ import annotations

import datetime
import functools
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.config import Settings
from src.retrieval.interfaces import Passage

THRESHOLDS_PATH = Path(__file__).with_name("gate_thresholds.json")

# The gap is measured from the top passage to this one (the sixth), or to the last when fewer.
GAP_INDEX = 5


class GateDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    answer: bool
    reason: Literal["OK", "LOW_CONFIDENCE", "DEGRADED", "retrieval_only"]
    score: float | None
    gap: float | None


class GateConfig(BaseModel):
    """gate_thresholds.json."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    GATE_SCORE_MIN: float = Field(ge=0, le=1)
    GATE_GAP_MIN: float = Field(ge=0, le=1)
    rerank_model: str = Field(min_length=1)
    fitted_on: str
    demo_set: bool  # true: fitted on synthetic scores, so the thresholds measure nothing
    # correct / all refusals, over set items that the thresholds decide (every candidate scored)
    precision: float = Field(ge=0, le=1)
    date: datetime.date


def load_config(settings: Settings | None = None, *, path: Path = THRESHOLDS_PATH) -> GateConfig:
    """The committed thresholds; with `settings`, its GATE_* overrides are applied."""
    try:
        config = GateConfig.model_validate_json(path.read_bytes())
    except (OSError, ValidationError) as exc:
        raise ValueError(f"gate thresholds file {path} is invalid: {exc}") from exc
    if settings is None:
        return config
    overrides = {
        "GATE_SCORE_MIN": settings.gate_score_min,
        "GATE_GAP_MIN": settings.gate_gap_min,
    }
    return config.model_copy(update={k: v for k, v in overrides.items() if v is not None})


@functools.cache
def default_config() -> GateConfig:
    return load_config(Settings())


def decide(passages: Sequence[Passage], score_min: float, gap_min: float) -> GateDecision:
    """The decision rule, shared with the fit. `passages` are in rerank order, best first."""
    if not passages:
        return GateDecision(answer=False, reason="LOW_CONFIDENCE", score=None, gap=None)
    scores = [p.rerank_score for p in passages if p.rerank_score is not None]
    if not scores:
        # Reranker unavailable (RRF order): the thresholds do not apply to RRF scores.
        # ASSUMPTION: the arch does not say, so only an empty result refuses.
        return GateDecision(answer=True, reason="DEGRADED", score=None, gap=None)
    if len(scores) < len(passages):  # partly scored is a fault, not the RRF case: refuse
        return GateDecision(answer=False, reason="LOW_CONFIDENCE", score=None, gap=None)
    top, last = scores[0], scores[: GAP_INDEX + 1][-1]
    gap = top - last
    answer = top >= score_min and gap >= gap_min  # written so that NaN refuses
    return GateDecision(
        answer=answer, reason="OK" if answer else "LOW_CONFIDENCE", score=top, gap=gap
    )


def gate(
    passages: Sequence[Passage],
    config: GateConfig | None = None,
    *,
    similarity: float | None = None,
    floor: float | None = None,
) -> GateDecision:
    """`decide`, but with no rerank score at all the similarity floor rules (arch 12.11)."""
    if passages and all(p.rerank_score is None for p in passages):
        if floor is None or similarity is None:
            return GateDecision(answer=False, reason="retrieval_only", score=None, gap=None)
        answer = similarity >= floor  # written so that NaN refuses
        return GateDecision(
            answer=answer,
            reason="DEGRADED" if answer else "LOW_CONFIDENCE",
            score=None,
            gap=None,
        )
    config = config or default_config()
    return decide(passages, config.GATE_SCORE_MIN, config.GATE_GAP_MIN)
