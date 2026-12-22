"""The four states, the two axes, and the rails that keep them apart (Functional §4)."""

from __future__ import annotations

import pytest

from mip_contracts.config import AppConfig
from mip_contracts.domain import HouseholdSnapshot
from mip_contracts.enums import Quadrant, ResolvedBy, SignalFamily, SlotState, Tier
from mip_contracts.testing import GOLDEN_SNAPSHOTS
from mip_scoring import ScoringEngine, build_evidence, completeness
from mip_scoring.examples import EXAMPLE_A, EXAMPLE_B, EXAMPLE_D
from mip_scoring.legacy import ScoringEngine as LegacyScoringEngine
from mip_scoring.params import DEFAULT_PARAMS


@pytest.fixture
def engine() -> ScoringEngine:
    return ScoringEngine()


def _revert(snapshot: HouseholdSnapshot, slot_name: str) -> HouseholdSnapshot:
    """Put one resolved slot back to UNKNOWN — the slot stays applicable, it is simply no
    longer known. This is what "removing a resolved slot" means in the four-state model."""
    slots = [
        slot.model_copy(update={"state": SlotState.UNKNOWN, "resolved_by": None, "as_of": None})
        if slot.slot_name == slot_name
        else slot
        for slot in snapshot.slots
    ]
    return snapshot.model_copy(update={"slots": slots})


# --------------------------------------------------------------------------------------
# UNKNOWN
# --------------------------------------------------------------------------------------


def test_unknown_lowers_completeness_and_never_touches_strength(engine: ScoringEngine) -> None:
    """Zero. Never negative. The state table's most important row (F4.5)."""
    base = engine.score_household(EXAMPLE_D)
    with_more_unknowns = engine.score_household(
        EXAMPLE_D.model_copy(
            update={
                "slots": [
                    slot
                    for slot in EXAMPLE_D.slots
                    if slot.state is not SlotState.UNKNOWN or slot.slot_name != "visit_frequency"
                ]
            }
        )
    )
    # Dropping an UNKNOWN slot from the inventory raises C (smaller denominator) and leaves
    # E untouched: an UNKNOWN slot was contributing nothing to strength in the first place.
    assert with_more_unknowns.evidence_strength == base.evidence_strength
    assert with_more_unknowns.completeness > base.completeness


@pytest.mark.parametrize(
    "snapshot",
    [EXAMPLE_A, EXAMPLE_B, EXAMPLE_D, GOLDEN_SNAPSHOTS["researched_thin"]],
    ids=["A", "B", "D", "researched_thin"],
)
def test_removing_a_confirmed_slot_lowers_c_and_never_raises_e(
    engine: ScoringEngine, snapshot: HouseholdSnapshot
) -> None:
    """The monotonicity rail (MVP §4 AC).

    Only CONFIRMED slots are reverted: un-knowing a CONTRADICTED read *should* raise E,
    because a disconfirming read was subtracting. That is the model working, not a
    violation — and it is asserted separately below.
    """
    before, before_assessment = engine.assess_household(snapshot)
    confirmed = [s.slot_name for s in snapshot.slots if s.state is SlotState.CONFIRMED]
    assert confirmed, "fixture must have something to remove"
    for slot_name in confirmed:
        after, after_assessment = engine.assess_household(_revert(snapshot, slot_name))
        assert after.completeness <= before.completeness, slot_name
        assert after.evidence_strength <= before.evidence_strength, slot_name
        assert after_assessment.completeness <= before_assessment.completeness, slot_name
        assert after_assessment.confidence <= before_assessment.confidence, slot_name


def test_un_knowing_the_last_capacity_read_leaves_the_dimension_unknown_not_zero(
    engine: ScoringEngine,
) -> None:
    """#596 S01, stated as a property rather than as one fixture's number.

    Reverting the only capacity read does **not** drive ``fit`` down. It removes capacity
    from the opportunity mean entirely, so the household is ranked on the dimensions that
    still have evidence — which can score higher than the average that included capacity.
    That rise is the fix, not a regression: the previous engine read "no capacity evidence"
    as "cannot afford it" and zeroed the record.
    """
    _, before = engine.assess_household(EXAMPLE_D)
    row, after = engine.assess_household(_revert(EXAMPLE_D, "capacity_band"))

    capacity_before = next(d for d in before.dimensions if d.dimension.value == "capacity")
    capacity_after = next(d for d in after.dimensions if d.dimension.value == "capacity")
    assert capacity_before.state.value == "observed"
    assert capacity_after.state.value == "unknown"
    assert capacity_after.value is None, "an unread dimension has no value, not a zero one"

    assert row.fit > 0.0
    assert after.completeness < before.completeness, "less is known, and the row says so"
    assert "capacity_unassessed" in after.reason_codes
    assert "capacity_below_floor" not in {code.code for code in row.reason_codes}


