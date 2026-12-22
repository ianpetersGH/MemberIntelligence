"""The step-0 leakage assertion, still here and still meaning what it meant.

Phase 8.4 replaced the ``NotInMVP`` harness stub with a real engine, so the two tests that
asserted the *absence* of the harness now assert what took its place. Everything else in
this file is unchanged: the day-one assertion is the same assertion.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from mip_backtest import METRICS, BacktestReport, FeatureAsOf, LeakageDetected, run
from mip_backtest.leakage import (
    assert_no_leakage,
    assert_snapshots_are_leakage_clean,
    features_from_snapshot,
)
from mip_contracts.domain import OutcomeLabel
from mip_contracts.ids import HouseholdId
from mip_contracts.testing import GOLDEN_SNAPSHOTS

HH = HouseholdId("hh-leak")
LABEL_AT = datetime(2025, 1, 1, tzinfo=UTC)
LABEL = OutcomeLabel(household_id=HH, label=True, label_event_at=LABEL_AT)


def test_leakage_assertion_passes_when_features_precede_the_label() -> None:
    assert_no_leakage(
        [
            FeatureAsOf(
                household_id=HH, feature="capacity_band", as_of=LABEL_AT - timedelta(days=30)
            )
        ],
        [LABEL],
    )


def test_leakage_assertion_fails_when_a_feature_postdates_its_label_event() -> None:
    """The named rail: a feature's ``as_of`` postdating its label event fails the run."""
    with pytest.raises(LeakageDetected, match="postdates label event"):
        assert_no_leakage(
            [
                FeatureAsOf(
                    household_id=HH,
                    feature="capacity_band",
                    as_of=LABEL_AT + timedelta(days=1),
                )
            ],
            [LABEL],
        )


def test_an_undated_resolved_feature_is_itself_leakage_risk() -> None:
    from mip_contracts.domain import Slot
    from mip_contracts.enums import SignalFamily, SlotState

    snapshot = GOLDEN_SNAPSHOTS["fresh_seed"].model_copy(
        update={
            "slots": [
                Slot(
                    household_id=GOLDEN_SNAPSHOTS["fresh_seed"].household_id,
                    slot_name="capacity_band",
                    family=SignalFamily.capacity,
                    state=SlotState.CONFIRMED,
                    as_of=None,
                )
            ]
        }
    )
    with pytest.raises(LeakageDetected, match="undated"):
        features_from_snapshot(snapshot)


def test_golden_snapshots_are_leakage_clean_against_a_later_label() -> None:
    snapshot = GOLDEN_SNAPSHOTS["researched_thin"]
    label = OutcomeLabel(
        household_id=snapshot.household_id,
        label=True,
        label_event_at=datetime(2030, 1, 1, tzinfo=UTC),
    )
    assert_snapshots_are_leakage_clean([snapshot], [label])


def test_the_report_cannot_hide_which_variants_ran() -> None:
    """Tech §7 sequencing caveat: the read-out must not imply research was measured."""
    report = BacktestReport(variants_included=["research_free"])
    assert report.variants_included == ["research_free"]
    assert "joiner_vs_declined_separation" in METRICS
    assert "accuracy" not in METRICS


def test_the_harness_is_real_and_refuses_to_run_without_a_store_and_cohort() -> None:
    """Phase 8.4 replaced the stub. ``run`` now needs the two things a backtest is made of."""
    assert not isinstance(run, type)
    with pytest.raises(TypeError):
        run()  # type: ignore[call-arg]


def test_leakage_rail_refuses_post_decision_artifacts() -> None:
    from mip_backtest.leakage import assert_no_post_decision_artifacts
    from mip_contracts.testing.prediction_fixtures import reference_discovery_cohort

    example = reference_discovery_cohort().examples[0]
    feature = example.events[0].model_copy(
        update={
            "effective_at": example.outcome.origin_at + timedelta(days=1),
            "recorded_at": example.outcome.origin_at + timedelta(days=1),
        }
    )
    with pytest.raises(LeakageDetected, match="discovery-001.*origin_at"):
        assert_no_post_decision_artifacts((feature,), (example.outcome,))


def test_leakage_rail_refuses_research_acquired_after_cutoff() -> None:
    from mip_backtest.leakage import assert_availability_established
    from mip_contracts.prediction import EligibleCohort
    from mip_contracts.testing.prediction_fixtures import (
        adversarial_mutations,
        reference_discovery_cohort,
    )

    cohort = reference_discovery_cohort()
    mutated = adversarial_mutations()["acquired_now_research"][0](cohort)
    assert isinstance(mutated, EligibleCohort)
    observation = mutated.examples[0].observations[0]
    with pytest.raises(LeakageDetected, match="discovery-001.*acquired_after_cutoff"):
        assert_availability_established((observation,), observation.effective_at)


def test_leakage_rail_refuses_a_household_in_both_folds() -> None:
    from mip_backtest.leakage import assert_household_time_separation
    from mip_contracts.testing.prediction_fixtures import (
        REFERENCE_SPLIT_AT,
        reference_discovery_cohort,
    )

    cohort = reference_discovery_cohort()

    class _AdversarialSplit:
        split_at = REFERENCE_SPLIT_AT
        gap_days = 7
        train_household_refs = ("discovery-001",)
        holdout_household_refs = ("discovery-001",)

    split = _AdversarialSplit()
    with pytest.raises(LeakageDetected, match="discovery-001.*both folds"):
        assert_household_time_separation(split, cohort)  # type: ignore[arg-type]
