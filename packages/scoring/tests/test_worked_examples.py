"""The Functional §4 worked examples A–D — this component's acceptance exam.

The table is canonical across all three spec layers, and Architecture B.9 names these four
the acceptance fixtures. What is asserted here is the *ordering* and the *quadrants*; the
absolute fits in the table (74 / 37 / 100 / ~40) are tuning, and calibrating them against
ten MVP households would be exactly the retuning MVP §6 warns against.
"""

from __future__ import annotations

import pytest

from mip_contracts.enums import Quadrant, Tier
from mip_scoring import ScoringEngine
from mip_scoring.examples import (
    CANONICAL_ORDER,
    EXAMPLE_D,
    EXAMPLE_D_CROSSED,
    WORKED_EXAMPLES,
)


@pytest.fixture
def engine() -> ScoringEngine:
    return ScoringEngine()


def test_the_four_examples_rank_in_the_canonical_order(engine: ScoringEngine) -> None:
    """C > A > D > B — the ordering the Functional table pins.

    D and B sit close together here, as they do in the table itself (~40 against 37): a
    thin picture of a strong fit and a full picture of a weak one are genuinely adjacent.
    The ordering is the assertion; the margin is not.
    """
    fits = {
        key: engine.score_household(example.snapshot).fit
        for key, example in WORKED_EXAMPLES.items()
    }
    ranked = sorted(fits, key=lambda key: fits[key], reverse=True)
    assert tuple(ranked) == CANONICAL_ORDER, fits


def test_b_is_four_times_wealthier_than_a_and_correctly_scores_lower(
    engine: ScoringEngine,
) -> None:
    """The single most load-bearing row in the table.

    B is a ~$25M household and A is a ~$6M household; both read CONFIRMED on capacity,
    because a slot carries a state and not a magnitude. B scores lower because its evidence
    is *narrow* — no regional tie, no life stage, one ticket — which is the system ranking
    fit rather than net worth.
    """
    a = engine.score_household(WORKED_EXAMPLES["A"].snapshot)
    b = engine.score_household(WORKED_EXAMPLES["B"].snapshot)
    assert b.capacity_norm >= a.capacity_norm, "B is the wealthier household"
    assert b.fit < a.fit
    assert b.lookalike_norm < a.lookalike_norm, "the gap is look-alike, not capacity"


def test_a_is_tier_a_territory_with_a_complete_enough_picture(engine: ScoringEngine) -> None:
    row = engine.score_household(WORKED_EXAMPLES["A"].snapshot)
    assert row.tier is Tier.A
    assert row.families_evidenced >= 3
    assert row.quadrant is Quadrant.strong


def test_b_is_looked_at_and_not_there(engine: ScoringEngine) -> None:
    """Low E, high C: deprioritise with confidence. The ABSENT reads bought completeness
    without buying strength — which is precisely what ABSENT is for."""
    row, assessment = engine.assess_household(WORKED_EXAMPLES["B"].snapshot)
    assert row.quadrant is Quadrant.looked_not_there
    assert row.tier is not Tier.A
    assert assessment.completeness < 0.75, "capacity + one ticket is not breadth"
    regional = next(d for d in assessment.dimensions if d.dimension.value == "regional_attachment")
    assert regional.state.value == "confirmed_low", (
        "B was checked against complete county sources and is genuinely not there — a "
        "finding, and it must stay distinguishable from 'not checked'"
    )


def test_c_tops_the_digest_and_carries_a_referral_route(engine: ScoringEngine) -> None:
    row, assessment = engine.assess_household(WORKED_EXAMPLES["C"].snapshot)
    a_row = engine.score_household(WORKED_EXAMPLES["A"].snapshot)
    assert row.fit > a_row.fit, "C is A plus a confirmed tie; the tie only ever helps"
    assert row.tier is Tier.A
    assert row.referral_route is not None, "§5 names a member who could introduce them"
    assert row.social_boost == 0.5, "the legacy boost field is clamped, never uncapped"
    assert "relationship_confirmed" in assessment.reason_codes


def test_d_is_high_capacity_thin_picture_and_lands_top_left(engine: ScoringEngine) -> None:
    """The quadrant the whole two-axis construction exists for.

    An $8M trust-held deed with zero first-party history is the least-researchable kind of
    household, and a blended score would bury it. It must route to "spend more".
    """
    row, assessment = engine.assess_household(EXAMPLE_D)
    assert row.quadrant is Quadrant.promising_thin
    assert row.completeness < 0.5
    assert row.capacity_norm > 0.5
    assert assessment.opportunity_point is not None
    assert assessment.unavailable_share > 0.0, (
        "D's engagement gap is the club's missing feed, not the household's failing, and "
        "the assessment says which"
    )

    buried_below = engine.score_household(WORKED_EXAMPLES["B"].snapshot)
    assert row.fit > buried_below.fit, (
        "a fuller picture of a weaker fit must not outrank a thin picture of a strong one"
    )


def test_d_is_ceiling_armed_c_watch_and_crosses_over_on_behavioural_evidence(
    engine: ScoringEngine,
) -> None:
    """D's whole story: the ceiling holds it at C, and the day a linked person buys a
    ticket the condition clears and the same evidence ranks where it always did."""
    held = engine.score_household(EXAMPLE_D)
    assert held.territorial_ceiling_applied is True
    assert held.tier is Tier.C
    assert "territorial_ceiling" in {code.code for code in held.reason_codes}

    crossed = engine.score_household(EXAMPLE_D_CROSSED)
    assert crossed.territorial_ceiling_applied is False
    assert crossed.fit == held.fit, "the crossover changes the ceiling, never the evidence"
    assert crossed.tier is Tier.A
    assert "territorial_ceiling" not in {code.code for code in crossed.reason_codes}


def test_every_example_carries_its_surfaced_by(engine: ScoringEngine) -> None:
    for key, example in WORKED_EXAMPLES.items():
        row = engine.score_household(example.snapshot)
        assert row.surfaced_by, f"{key}: 'surfaced by' rides on the row to the dossier"