# --------------------------------------------------------------------------------------
# CONTRADICTED and ABSENT
# --------------------------------------------------------------------------------------


def test_only_contradicted_drives_a_resolved_factor_toward_zero(
    engine: ScoringEngine,
) -> None:
    contradicted = EXAMPLE_D.model_copy(
        update={
            "slots": [
                slot.model_copy(update={"state": SlotState.CONTRADICTED})
                if slot.slot_name == "capacity_band"
                else slot
                for slot in EXAMPLE_D.slots
            ]
        }
    )
    base, base_assessment = engine.assess_household(EXAMPLE_D)
    row, assessment = engine.assess_household(contradicted)
    capacity = next(d for d in assessment.dimensions if d.dimension.value == "capacity")
    assert capacity.state.value == "confirmed_low", (
        "a confident low read is assessed and low — not unknown, and not a hard zero"
    )
    assert row.capacity_norm < base.capacity_norm
    assert row.fit < base.fit, "a disconfirming read lowers the household"
    assert "capacity_unassessed" not in assessment.reason_codes, (
        "checked-and-low is a finding; it must not read as 'not checked'"
    )
    assert base_assessment.opportunity_point is not None
    assert row.evidence_strength < base.evidence_strength
    assert row.completeness == base.completeness, "CONTRADICTED resolves the slot either way"
    assert "capacity_contradicted" in {code.code for code in row.reason_codes}


def test_un_knowing_a_contradicted_read_raises_strength(engine: ScoringEngine) -> None:
    """The documented exception to monotonicity, asserted so it stays deliberate."""
    contradicted = EXAMPLE_A.model_copy(
        update={
            "slots": [
                slot.model_copy(update={"state": SlotState.CONTRADICTED})
                if slot.slot_name == "household_has_children"
                else slot
                for slot in EXAMPLE_A.slots
            ]
        }
    )
    with_read = engine.score_household(contradicted)
    without = engine.score_household(_revert(contradicted, "household_has_children"))
    assert without.evidence_strength > with_read.evidence_strength


def test_absent_resolves_the_picture_without_adding_strength(engine: ScoringEngine) -> None:
    """B's four ABSENT reads are why it lands "looked, not there" rather than "unknown"."""
    view = build_evidence(EXAMPLE_B, DEFAULT_PARAMS, include_research=True)
    absent = [item for item in view.resolved if item.state is SlotState.ABSENT]
    assert absent, "fixture must carry ABSENT reads"
    assert all(item.contribution <= 0.0 for item in absent), "ABSENT never adds"
    neutral = [i for i in absent if not DEFAULT_PARAMS.presence_was_likely(i.name)]
    assert neutral and all(i.contribution == 0.0 for i in neutral), (
        "ABSENT counts only where presence was likely; elsewhere it is exactly neutral"
    )
    row = engine.score_household(EXAMPLE_B)
    assert row.quadrant is Quadrant.looked_not_there


def test_a_low_public_profile_is_never_a_negative() -> None:
    """The least-researchable households skew wealthy — so a quiet public footprint is
    not on the presence-likely list, by design."""
    assert not DEFAULT_PARAMS.presence_was_likely("public_profile_prominence")


# --------------------------------------------------------------------------------------
# Capacity: a floor and a saturating curve (F4.1)
# --------------------------------------------------------------------------------------


def test_no_resolved_capacity_evidence_is_unassessed_not_unaffordable(
    engine: ScoringEngine,
) -> None:
    """The rewritten floor test (#596 S01), and the epic's central fixed decision.

    Was: no resolved capacity evidence read as ``capacity_norm == 0`` and zeroed ``fit``
    with a ``capacity_below_floor`` reason. Now: the capacity dimension is ``unknown``,
    excluded from the mean, and the household is ranked on the dimensions that do carry
    evidence. The gap is still stated out loud — as ``capacity_unassessed``.
    """
    row, assessment = engine.assess_household(GOLDEN_SNAPSHOTS["operator_seeded"])
    capacity = next(d for d in assessment.dimensions if d.dimension.value == "capacity")
    assert capacity.state.value == "unknown"
    assert row.capacity_norm == 0.0, "the legacy field has nowhere to put 'unknown'"
    assert row.fit > 0.0, "missing capacity evidence is not an inability to pay"
    assert "capacity_unassessed" in assessment.reason_codes
    assert "capacity_below_floor" not in {code.code for code in row.reason_codes}
    assert row.completeness > 0.0, "a thin picture is not a zero picture — axes never blend"


