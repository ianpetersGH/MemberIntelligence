"""#596 S2 durable assessment rows are append-only and versioned."""

from __future__ import annotations

from datetime import timedelta

import psycopg
import pytest

from mip_contracts.ids import HouseholdId
from mip_scoring import ScoringEngine
from mip_scoring.examples import EXAMPLE_A
from mip_scoring.legacy import ScoringEngine as LegacyScoringEngine

pytestmark = pytest.mark.postgres


def _rows(store, household: HouseholdId):
    snapshot = EXAMPLE_A.model_copy(update={"household_id": household})
    row, assessment = ScoringEngine().assess_household(snapshot)
    return row, assessment


def test_assessments_are_append_only_and_latest_uses_time_then_sequence(pg_store, raw_conn) -> None:
    household = HouseholdId("hh-596-assessment")
    pg_store.create_household(household, "Assessment persistence")
    row, first = _rows(pg_store, household)
    second = first.model_copy(
        update={"as_of": (first.as_of or row.computed_at) + timedelta(seconds=1)}
    )
    same_time = second.model_copy(update={"confidence": max(0.0, second.confidence - 0.01)})

    pg_store.record_assessment(first, row)
    pg_store.record_assessment(
        second, row.model_copy(update={"model_version": "scoring-sixdim-1.0.1"})
    )
    pg_store.record_assessment(
        same_time, row.model_copy(update={"model_version": "scoring-sixdim-1.0.2"})
    )
    pg_store.record_score(
        LegacyScoringEngine().score_household(
            EXAMPLE_A.model_copy(update={"household_id": household})
        )
    )

    assert pg_store.assessments_for(household) == [first, second, same_time]
    assert pg_store.latest_assessment(household) == same_time
    assert {score.model_version for score in pg_store.scores_for(household)} == {
        "scoring-mvp-0.1.3",
        "scoring-sixdim-1.0.0",
        "scoring-sixdim-1.0.1",
        "scoring-sixdim-1.0.2",
    }
    with pytest.raises(psycopg.DatabaseError) as exc_info:
        raw_conn.execute("UPDATE household_assessment SET confidence=0")
    assert exc_info.value.sqlstate == "MI028"
    raw_conn.rollback()
