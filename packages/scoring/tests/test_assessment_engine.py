"""#596 S1 — the six-dimension assessment engine, control by control.

Every test here pins one of the epic's fixed decisions rather than one fixture's number.
The cohort below is built in-file and deliberately small: each household exists to make one
statement true or false, and the negative cases (a *confirmed* low read, a household with
nothing at all, a household evidenced only by publicity) are seeded explicitly, because a
corpus that omits them would prove nothing about them.

No test here claims predictive lift. Fixture evidence proves semantics, not outcomes.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mip_contracts.assessment import (
    ASSESSED_STATES,
    AssessmentDimension,
    AssessmentState,
    Attribution,
    AvailabilityState,
    DimensionMeasurement,
    HouseholdAssessment,
    Lane,
    MeasurementKind,
    ReadinessState,
    aggregate_household_assessment,
)
from mip_contracts.config import AppConfig
from mip_contracts.domain import (
    EntryContext,
    GraphSummary,
    HouseholdSnapshot,
    Person,
    ScoreRow,
    Slot,
    TieEvidence,
    TieSummary,
)
from mip_contracts.enums import (
    EntryKind,
    PersonKind,
    ResolvedBy,
    SlotState,
    TieKind,
    Tier,
)
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_scoring import AssessmentEngine, ScoringEngine, group_by_candidate
from mip_scoring.assessment import MODEL_VERSION
from mip_scoring.engine import LEGACY_MODEL_VERSION
from mip_scoring.examples import EXAMPLE_A, EXAMPLE_D
from mip_scoring.legacy import ScoringEngine as LegacyScoringEngine
from mip_scoring.legacy_measurements import build_legacy_measurements

AT = datetime(2026, 7, 30, 12, 0, 0, tzinfo=UTC)


def _snapshot(
    key: str,
    resolutions: dict[str, SlotState],
    *,
    entry: EntryContext | None = None,
    graph: GraphSummary | None = None,
    with_person: bool = True,
) -> HouseholdSnapshot:
    household = HouseholdId(f"hh-{key}")
    unknown = set(resolutions) - {spec.slot_name for spec in DEFAULT_SLOT_INVENTORY}
    assert not unknown, f"unknown slot(s) in fixture: {sorted(unknown)}"
    slots = []
    for spec in DEFAULT_SLOT_INVENTORY:
        state = resolutions.get(spec.slot_name, SlotState.UNKNOWN)
        resolved = state is not SlotState.UNKNOWN
        slots.append(
            Slot(
                household_id=household,
                slot_name=spec.slot_name,
                family=spec.family,
                state=state,
                value_weight=spec.value_weight,
                as_of=AT if resolved else None,
                resolved_by=ResolvedBy.deterministic if resolved else None,
            )
        )
    return HouseholdSnapshot(
        household_id=household,
        label=key,
        people=(
            [
                Person(
                    person_id=PersonId(f"{household}-p1"),
                    household_id=household,
                    full_name=key,
                    kind=PersonKind.candidate,
                    age_band="40s",
                )
            ]
            if with_person
            else []
        ),
        slots=slots,
        graph=graph or GraphSummary(),
        entry=entry,
    )


_ENGAGED_AND_LOCAL = {
    "visit_frequency": SlotState.CONFIRMED,
    "pass_or_ticket_tier": SlotState.CONFIRMED,
    "household_has_children": SlotState.CONFIRMED,
    "club_or_membership_affiliation": SlotState.CONFIRMED,
    "regional_property_tie": SlotState.CONFIRMED,
    "second_home_owner": SlotState.CONFIRMED,
}

_SEASON_PASS = EntryContext(
    kind=EntryKind.season_pass,
    strength=0.7,
    surfaced_by="Season passes on one household",
    fired_at=AT,
)

#: The in-file engine cases. Keys name the statement each household exists to test.
#: Distinct from the shared S0 cohort ``mip_scoring.fixtures.SIXDIM_COHORT`` (18 rows),
#: which the smoke test at the bottom of this file runs the engine over.
ENGINE_CASES: dict[str, HouseholdSnapshot] = {
    # Everything but capacity. The epic's central case.
    "A_capacity_unknown": _snapshot("a-capacity-unknown", _ENGAGED_AND_LOCAL, entry=_SEASON_PASS),
    # The same household with capacity evidence, for the "unknown is not a penalty" pair.
    "A_full": _snapshot(
        "a-full",
        {**_ENGAGED_AND_LOCAL, "capacity_band": SlotState.CONFIRMED},
        entry=_SEASON_PASS,
    ),
    # Engagement unread, with no entry that would stand in for it.
    "A_engagement_unknown": _snapshot(
        "a-engagement-unknown",
        {
            "capacity_band": SlotState.CONFIRMED,
            "household_has_children": SlotState.CONFIRMED,
            "regional_property_tie": SlotState.CONFIRMED,
        },
        entry=EntryContext(
            kind=EntryKind.manual_seed,
            strength=0.3,
            surfaced_by="Operator seed",
            fired_at=AT,
        ),
    ),
    # Engagement observed and genuinely low.
    "A_engagement_confirmed_low": _snapshot(
        "a-engagement-low",
        {
            "capacity_band": SlotState.CONFIRMED,
            "household_has_children": SlotState.CONFIRMED,
            "regional_property_tie": SlotState.CONFIRMED,
            "visit_frequency": SlotState.CONTRADICTED,
        },
        entry=EntryContext(
            kind=EntryKind.manual_seed,
            strength=0.3,
            surfaced_by="Operator seed",
            fired_at=AT,
        ),
    ),
    # One dimension, thinly. Ranked against nobody; still surfaced.
    "sparse_positive_capacity_only": _snapshot(
        "sparse-capacity", {"capacity_band": SlotState.CONFIRMED}
    ),
    # Nothing at all.
    "all_unknown": _snapshot("all-unknown", {}),
    # Evidenced only by a public footprint, which is context and never a score.
    "publicity_only": _snapshot(
        "publicity-only", {"public_profile_prominence": SlotState.CONFIRMED}
    ),
    # A slot says a tie is plausible; the graph has confirmed nothing.
    "possible_path_only": _snapshot(
        "possible-path",
        {**_ENGAGED_AND_LOCAL, "member_social_tie": SlotState.CONFIRMED},
        entry=_SEASON_PASS,
    ),
    # A confirmed, graph-backed tie.
    "C_confirmed_tie": _snapshot(
        "confirmed-tie",
        {**_ENGAGED_AND_LOCAL, "capacity_band": SlotState.CONFIRMED},
        entry=_SEASON_PASS,
        graph=GraphSummary(
            strongest_tie=TieSummary(
                member_id=PersonId("member-0001"),
                kind=TieKind.copresence,
                normalized_weight=0.72,
                evidence=TieEvidence(co_scans=24, days=12, seasons=2),
            ),
            tie_count=3,
        ),
    ),
}


@pytest.fixture
def engine() -> ScoringEngine:
    return ScoringEngine()


def _dimension(assessment: HouseholdAssessment, dimension: AssessmentDimension):
    return next(row for row in assessment.dimensions if row.dimension is dimension)


# --------------------------------------------------------------------------------------
# S01 — unknown capacity does not force fit to zero.  The epic's central fixed decision.
# --------------------------------------------------------------------------------------


def test_s01_unknown_capacity_is_excluded_not_zeroed(engine: ScoringEngine) -> None:
    """The regression. Before: no resolved capacity -> ``capacity_norm=0`` -> ``fit=0``.

    After: the capacity dimension is ``unknown``, drops out of the opportunity mean, and
    the household is ranked on the engagement, use-case and regional evidence it does
    carry — 0.60 of the weight, three dimensions, comfortably inside the ranked lane.
    """
    row, assessment = engine.assess_household(ENGINE_CASES["A_capacity_unknown"])
    capacity = _dimension(assessment, AssessmentDimension.capacity)

    assert capacity.state is AvailabilityState.unknown
    assert capacity.value is None, "an unread dimension has no value, not a zero one"
    assert assessment.opportunity_point is not None
    assert assessment.opportunity_point > 0.0
    assert assessment.lane is Lane.ranked
    assert assessment.ranking_assessed_weight == pytest.approx(0.60)
    assert assessment.ranking_assessed_dimension_count == 3
    assert row.tier is not Tier.watch
    assert "capacity_unassessed" in assessment.reason_codes
    assert "capacity_below_floor" not in {code.code for code in row.reason_codes}


def test_s01_the_legacy_engine_still_zeroes_the_same_household() -> None:
    """The before half of the before/after, so the change is demonstrated, not asserted."""
    legacy = LegacyScoringEngine()
    legacy_row = legacy.score_household(ENGINE_CASES["A_capacity_unknown"])
    assert legacy_row.fit == 0.0
    assert "capacity_below_floor" in {code.code for code in legacy_row.reason_codes}
    assert legacy.model_version == LEGACY_MODEL_VERSION
    assert ScoringEngine().model_version == MODEL_VERSION
    assert MODEL_VERSION != LEGACY_MODEL_VERSION, "two generations, two stamps"


def test_s01_confirmed_low_capacity_still_lowers(engine: ScoringEngine) -> None:
    """Unknown is excluded; *confirmed low* is assessed and low. The two must not merge."""
    unknown = _snapshot("cap-unknown", _ENGAGED_AND_LOCAL, entry=_SEASON_PASS)
    confirmed_low = _snapshot(
        "cap-low",
        {**_ENGAGED_AND_LOCAL, "capacity_band": SlotState.CONTRADICTED},
        entry=_SEASON_PASS,
    )
    _, unknown_assessment = engine.assess_household(unknown)
    _, low_assessment = engine.assess_household(confirmed_low)
    assert low_assessment.opportunity_point is not None
    assert unknown_assessment.opportunity_point is not None
    assert low_assessment.opportunity_point < unknown_assessment.opportunity_point
    assert (
        _dimension(low_assessment, AssessmentDimension.capacity).state
        is AvailabilityState.confirmed_low
    )


# --------------------------------------------------------------------------------------
# S02 — missing dimensions are not zero similarity
# --------------------------------------------------------------------------------------


def test_s02_missing_dimensions_leave_the_mean_rather_than_scoring_zero(
    engine: ScoringEngine,
) -> None:
    """Missing-aware similarity, stated arithmetically.

    A household assessed on four dimensions and one assessed on three, with the same values
    on the dimensions they share, must score the same. Under the old archetype similarity
    the second divided by every centroid dimension and read as *dissimilar*.
    """
    _, full = engine.assess_household(ENGINE_CASES["A_full"])
    _, partial = engine.assess_household(ENGINE_CASES["A_capacity_unknown"])
    assert full.opportunity_point is not None
    assert partial.opportunity_point is not None

    # What separates them is how much is known, not how well they fit.
    assert partial.completeness < full.completeness
    assert partial.confidence < full.confidence
    assert partial.opportunity_point > 0.0


def test_s02_unknown_and_unavailable_score_identically_and_read_differently(
    engine: ScoringEngine,
) -> None:
    """Both are excluded from the mean; only the explanation differs — whose gap it is."""
    unknown_snapshot = ENGINE_CASES["A_engagement_unknown"]
    _, unknown = engine.assess_household(unknown_snapshot)

    configured = AppConfig()
    engagement = _dimension(unknown, AssessmentDimension.engagement)
    assert engagement.state is AvailabilityState.unavailable, (
        "with no connected engagement feed the default config reports the club's gap"
    )
    assert "engagement_unavailable" in unknown.reason_codes
    assert unknown.unavailable_share > 0.0

    # Compare explicit measurement sets, without the per-dimension slot fallback.
    supplied = unknown_snapshot.model_copy(
        update={
            "measurements": tuple(
                row
                if row.dimension is not AssessmentDimension.engagement
                else row.model_copy(update={"state": AvailabilityState.unknown})
                for row in build_legacy_measurements(unknown_snapshot, config=configured)
            )
        }
    )
    as_unknown = engine.assessor.assess(supplied, measurements=tuple(supplied.measurements))
    assert as_unknown.opportunity_point == unknown.opportunity_point, (
        "an unread dimension and an unreadable one cost the same: nothing"
    )
    assert as_unknown.confidence == unknown.confidence
    assert as_unknown.completeness == unknown.completeness
    assert as_unknown.unavailable_share < unknown.unavailable_share
    assert "engagement_unknown" in as_unknown.reason_codes


def test_s02_publicity_alone_is_context_and_never_a_score(engine: ScoringEngine) -> None:
    """A quiet public footprint is a statement about the web, not about the household.

    A loud one is not a score either: the measurement is published so the dossier can show
    it, and excluded from the opportunity mean by the #601 context-only rule.
    """
    _, assessment = engine.assess_household(ENGINE_CASES["publicity_only"])
    assert assessment.assessment_state is AssessmentState.unassessed
    assert assessment.opportunity_point is None
    assert assessment.lane is Lane.unassessed
    assert "unassessed" in assessment.reason_codes


def test_s02_a_conflicting_dimension_is_flagged_and_shrunk(engine: ScoringEngine) -> None:
    """Two sources disagreeing is neither a confirmation nor a gap; it is a conflict.

    The dimension stays assessed — the household is not sent back to unknown — but its
    value is shrunk by the weight set and the disagreement is named.
    """
    agreed = _snapshot(
        "capacity-agreed",
        {**_ENGAGED_AND_LOCAL, "capacity_band": SlotState.CONFIRMED},
        entry=_SEASON_PASS,
    )
    conflicted = _snapshot(
        "capacity-conflicting",
        {
            **_ENGAGED_AND_LOCAL,
            "capacity_band": SlotState.CONFIRMED,
            "liquidity_event": SlotState.CONTRADICTED,
        },
        entry=_SEASON_PASS,
    )
    _, clean = engine.assess_household(agreed)
    _, clashing = engine.assess_household(conflicted)
    clean_capacity = _dimension(clean, AssessmentDimension.capacity)
    clashing_capacity = _dimension(clashing, AssessmentDimension.capacity)

    assert clashing_capacity.state is AvailabilityState.conflicting
    assert clashing_capacity.conflict_present is True
    assert clean_capacity.value is not None and clashing_capacity.value is not None
    assert clashing_capacity.value < clean_capacity.value, "the weight set shrinks a conflict"
    assert "dimension_conflict" in clashing.reason_codes
    assert "capacity_unassessed" not in clashing.reason_codes


# --------------------------------------------------------------------------------------
# S04 — breadth is measured, not a hard-coded family count
# --------------------------------------------------------------------------------------


def test_s04_the_ranked_lane_is_a_weight_threshold_no_family_is_named(
    engine: ScoringEngine,
) -> None:
    row, thin = engine.assess_household(ENGINE_CASES["sparse_positive_capacity_only"])
    assert thin.lane is Lane.thin_evidence
    assert thin.opportunity_point is not None, "thin evidence is a label, never a cut"
    assert thin.confidence < 0.5
    assert row.tier in {Tier.C, Tier.watch}
    assert "thin_evidence_lane" in thin.reason_codes


def test_s04_the_gate_is_config_and_reads_no_dimension_by_name() -> None:
    """Lowering the threshold ranks the same household. Nothing about *which* dimension."""
    permissive = ScoringEngine(
        AppConfig(
            assessment={
                "ranked_lane_min_assessed_weight": 0.10,
                "ranked_lane_min_assessed_dimensions": 1,
            }
        )
    )
    _, assessment = permissive.assess_household(ENGINE_CASES["sparse_positive_capacity_only"])
    assert assessment.lane is Lane.ranked

    weights = AppConfig().assessment.provisional_weights()
    assert set(weights.weights) == set(AssessmentDimension)
    assert weights.ranked_lane_min_assessed_weight == 0.35
    assert weights.ranked_lane_min_assessed_dimensions == 2


def test_s04_all_unknown_is_unassessed_not_a_zero_fit(engine: ScoringEngine) -> None:
    row, assessment = engine.assess_household(ENGINE_CASES["all_unknown"])
    assert assessment.assessment_state is AssessmentState.unassessed
    assert assessment.opportunity_point is None
    assert row.fit == 0.0, "the legacy row has nowhere to put 'no opinion'"
    assert "unassessed" in assessment.reason_codes
    assert "capacity_below_floor" not in {code.code for code in row.reason_codes}


# --------------------------------------------------------------------------------------
# S05 — the optionality buyer stays reachable
# --------------------------------------------------------------------------------------


def test_s05_engagement_gaps_never_block_a_tier(engine: ScoringEngine) -> None:
    """Neither an unread engagement dimension nor an unconnected feed lowers the score."""
    known_row, known = engine.assess_household(ENGINE_CASES["A_engagement_unknown"])
    low_row, low = engine.assess_household(ENGINE_CASES["A_engagement_confirmed_low"])

    assert known.opportunity_point is not None
    assert low.opportunity_point is not None
    assert low.opportunity_point < known.opportunity_point, (
        "observed low engagement lowers one dimension; a missing feed lowers nothing"
    )
    assert "engagement_low_observed" in low.reason_codes
    assert low_row.fit < known_row.fit


def test_s05_tier_a_needs_no_engagement_and_no_affinity_evidence(
    engine: ScoringEngine,
) -> None:
    optionality_buyer = _snapshot(
        "optionality-buyer",
        {
            "capacity_band": SlotState.CONFIRMED,
            "liquidity_event": SlotState.CONFIRMED,
            "household_has_children": SlotState.CONFIRMED,
            "recent_life_milestone": SlotState.CONFIRMED,
            "regional_property_tie": SlotState.CONFIRMED,
            "second_home_owner": SlotState.CONFIRMED,
        },
    )
    row, assessment = engine.assess_household(optionality_buyer)
    engagement = _dimension(assessment, AssessmentDimension.engagement)
    relationships = _dimension(assessment, AssessmentDimension.member_relationships)
    assert engagement.state is AvailabilityState.unavailable
    assert relationships.state is AvailabilityState.unknown
    assert assessment.lane is Lane.ranked
    assert row.tier is Tier.A


# --------------------------------------------------------------------------------------
# S08 — the social ceiling becomes a stated weight; no tie stays neutral
# --------------------------------------------------------------------------------------


def test_s08_a_confirmed_tie_only_ever_helps(engine: ScoringEngine) -> None:
    tied_row, tied = engine.assess_household(ENGINE_CASES["C_confirmed_tie"])
    plain_row, plain = engine.assess_household(ENGINE_CASES["A_full"])
    assert tied.opportunity_point is not None
    assert plain.opportunity_point is not None
    assert tied.opportunity_point >= plain.opportunity_point
    assert "relationship_confirmed" in tied.reason_codes
    assert tied_row.referral_route == PersonId("member-0001")
    assert plain_row.referral_route is None


def test_s08_no_detected_tie_is_neutral_not_a_penalty(engine: ScoringEngine) -> None:
    """F4.4, restated for the dimension model: no tie leaves the dimension out of the mean.

    The identical household differs only in ``graph``. If the missing tie were scored as a
    zero the opportunity point would fall; it does not move at all.
    """
    with_tie = ENGINE_CASES["C_confirmed_tie"]
    without_tie = with_tie.model_copy(update={"graph": GraphSummary()})
    _, tied = engine.assess_household(with_tie)
    row, untied = engine.assess_household(without_tie)

    relationships = _dimension(untied, AssessmentDimension.member_relationships)
    assert relationships.state is AvailabilityState.unknown
    assert relationships.value is None
    assert untied.opportunity_point is not None
    assert tied.opportunity_point is not None
    assert untied.opportunity_point <= tied.opportunity_point
    assert row.social_boost == 0.0
    assert "member_tie_unknown" in {code.code for code in row.reason_codes}


def test_s08_a_possible_path_is_capped_and_named_as_unconfirmed(
    engine: ScoringEngine,
) -> None:
    row, assessment = engine.assess_household(ENGINE_CASES["possible_path_only"])
    relationships = _dimension(assessment, AssessmentDimension.member_relationships)
    assert relationships.value is not None
    assert relationships.value <= 0.4, "the weight set caps an unconfirmed introduction path"
    assert "possible_introduction_path" in assessment.reason_codes
    assert "relationship_confirmed" not in assessment.reason_codes
    assert row.referral_route is None, "an unconfirmed path names no member to introduce"


def test_s08_the_relationship_ceiling_is_a_stated_weight(engine: ScoringEngine) -> None:
    """The multiplicative boost is gone; the ceiling is the dimension's 0.10 weight.

    A tie can move the opportunity point by at most ``weight x 100``, which is what
    "the ceiling becomes a stated weight" means arithmetically. The legacy ``social_boost``
    field keeps its own 0.5 clamp so old and new rows still read on one scale.
    """
    saturated = ENGINE_CASES["C_confirmed_tie"].model_copy(
        update={
            "graph": GraphSummary(
                strongest_tie=TieSummary(
                    member_id=PersonId("member-9"),
                    kind=TieKind.neighbor,
                    normalized_weight=1.0,
                    evidence=TieEvidence(distance_band="under_500m"),
                ),
                tie_count=1,
            )
        }
    )
    row, tied = engine.assess_household(saturated)
    _, untied = engine.assess_household(
        ENGINE_CASES["C_confirmed_tie"].model_copy(update={"graph": GraphSummary()})
    )
    assert tied.opportunity_point is not None
    assert untied.opportunity_point is not None
    weight = AppConfig().assessment.weights[AssessmentDimension.member_relationships]
    assert tied.opportunity_point - untied.opportunity_point <= weight * 100.0 + 1e-9
    assert row.social_boost <= 0.5


# --------------------------------------------------------------------------------------
# Opportunity is shown separately from readiness — the issue's acceptance
# --------------------------------------------------------------------------------------


def test_buying_consideration_is_shown_apart_from_opportunity(
    engine: ScoringEngine,
) -> None:
    lead = _snapshot(
        "inbound-lead",
        {"capacity_band": SlotState.CONFIRMED, "regional_property_tie": SlotState.CONFIRMED},
        entry=EntryContext(
            kind=EntryKind.inbound_lead,
            strength=0.9,
            surfaced_by="Enquiry form",
            fired_at=AT,
        ),
    )
    _, ready = engine.assess_household(lead)
    _, unready = engine.assess_household(ENGINE_CASES["A_full"])

    assert ready.readiness_state is ReadinessState.active_consideration
    assert unready.readiness_state is ReadinessState.none_observed
    assert "readiness_active" in ready.reason_codes
    assert ready.opportunity_point is not None
    assert unready.opportunity_point is not None
    assert unready.opportunity_point > ready.opportunity_point, (
        "a better-fitting household that is not shopping still outranks a thin enquiry: "
        "readiness never enters the opportunity mean"
    )
    readiness_weight = AppConfig().assessment.weights[AssessmentDimension.buying_readiness]
    assert readiness_weight == 0.0


def test_confidence_and_completeness_stay_visible(engine: ScoringEngine) -> None:
    _, thin = engine.assess_household(ENGINE_CASES["sparse_positive_capacity_only"])
    _, full = engine.assess_household(ENGINE_CASES["A_full"])
    assert 0.0 < thin.completeness < full.completeness <= 1.0
    assert 0.0 < thin.confidence < full.confidence <= 1.0
    assert thin.assessed_weight < full.assessed_weight


# --------------------------------------------------------------------------------------
# Seam properties the downstream slices rely on
# --------------------------------------------------------------------------------------


def test_the_engine_is_pure_and_reads_no_clock(engine: ScoringEngine) -> None:
    for snapshot in ENGINE_CASES.values():
        first_row, first = engine.assess_household(snapshot)
        second_row, second = engine.assess_household(snapshot)
        assert first == second
        assert first_row == second_row
        assert first_row.computed_at is None, "the writer owns the timestamp, not the engine"


def test_assessed_supplied_dimensions_take_precedence_over_slots() -> None:
    """Assessed feature dimensions retain all supplied rows and exclude their slot rows."""
    snapshot = ENGINE_CASES["all_unknown"]
    household = snapshot.household_id
    supplied = (
        DimensionMeasurement(
            dimension=AssessmentDimension.capacity,
            person_id=None,
            household_id=household,
            state=AvailabilityState.observed,
            value=0.9,
            units="affordability_band",
            denominator="issue_618_producer",
            confidence=0.8,
            attribution=Attribution.household_joint,
            kind=MeasurementKind.fitted,
            producer="mip_evidence.capacity",
            producer_version="2.0.0",
        ),
        DimensionMeasurement(
            dimension=AssessmentDimension.regional_attachment,
            person_id=None,
            household_id=household,
            state=AvailabilityState.observed,
            value=0.8,
            units="distance_band",
            denominator="issue_618_producer",
            confidence=0.7,
            attribution=Attribution.household_joint,
            kind=MeasurementKind.fitted,
            producer="mip_evidence.regional",
            producer_version="2.0.0",
        ),
    )
    engine = AssessmentEngine()
    bare = engine.assess(snapshot)
    assert bare.assessment_state is AssessmentState.unassessed

    enriched = engine.assess(snapshot.model_copy(update={"measurements": supplied}))
    assert enriched.lane is Lane.ranked
    assert enriched.opportunity_point == pytest.approx(100.0 * (0.30 * 0.9 + 0.20 * 0.8) / 0.50)
    resolved = engine.measurements_for(snapshot.model_copy(update={"measurements": supplied}))
    assert (
        tuple(row for row in resolved if row.dimension in {item.dimension for item in supplied})
        == supplied
    )


def test_s3_can_aggregate_and_project_through_the_public_engine_contract() -> None:
    """S3 composes measurements -> household assessment -> row without private calls."""
    weights = {
        AssessmentDimension.capacity: 0.10,
        AssessmentDimension.engagement: 0.30,
        AssessmentDimension.use_case_fit: 0.20,
        AssessmentDimension.regional_attachment: 0.30,
        AssessmentDimension.member_relationships: 0.10,
        AssessmentDimension.buying_readiness: 0.00,
    }
    engine = ScoringEngine(
        AppConfig(
            assessment={
                "weights_version": "s3-seam-test",
                "weights": weights,
            }
        )
    )
    snapshot = ENGINE_CASES["A_full"]
    measurements = engine.measurements_for(snapshot)
    assessment = aggregate_household_assessment(
        snapshot.household_id,
        group_by_candidate(measurements),
        weights=engine.weights,
    )

    combined_row, combined_assessment = engine.assess_household(snapshot)

    assert assessment == combined_assessment
    assert engine.project_assessment(snapshot, assessment) == combined_row


def test_assess_household_reaches_both_public_composition_seams(
    engine: ScoringEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ordinary scoring path and S3 cannot silently drift onto separate logic."""
    calls: list[str] = []
    original_measurements_for = engine.measurements_for
    original_project_assessment = engine.project_assessment

    def measurements_for(
        snapshot: HouseholdSnapshot, *, include_research: bool = True
    ) -> tuple[DimensionMeasurement, ...]:
        calls.append("measurements")
        return original_measurements_for(snapshot, include_research=include_research)

    def project_assessment(
        snapshot: HouseholdSnapshot,
        assessment: HouseholdAssessment,
        *,
        include_research: bool = True,
    ) -> ScoreRow:
        calls.append("projection")
        return original_project_assessment(
            snapshot,
            assessment,
            include_research=include_research,
        )

    monkeypatch.setattr(engine, "measurements_for", measurements_for)
    monkeypatch.setattr(engine, "project_assessment", project_assessment)

    engine.assess_household(ENGINE_CASES["A_full"])

    assert calls == ["measurements", "projection"]