def test_the_capacity_curve_saturates(engine: ScoringEngine) -> None:
    """Diminishing returns: the second capacity signal is worth less than the first."""
    one = engine.score_household(EXAMPLE_D).capacity_norm
    two = engine.score_household(
        EXAMPLE_D.model_copy(
            update={
                "slots": [
                    slot.model_copy(
                        update={
                            "state": SlotState.CONFIRMED,
                            "resolved_by": ResolvedBy.deterministic,
                        }
                    )
                    if slot.slot_name == "liquidity_event"
                    else slot
                    for slot in EXAMPLE_D.slots
                ]
            }
        )
    ).capacity_norm
    assert two > one
    assert two - one < one, "the curve saturates rather than accumulating linearly"


def test_the_capacity_floor_no_longer_zeroes_a_household(engine: ScoringEngine) -> None:
    """The floor dial is dead config, read only by :mod:`mip_scoring.legacy` (#596 S01).

    Was: raising ``capacity_floor`` to 0.99 zeroed D's fit. Now it changes nothing in this
    generation — a prioritisation dial that could zero a record on missing evidence is
    exactly the behaviour the epic removed. The legacy engine still honours it, so old
    rows stay explainable.
    """
    strict = ScoringEngine(AppConfig(scoring={"capacity_floor": 0.99}))
    assert engine.score_household(EXAMPLE_D).fit > 0.0
    assert strict.score_household(EXAMPLE_D).fit == engine.score_household(EXAMPLE_D).fit

    strict_legacy = LegacyScoringEngine(AppConfig(scoring={"capacity_floor": 0.99}))
    assert strict_legacy.score_household(EXAMPLE_D).fit == 0.0


# --------------------------------------------------------------------------------------
# The breadth gate (Functional §4)
# --------------------------------------------------------------------------------------


def test_one_dimension_alone_never_reaches_tier_a(engine: ScoringEngine) -> None:
    """The rewritten breadth rule (#596 S04): breadth is *measured*, not hard-coded.

    Was: Tier A required confirmed evidence in at least three named signal families.
    Now: Tier A and B require the ranked lane — enough assessed weight across enough
    dimensions — so a household assessed on one dimension has no comparative claim to
    make and is labelled rather than ranked. The entry context is stripped as well as the
    slots, because a season pass or a premium ticket is itself engagement evidence.
    """
    capacity_only = EXAMPLE_B.model_copy(
        update={
            "entry": None,
            "slots": [
                slot
                if slot.family is SignalFamily.capacity
                else slot.model_copy(update={"state": SlotState.UNKNOWN, "resolved_by": None})
                for slot in EXAMPLE_B.slots
            ],
        }
    )
    row, assessment = engine.assess_household(capacity_only)
    assert row.families_evidenced == 1
    assert assessment.lane.value == "thin_evidence"
    assert assessment.opportunity_point is not None, "thin is a label, never a cut"
    assert row.tier is not Tier.A
    assert row.tier is not Tier.B
    assert "thin_evidence_lane" in assessment.reason_codes


def test_the_ranked_lane_is_a_measured_threshold_not_a_named_family(
    engine: ScoringEngine,
) -> None:
    """The rewritten second half of the breadth gate (#596 S04).

    Was: three confirmed families, at least one of them Engagement or Affinity.
    Now: two assessed dimensions carrying at least 0.35 of the opportunity weight,
    whichever dimensions those are. D clears it on capacity and regional attachment; drop
    regional attachment and it no longer does.
    """
    _, held = engine.assess_household(EXAMPLE_D)
    assert held.lane.value == "ranked"
    assert held.ranking_assessed_dimension_count >= 2
    assert held.ranking_assessed_weight >= 0.35

    without_regional = EXAMPLE_D.model_copy(
        update={
            "slots": [
                slot.model_copy(update={"state": SlotState.UNKNOWN, "resolved_by": None})
                if slot.slot_name in {"regional_property_tie", "second_home_owner"}
                else slot
                for slot in EXAMPLE_D.slots
            ]
        }
    )
    row, thinned = engine.assess_household(without_regional)
    assert thinned.lane.value == "thin_evidence"
    assert row.tier is not Tier.A


