"""S15 digest lanes consume the scored assessment without recomputing it."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from mip_assembler import assemble_digest, render_markdown, select
from mip_assembler.digest import opportunity_band
from mip_contracts.assessment import (
    AssessmentDimension,
    Attribution,
    AvailabilityState,
    DimensionMeasurement,
    MeasurementKind,
    ReadinessState,
    aggregate_household_assessment,
)
from mip_contracts.config import AppConfig, DigestConfig, TierBounds
from mip_contracts.digest import DigestInputs, ScoredRecordView
from mip_contracts.domain import DialValue, ScoreRow
from mip_contracts.enums import Quadrant, Tier
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.ingest import DateRange


def _assessment(household: HouseholdId, *, assessed: int):
    rows = []
    for index, dimension in enumerate(AssessmentDimension):
        if dimension is AssessmentDimension.buying_readiness:
            value, state = 0.0, AvailabilityState.observed
        elif index < assessed:
            value, state = 1.0, AvailabilityState.observed
        else:
            value, state = None, AvailabilityState.unknown
        rows.append(
            DimensionMeasurement(
                dimension=dimension,
                person_id=PersonId(f"person-{household}"),
                household_id=household,
                state=state,
                value=value,
                units="normalized",
                denominator="test",
                confidence=0.8,
                attribution=Attribution.personal,
                kind=MeasurementKind.provisional_heuristic,
                producer="tests.digest_lanes",
                producer_version="1",
                readiness_state=(
                    ReadinessState.none_observed
                    if dimension is AssessmentDimension.buying_readiness
                    else None
                ),
            )
        )
    return aggregate_household_assessment(household, [rows])


def _view(household: HouseholdId, assessment) -> ScoredRecordView:
    return ScoredRecordView(
        household=household,
        label=str(household),
        assessment=assessment,
        score=ScoreRow(
            household_id=household,
            fit=0.0,
            evidence_strength=1.0,
            completeness=0.0,
            quadrant=Quadrant.unknown,
            tier=Tier.watch,
            model_version="scoring-sixdim-1.0.0",
        ),
    )


def test_thin_and_unassessed_rows_are_visible_but_never_net_new() -> None:
    ranked = _view(HouseholdId("ranked"), _assessment(HouseholdId("ranked"), assessed=5))
    thin = _view(HouseholdId("thin"), _assessment(HouseholdId("thin"), assessed=1))
    unassessed = _view(
        HouseholdId("unassessed"), _assessment(HouseholdId("unassessed"), assessed=0)
    )
    inputs = DigestInputs(
        period=DateRange(start=date(2026, 1, 1), end=date(2026, 1, 7)),
        net_new=[thin, unassessed, ranked],
    )

    selected = select(inputs, config=AppConfig(digest=DigestConfig(ranked_capacity=10)))
    assert [row.household for row in selected.net_new] == [ranked.household]
    assert [row.household for row in selected.promising_thin] == [
        thin.household,
        unassessed.household,
    ]
    rendered = render_markdown(assemble_digest(inputs.period, inputs=inputs))
    assert "Unassessed — no dimension has evidence yet" in rendered


def test_sparse_high_opportunity_never_outranks_ranked_and_dial_can_demote() -> None:
    ranked = _view(HouseholdId("ranked"), _assessment(HouseholdId("ranked"), assessed=2))
    sparse = _view(HouseholdId("sparse"), _assessment(HouseholdId("sparse"), assessed=1))
    inputs = DigestInputs(
        period=DateRange(start=date(2026, 1, 1), end=date(2026, 1, 7)), net_new=[sparse, ranked]
    )
    selected = select(inputs, config=AppConfig(digest=DigestConfig(ranked_capacity=10)))
    assert selected.net_new == [ranked]
    assert selected.promising_thin[0] == sparse

    dialed = inputs.model_copy(
        update={
            "surfacing_bar": DialValue(
                dial="surfacing_bar",
                value=0.5,
                reason="test override",
                set_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        }
    )
    demoted = select(dialed, config=AppConfig(digest=DigestConfig(ranked_capacity=10)))
    assert demoted.net_new == []
    assert [row.household for row in demoted.promising_thin] == [ranked.household, sparse.household]


@pytest.mark.parametrize("bounds", [TierBounds(), TierBounds(a_min=60, b_min=40, c_min=20)])
@pytest.mark.parametrize("offset", [0.0, 0.01, 1.0, 4.99, 5.0, 20.0])
def test_tier_a_never_gets_a_lower_opportunity_word(bounds: TierBounds, offset: float) -> None:
    point = bounds.a_min + offset
    household = HouseholdId("tier-a")
    assessment = _assessment(household, assessed=5).model_copy(
        update={"opportunity_point": point, "ranking_opportunity_point": point}
    )
    view = _view(household, assessment)
    view = view.model_copy(
        update={"score": view.score.model_copy(update={"tier": Tier.A, "fit": point})}
    )
    inputs = DigestInputs(
        period=DateRange(start=date(2026, 1, 1), end=date(2026, 1, 7)), net_new=[view]
    )

    rendered = render_markdown(
        assemble_digest(inputs.period, inputs=inputs, config=AppConfig(tier_bounds=bounds))
    )

    assert "Opportunity: High" in rendered
    assert "Opportunity: Moderate" not in rendered


@pytest.mark.parametrize(
    "point,word",
    [
        (None, "Unassessed"),
        (0, "Early"),
        (25, "Early"),
        (44.99, "Early"),
        (45, "Moderate"),
        (64.99, "Moderate"),
        (65, "High"),
        (100, "High"),
    ],
)
def test_opportunity_word_boundaries(point: float | None, word: str) -> None:
    assert opportunity_band(point) == word
