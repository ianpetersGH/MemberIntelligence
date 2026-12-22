"""Scoring API (Architecture C.8).

Deterministic: ``(snapshot, model_version, config)`` fully determine the ``ScoreRow``. No
I/O in score paths beyond the snapshot handed in — which is what lets ``backtest`` replay
history through unmodified code.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .domain import HouseholdSnapshot, ModelVersion, OutcomeLabel, ReasonCode, ScoreRow


@runtime_checkable
class ScoringEngine(Protocol):
    def score_household(
        self, snapshot: HouseholdSnapshot, *, include_research: bool = True
    ) -> ScoreRow: ...

    def score_batch(
        self, snapshots: list[HouseholdSnapshot], *, include_research: bool = True
    ) -> list[ScoreRow]: ...

    def retrain(self, labels: list[OutcomeLabel]) -> ModelVersion: ...

    def explain(self, row: ScoreRow) -> list[ReasonCode]: ...


__all__ = ["ScoringEngine"]