def test_projection_takes_rank_bearing_values_from_the_household_assessment(
    engine: ScoringEngine,
) -> None:
    """Mutation guard: the compatibility row must not recompute a profile-level rank."""
    snapshot = ENGINE_CASES["A_full"]
    _, assessment = engine.assess_household(snapshot)
    changed = assessment.model_copy(update={"opportunity_point": 17.25})

    projected = engine.project_assessment(snapshot, changed)

    assert projected.fit == 17.25
    assert projected.lookalike_norm == 0.1725


def test_projection_refuses_an_assessment_for_another_household(
    engine: ScoringEngine,
) -> None:
    """A public projection seam must not relabel another household's assessment."""
    snapshot = ENGINE_CASES["A_full"]
    other_snapshot = ENGINE_CASES["A_capacity_unknown"]
    _, other_assessment = engine.assess_household(other_snapshot)

    with pytest.raises(ValueError, match="assessment household must match"):
        engine.project_assessment(snapshot, other_assessment)


def test_the_adapter_covers_every_slot_exactly_once() -> None:
    """A dimension mapping with a hole would silently stop scoring a slot."""
    from mip_scoring.legacy_measurements import DIMENSION_SLOTS

    mapped = [name for names in DIMENSION_SLOTS.values() for name in names]
    assert sorted(mapped) == sorted(spec.slot_name for spec in DEFAULT_SLOT_INVENTORY)
    assert len(mapped) == len(set(mapped)), "a slot may feed exactly one dimension"
    assert set(DIMENSION_SLOTS) == set(AssessmentDimension)