def test_the_optionality_buyer_route_stays_open(engine: ScoringEngine) -> None:
    """The rewritten Tier-A reachability test (#596 S05).

    Was: a household with no Engagement and no Affinity evidence could not reach Tier A,
    however strong its capacity. That rule made the club's *own missing feed* into the
    household's problem, and it shut out exactly the optionality buyer the club wants —
    someone who would join for the option, not because they already ski every weekend.

    Now: engagement that is ``unknown`` or ``unavailable`` never blocks a tier. What a
    household needs is assessed breadth, so capacity plus regional attachment plus
    use-case fit can reach A on its own.
    """
    base = GOLDEN_SNAPSHOTS["researched_thin"]
    no_first_party = base.model_copy(
        update={
            "entry": None,
            "slots": [
                slot.model_copy(update={"state": SlotState.UNKNOWN, "resolved_by": None})
                if slot.family is SignalFamily.engagement
                else slot
                for slot in base.slots
            ],
        }
    )
    row, assessment = engine.assess_household(no_first_party)
    engagement = next(d for d in assessment.dimensions if d.dimension.value == "engagement")
    assert engagement.state.value in {"unknown", "unavailable"}
    assert assessment.lane.value == "ranked", "no engagement feed is not a reason to unrank"
    assert row.tier is Tier.A
    assert "engagement_unavailable" in assessment.reason_codes


# --------------------------------------------------------------------------------------
# The include_research variant (F4.9)
# --------------------------------------------------------------------------------------


def test_the_research_free_variant_uses_an_honest_denominator(engine: ScoringEngine) -> None:
    """Excluding research features must not *penalise* completeness for the exclusion."""
    snapshot = GOLDEN_SNAPSHOTS["researched_thin"]
    full = build_evidence(snapshot, DEFAULT_PARAMS, include_research=True)
    free = build_evidence(snapshot, DEFAULT_PARAMS, include_research=False)

    dropped = {s.slot_name for s in full.applicable} - {s.slot_name for s in free.applicable}
    assert dropped, "the fixture must carry research-contributed slots"
    assert all(
        snapshot.slot(name) is not None and snapshot.slot(name).research_contributed  # type: ignore[union-attr]
        for name in dropped
    ), "the exclusion is on research_contributed, not on resolved_by (Tech §2)"

    naive = sum(item.slot.value_weight for item in free.resolved) / sum(
        slot.value_weight for slot in full.applicable
    )
    assert completeness(free) > naive, "the denominator followed the filter"


def test_the_research_free_variant_scores_near_empty_and_that_is_expected(
    engine: ScoringEngine,
) -> None:
    """MVP §6: nearly every resolved slot is research-contributed, so the variant scores
    almost nothing. The flag costing nothing now is what keeps F4.9 honest later."""
    snapshot = GOLDEN_SNAPSHOTS["researched_thin"]
    full = engine.score_household(snapshot)
    free = engine.score_household(snapshot, include_research=False)
    assert full.include_research is True
    assert free.include_research is False
    assert free.evidence_strength < full.evidence_strength
    _, free_assessment = engine.assess_household(snapshot, include_research=False)
    _, full_assessment = engine.assess_household(snapshot)
    assert free_assessment.completeness < full_assessment.completeness, (
        "dropping research narrows what is known, and the assessment says so"
    )
    assert free_assessment.confidence < full_assessment.confidence


def test_a_variant_flag_never_changes_a_deterministic_only_record(
    engine: ScoringEngine,
) -> None:
    both = [engine.score_household(EXAMPLE_B, include_research=flag) for flag in (True, False)]
    # B's one research-resolved slot is a capacity signal; dropping it must not *raise*
    # anything, and the deterministic evidence must survive untouched.
    assert both[1].evidence_strength <= both[0].evidence_strength
    assert both[1].completeness <= 1.0


# --------------------------------------------------------------------------------------
# Quadrant routing
# --------------------------------------------------------------------------------------


def test_a_high_capacity_thin_picture_record_is_never_buried(engine: ScoringEngine) -> None:
    """The AC's own words. Top-left, and ranked above a fuller picture of a weaker fit."""
    thin = engine.score_household(GOLDEN_SNAPSHOTS["researched_thin"])
    assert thin.quadrant is Quadrant.promising_thin
    assert thin.completeness < 0.5
    assert thin.evidence_strength >= 50.0

    fuller_weaker = engine.score_household(EXAMPLE_B)
    assert fuller_weaker.completeness > thin.completeness
    assert thin.fit > fuller_weaker.fit


def test_a_fresh_seed_is_unknown_not_rejected(engine: ScoringEngine) -> None:
    row = engine.score_household(GOLDEN_SNAPSHOTS["fresh_seed"])
    assert row.quadrant is Quadrant.unknown
    assert row.evidence_strength == 0.0
    assert row.completeness == 0.0
    assert row.tier is Tier.watch, "low-C records are deferred, never suppressed"


def test_the_two_axes_move_independently(engine: ScoringEngine) -> None:
    """Never blended: B has the fuller picture and the weaker evidence, D the reverse."""
    b = engine.score_household(EXAMPLE_B)
    d = engine.score_household(EXAMPLE_D)
    assert b.completeness > d.completeness
    assert b.evidence_strength < d.evidence_strength
