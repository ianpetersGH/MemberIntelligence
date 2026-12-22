"""Look-alike (F4.3 / MVP §5.3) and the social asymmetry (F4.4)."""

from __future__ import annotations

import pytest

from mip_contracts.config import DEFAULT_ARCHETYPE, AppConfig, Archetype, ScoringConfig
from mip_contracts.domain import GraphSummary, TieEvidence, TieSummary
from mip_contracts.enums import TieKind
from mip_contracts.ids import PersonId
from mip_scoring import (
    ScoringEngine,
    archetypes,
    build_evidence,
    candidate_vector,
    lookalike_norm,
    similarity,
)
from mip_scoring.examples import EXAMPLE_A, EXAMPLE_B, EXAMPLE_C, EXAMPLE_D
from mip_scoring.params import DEFAULT_PARAMS


@pytest.fixture
def engine() -> ScoringEngine:
    return ScoringEngine()


# --------------------------------------------------------------------------------------
# Archetype-of-one
# --------------------------------------------------------------------------------------


def test_the_mvp_ships_exactly_one_manually_seeded_archetype() -> None:
    seeded = archetypes()
    assert len(seeded) == 1, "one manually seeded archetype in the MVP (§5.3)"
    assert seeded[0].name == "long-time-alderbrook-family"


def test_priors_two_and_three_are_config_appends_not_code(engine: ScoringEngine) -> None:
    """``max_over_archetypes`` is already real, so F4.3's remaining priors — and eventually
    learned centroids — land as config."""
    new_money = Archetype(
        name="new-money-nyc-couple",
        weights={"capacity_band": 0.4, "family_lifestage": 0.4, "engagement": 0.2},
        centroid={"capacity_band": 4.0, "family_lifestage": 1.0, "engagement": 0.4},
    )
    two = ScoringEngine(AppConfig(scoring=ScoringConfig(archetypes=[DEFAULT_ARCHETYPE, new_money])))
    for snapshot in (EXAMPLE_A, EXAMPLE_B, EXAMPLE_D):
        one_row = engine.score_household(snapshot)
        two_row = two.score_household(snapshot)
        assert two_row.lookalike_norm >= one_row.lookalike_norm, (
            "adding an archetype can only ever raise the max, never lower it"
        )


def test_look_alike_is_magnitude_sensitive_not_merely_directional() -> None:
    """Why the metric is overlap and not cosine.

    B's vector points almost the same way as the archetype — it is simply capacity, which
    the archetype weights most heavily. Under a scale-invariant metric B would read as a
    near-perfect look-alike on one dimension. It must not.
    """
    b_vector = candidate_vector(
        build_evidence(EXAMPLE_B, DEFAULT_PARAMS, include_research=True), DEFAULT_PARAMS
    )
    a_vector = candidate_vector(
        build_evidence(EXAMPLE_A, DEFAULT_PARAMS, include_research=True), DEFAULT_PARAMS
    )
    assert b_vector["regional_tie"] == 0.0
    assert b_vector["family_lifestage"] == 0.0
    assert similarity(b_vector, DEFAULT_ARCHETYPE) < 0.5
    assert similarity(a_vector, DEFAULT_ARCHETYPE) > 0.8


def test_exceeding_the_centroid_is_never_penalised() -> None:
    """The one-sided rule. A two-sided similarity would dock F4.3's prior #3 — the
    ultra-wealthy optionality buyer — for being wealthier than the seeded family."""
    on_centroid = dict(DEFAULT_ARCHETYPE.centroid)
    far_above = {name: value * 3 for name, value in DEFAULT_ARCHETYPE.centroid.items()}
    assert similarity(on_centroid, DEFAULT_ARCHETYPE) == 1.0
    assert similarity(far_above, DEFAULT_ARCHETYPE) == 1.0

    short = {name: value * 0.5 for name, value in DEFAULT_ARCHETYPE.centroid.items()}
    assert similarity(short, DEFAULT_ARCHETYPE) == pytest.approx(0.5)


def test_an_unevidenced_household_resembles_nothing() -> None:
    empty: dict[str, float] = {}
    score, winner = lookalike_norm(empty, [DEFAULT_ARCHETYPE])
    assert score == 0.0
    assert winner == DEFAULT_ARCHETYPE.name


def test_high_capacity_non_archetype_records_are_labelled_for_exploration(
    engine: ScoringEngine,
) -> None:
    """F4.7: ``scoring`` labels, ``assembler`` allocates. The row says so out loud."""
    row, assessment = engine.assess_household(EXAMPLE_B)
    use_case = next(d for d in assessment.dimensions if d.dimension.value == "use_case_fit")
    assert row.capacity_norm >= 0.7
    assert use_case.value is None or use_case.value < 0.5, (
        "high capacity the club has no use-case story for — the exploration case"
    )
    assert row.exploration_eligible is True
    assert "exploration_slice" in {code.code for code in row.reason_codes}

    matched = engine.score_household(EXAMPLE_A)
    assert matched.exploration_eligible is False, "an evidenced use-case fit is not exploration"


# --------------------------------------------------------------------------------------
# Social asymmetry (F4.4) — the named test
# --------------------------------------------------------------------------------------


def test_social_asymmetry_a_tie_only_ever_boosts_and_is_clamped(
    engine: ScoringEngine,
) -> None:
    """A detected tie boosts; an undetected tie is UNKNOWN, never a negative.

    The MVP ``graph`` returns ``None`` for every household, so the no-tie branch is the
    production path — and it must cost nothing.
    """
    no_tie = engine.score_household(EXAMPLE_A)
    assert no_tie.social_boost == 0.0
    assert "member_tie_unknown" in {code.code for code in no_tie.reason_codes}, (
        "the dossier must say 'unknown', not 'no tie'"
    )

    # The same household, with a tie: strictly better, never worse.
    with_tie = engine.score_household(EXAMPLE_C)
    assert with_tie.social_boost > 0.0
    assert with_tie.fit >= no_tie.fit
    assert "member_tie_detected" in {code.code for code in with_tie.reason_codes}


@pytest.mark.parametrize("weight", [0.51, 0.75, 1.0])
def test_the_boost_is_clamped_at_one_half(engine: ScoringEngine, weight: float) -> None:
    snapshot = EXAMPLE_D.model_copy(
        update={
            "graph": GraphSummary(
                strongest_tie=TieSummary(
                    member_id=PersonId("member-9"),
                    kind=TieKind.neighbor,
                    normalized_weight=weight,
                    evidence=TieEvidence(distance_band="under_500m"),
                ),
                tie_count=1,
            )
        }
    )
    row, assessment = engine.assess_household(snapshot)
    assert row.social_boost == 0.5, "the legacy row field keeps its clamp"
    assert row.referral_route == PersonId("member-9"), "§5 routes as well as ranks"

    # The ceiling itself is now a stated weight rather than a multiplier clamp (#596 S08):
    # relationships can move the opportunity point by at most weight x 100.
    untied = engine.assess_household(snapshot.model_copy(update={"graph": GraphSummary()}))[1]
    assert assessment.opportunity_point is not None
    assert untied.opportunity_point is not None
    assert assessment.opportunity_point - untied.opportunity_point <= 10.0 + 1e-9


def test_a_missing_graph_is_not_an_error(engine: ScoringEngine) -> None:
    """``strongest_member_tie`` returning ``None`` is an answer, not a failure — which is
    why the stub graph returns it rather than raising."""
    row = engine.score_household(EXAMPLE_D.model_copy(update={"graph": GraphSummary()}))
    assert row.social_boost == 0.0
    assert row.referral_route is None