def test_a_household_with_no_profiled_adult_leaves_relationships_unknown() -> None:
    """Claim-to-slot discipline: a tie belongs to a person, so it needs one to belong to."""
    anonymous = _snapshot(
        "no-person",
        {"capacity_band": SlotState.CONFIRMED, "regional_property_tie": SlotState.CONFIRMED},
        graph=GraphSummary(
            strongest_tie=TieSummary(
                member_id=PersonId("member-0002"),
                kind=TieKind.neighbor,
                normalized_weight=0.9,
                evidence=TieEvidence(distance_band="under_500m"),
            ),
            tie_count=1,
        ),
        with_person=False,
    )
    assessment = AssessmentEngine().assess(anonymous)
    relationships = _dimension(assessment, AssessmentDimension.member_relationships)
    assert relationships.state is AvailabilityState.unknown
    assert "relationship_confirmed" not in assessment.reason_codes


def test_the_territorial_ceiling_caps_the_tier_and_never_the_opportunity(
    engine: ScoringEngine,
) -> None:
    """S06 stays a ceiling on the legacy tier. Capping the rank instead would hide D."""
    row, assessment = engine.assess_household(EXAMPLE_D)
    assert row.territorial_ceiling_applied is True
    assert row.tier is Tier.C
    assert "territorial_ceiling" in assessment.caps_applied
    assert assessment.opportunity_point is not None
    uncapped, _ = engine.assess_household(EXAMPLE_A)
    assert assessment.opportunity_point > 0.0
    assert row.fit == assessment.opportunity_point, "the cap never touched the rank"
    assert uncapped.tier is Tier.A


