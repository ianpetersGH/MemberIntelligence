# ruff: noqa: F401, F403, F405, F811
"""Assessment-persistence conformance checks for issue #596 S2.

The public assessment history API must have identical append/read semantics in the
in-memory and PostgreSQL stores.  Raw-SQL immutability remains a Postgres-only check.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mip_contracts.assessment import (
    AssessmentDimension,
    Attribution,
    AvailabilityState,
    DimensionMeasurement,
    MeasurementKind,
    ReadinessState,
    aggregate_household_assessment,
)
from mip_contracts.domain import ScoreRow
from mip_contracts.enums import Quadrant, Tier
from mip_contracts.ids import HouseholdId, PersonId

from ._shared import *  # noqa: F401,F403
from ._shared import _seeded

_PERSON = PersonId("assessment-conformance-person")
_AT = datetime(2026, 9, 9, 12, tzinfo=UTC)


def _assessment(household: HouseholdId, *, as_of: datetime):
    measurements = tuple(
        DimensionMeasurement(
            dimension=dimension,
            person_id=_PERSON,
            household_id=household,
            state=AvailabilityState.observed,
            value=0.5,
            units="normalized",
            denominator="assessment conformance",
            as_of=as_of,
            confidence=0.8,
            attribution=Attribution.personal,
            kind=MeasurementKind.provisional_heuristic,
            producer="assessment-conformance",
            producer_version="1",
            readiness_state=(
                ReadinessState.none_observed
                if dimension is AssessmentDimension.buying_readiness
                else None
            ),
        )
        for dimension in AssessmentDimension
    )
    return aggregate_household_assessment(household, (measurements,))


def _score(household: HouseholdId, version: str) -> ScoreRow:
    return ScoreRow(
        household_id=household,
        fit=50.0,
        evidence_strength=50.0,
        completeness=1.0,
        quadrant=Quadrant.strong,
        tier=Tier.B,
        model_version=version,
    )


def check_assessment_history_is_append_only_and_versioned(factory: StoreFactory) -> None:
    """Each scoring run appends its own assessment/legacy pair; neither generation replaces another."""
    store, household = _seeded(factory)
    first = _assessment(household, as_of=_AT)
    second = _assessment(household, as_of=_AT + timedelta(seconds=1))
    store.record_assessment(first, _score(household, "scoring-sixdim-1.0.0"))  # type: ignore[attr-defined]
    store.record_assessment(second, _score(household, "scoring-sixdim-1.0.1"))  # type: ignore[attr-defined]
    store.record_score(_score(household, "scoring-mvp-0.1.3"))  # type: ignore[attr-defined]

    assert store.assessments_for(household) == [first, second]  # type: ignore[attr-defined]
    assert {row.model_version for row in store.scores_for(household)} == {  # type: ignore[attr-defined]
        "scoring-mvp-0.1.3",
        "scoring-sixdim-1.0.0",
        "scoring-sixdim-1.0.1",
    }


def check_latest_assessment_uses_computed_time_then_sequence(factory: StoreFactory) -> None:
    """An equal ``computed_at`` is resolved by append sequence in both implementations."""
    store, household = _seeded(factory)
    first = _assessment(household, as_of=_AT)
    later = _assessment(household, as_of=_AT + timedelta(seconds=1))
    same_time = later.model_copy(update={"confidence": 0.79})
    store.record_assessment(first, _score(household, "scoring-sixdim-1.0.0"))  # type: ignore[attr-defined]
    store.record_assessment(later, _score(household, "scoring-sixdim-1.0.1"))  # type: ignore[attr-defined]
    store.record_assessment(same_time, _score(household, "scoring-sixdim-1.0.2"))  # type: ignore[attr-defined]

    assert store.latest_assessment(household) == same_time  # type: ignore[attr-defined]


ASSESSMENT_PERSISTENCE_CHECKS = (
    check_assessment_history_is_append_only_and_versioned,
    check_latest_assessment_uses_computed_time_then_sequence,
)
