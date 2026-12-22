"""#596 S2 assessment/legacy-row persistence reaches the transactional result sink."""

from __future__ import annotations

import pytest

from mip_contracts.ids import HouseholdId
from mip_contracts.stages import StageResult
from mip_contracts.testing import InMemoryStore
from mip_orchestrator.bridges import make_result_sink
from mip_scoring import ScoringEngine
from mip_scoring.examples import EXAMPLE_A


def _result(household: HouseholdId) -> StageResult:
    snapshot = EXAMPLE_A.model_copy(update={"household_id": household})
    row, assessment = ScoringEngine().assess_household(snapshot)
    return StageResult(
        status="advanced",
        detail={
            "score": row.model_dump(mode="json"),
            "assessment": assessment.model_dump(mode="json"),
        },
    )


def test_result_sink_persists_the_assessment_and_legacy_row_together() -> None:
    store = InMemoryStore()
    household = HouseholdId("hh-596-sink")
    make_result_sink(store)(household, "score", _result(household))
    assert len(store.scores_for(household)) == 1
    assert store.latest_assessment(household) is not None


def test_result_sink_rolls_back_both_rows_when_assessment_write_fails(monkeypatch) -> None:
    store = InMemoryStore()
    household = HouseholdId("hh-596-rollback")
    original = store.record_assessment

    def fail_after_score(assessment, score_row):
        original(assessment, score_row)
        raise RuntimeError("forced assessment write failure")

    monkeypatch.setattr(store, "record_assessment", fail_after_score)
    with pytest.raises(RuntimeError, match="forced assessment"):
        make_result_sink(store)(household, "score", _result(household))
    assert store.scores_for(household) == []
    assert store.assessments_for(household) == []