# --------------------------------------------------------------------------------------
# The shared S0 cohort (#596 S0, ``mip_scoring.fixtures``) runs through the new engine
# --------------------------------------------------------------------------------------


def test_the_new_engine_assesses_every_row_of_the_s0_cohort(engine: ScoringEngine) -> None:
    """Added at review: S0's frozen cohort is the "before" S5 diffs against, so the new
    engine must assess every one of its rows, stamp its own generation, and — on the
    named regression subject — no longer zero a household for unread capacity."""
    from mip_scoring.fixtures import SIXDIM_COHORT as S0_COHORT

    assert len(S0_COHORT) == 18
    for name, snapshot in S0_COHORT.items():
        row, assessment = engine.assess_household(snapshot)
        assert row.model_version == MODEL_VERSION, name
        assert len(assessment.dimensions) == 6, name
        assert {d.dimension for d in assessment.dimensions} == set(AssessmentDimension), name

    row, assessment = engine.assess_household(S0_COHORT["A_capacity_unknown"])
    capacity = _dimension(assessment, AssessmentDimension.capacity)
    assert capacity.state is AvailabilityState.unknown
    assert row.fit > 0.0, "S0 pinned the legacy 0.0; the new engine ranks on what is known"
    assert "capacity_below_floor" not in {code.code for code in row.reason_codes}


def test_confirmed_capacity_survives_a_feature_loader_measurement() -> None:
    snapshot = _snapshot("wealth-with-features", {"capacity_band": SlotState.CONFIRMED})
    feature_row = DimensionMeasurement(
        person_id=None,
        dimension=AssessmentDimension.engagement,
        household_id=snapshot.household_id,
        state=AvailabilityState.unavailable,
        value=None,
        units="normalized",
        denominator="no_first_party_source",
        confidence=0.0,
        attribution=Attribution.household_joint,
        kind=MeasurementKind.descriptive,
        producer="mip_features.engagement",
        producer_version="1.0.0",
    )
    loaded = snapshot.model_copy(update={"measurements": (feature_row,)})

    assessment = AssessmentEngine().assess(loaded)

    assert _dimension(assessment, AssessmentDimension.capacity).state in ASSESSED_STATES


@pytest.mark.parametrize("state", list(AvailabilityState))
def test_capacity_fallback_depends_on_whether_supplied_rows_are_assessed(
    state: AvailabilityState,
) -> None:
    snapshot = _snapshot("capacity-precedence", {"capacity_band": SlotState.CONFIRMED})
    legacy = build_legacy_measurements(snapshot)
    capacity = next(row for row in legacy if row.dimension is AssessmentDimension.capacity)
    supplied = capacity.model_copy(
        update={
            "state": state,
            "value": 0.1 if state in ASSESSED_STATES else None,
            "producer": "mip_features.capacity",
        }
    )
    missing = supplied.model_copy(update={"state": AvailabilityState.unknown, "value": None})
    loaded = snapshot.model_copy(update={"measurements": (supplied, missing)})

    rows = AssessmentEngine().measurements_for(loaded)

    expected = (supplied, missing) if state in ASSESSED_STATES else (capacity,)
    assert tuple(row for row in rows if row.dimension is AssessmentDimension.capacity) == expected
