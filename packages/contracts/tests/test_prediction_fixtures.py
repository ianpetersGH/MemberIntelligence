"""Deterministic reference cohorts and adversarial boundary payloads for #493 S3."""

from __future__ import annotations

import inspect
from collections.abc import Mapping, Sequence
from datetime import timedelta

import pytest
from pydantic import ValidationError

from mip_contracts.first_party import OriginClass
from mip_contracts.prediction import (
    ApproachState,
    EligibleCohort,
    OutcomeStatus,
    RegimeTag,
    build_eligible_cohort,
)
from mip_contracts.testing.prediction_fixtures import (
    EXPECTED_BEHAVIORAL_BASELINE_ORDER,
    EXPECTED_CONVERTED_TOP_K_YIELD,
    EXPECTED_EXCLUSION_COUNTS,
    EXPECTED_READINESS_SEPARATION,
    EXPECTED_USEFUL_TOP_K_YIELD,
    REFERENCE_HOLDOUT_ORIGIN_AT,
    REFERENCE_REGIME_BOUNDARY_AT,
    REFERENCE_SPLIT_AT,
    REFERENCE_SPLIT_GAP_DAYS,
    adversarial_mutations,
    raw_fitted_without_evaluation,
    reference_discovery_cohort,
    reference_inquiry_cohort,
    reference_rankings,
    reference_time_split,
)


def test_reference_cohorts_are_deterministic_and_have_the_planted_counts() -> None:
    first = reference_discovery_cohort()
    second = reference_discovery_cohort("prediction-ref-v1")
    assert first == second
    assert first.content_checksum == second.content_checksum
    assert len(first.examples) == 60
    assert first.excluded_counts == EXPECTED_EXCLUSION_COUNTS
    statuses = {example.outcome.status for example in first.examples}
    approaches = {example.outcome.approach_state for example in first.examples}
    regimes = {example.outcome.regime for example in first.examples}
    assert statuses == set(OutcomeStatus)
    assert approaches == set(ApproachState)
    assert regimes == set(RegimeTag)
    assert (
        sum(example.outcome.status is OutcomeStatus.useful_response for example in first.examples)
        == 5
    )
    assert sum(example.outcome.status is OutcomeStatus.converted for example in first.examples) == 3
    assert sum(example.outcome.status is OutcomeStatus.declined for example in first.examples) == 6
    assert (
        sum(example.outcome.status is OutcomeStatus.no_response for example in first.examples) == 40
    )
    assert (
        sum(
            example.outcome.status is OutcomeStatus.censored_before_horizon
            for example in first.examples
        )
        == 4
    )
    assert sum(example.outcome.status is OutcomeStatus.excluded for example in first.examples) == 2
    assert all(
        record.origin_class is OriginClass.synthetic
        for example in first.examples
        for record in (
            *example.person_records,
            example.household_record,
            *example.events,
            *example.observations,
            *example.completeness,
        )
    )
    assert all(
        {
            "crm_lead",
            "crm_pipeline",
            "crm_roster",
        }
        <= {kind.value for row in example.completeness for kind in row.event_kinds}
        for example in first.examples
    )
    behavioral_order = []
    for example in first.examples:
        as_of = [
            event
            for event in example.events
            if event.kind.value in {"pos_transaction", "stay", "scan_observation"}
            and event.effective_at <= example.outcome.origin_at
            and event.recorded_at <= example.outcome.origin_at
        ]
        if as_of:
            ages = {
                example.outcome.origin_at - event.effective_at
                for event in as_of
                if event.effective_at >= example.outcome.origin_at - timedelta(days=365)
            }
            if ages:
                days = {
                    event.effective_at.date()
                    for event in as_of
                    if event.effective_at >= example.outcome.origin_at - timedelta(days=365)
                }
                behavioral_order.append(
                    (min(ages), -len(days), example.household_record.household_ref)
                )
    assert (
        tuple(ref for _, _, ref in sorted(behavioral_order)) == EXPECTED_BEHAVIORAL_BASELINE_ORDER
    )
    assert all(
        example.outcome.horizon_end_at <= first.assembled_at
        for example in first.examples
        if example.outcome.status is OutcomeStatus.no_response
    )


def test_inquiry_fixture_has_nine_converted_six_declined_and_nine_open_rows() -> None:
    cohort = reference_inquiry_cohort()
    assert len(cohort.examples) == 24
    assert all(example.outcome.shortlisted_at_origin for example in cohort.examples)
    assert all(example.outcome.origin_kind == "first_crm_lead" for example in cohort.examples)
    assert all(
        example.outcome.origin_at
        == next(event.effective_at for event in example.events if event.kind.value == "crm_lead")
        for example in cohort.examples
    )
    assert (
        sum(example.outcome.status is OutcomeStatus.converted for example in cohort.examples) == 9
    )
    assert sum(example.outcome.status is OutcomeStatus.declined for example in cohort.examples) == 6
    assert (
        sum(example.outcome.status is OutcomeStatus.no_response for example in cohort.examples) == 9
    )
    assert all(example.outcome.horizon_end_at <= cohort.assembled_at for example in cohort.examples)


def test_rankings_are_nested_by_population_and_use_hand_computed_expectations() -> None:
    rankings = reference_rankings()
    assert set(rankings) == {"discovery", "known_inquiry"}
    assert set(rankings["discovery"]) == {"incumbent", "candidate_better", "candidate_worse"}
    assert set(rankings["known_inquiry"]) == {"incumbent", "candidate_better", "candidate_worse"}
    assert (
        tuple(
            sorted(
                rankings["discovery"]["incumbent"],
                key=rankings["discovery"]["incumbent"].get,
                reverse=True,
            )
        )[:10]
        == EXPECTED_BEHAVIORAL_BASELINE_ORDER
    )
    assert set(EXPECTED_USEFUL_TOP_K_YIELD) == set(rankings["discovery"])
    assert set(EXPECTED_CONVERTED_TOP_K_YIELD) == set(rankings["discovery"])
    assert set(EXPECTED_READINESS_SEPARATION) == set(rankings["known_inquiry"])

    discovery = reference_discovery_cohort()
    discovery_by_ref = {
        example.household_record.household_ref: example for example in discovery.examples
    }
    hand_useful = {
        "incumbent": {
            "discovery-006",
            "discovery-007",
            "discovery-001",
            "discovery-002",
            "discovery-003",
        },
        "candidate_better": {
            "discovery-006",
            "discovery-007",
            "discovery-008",
            "discovery-001",
            "discovery-002",
            "discovery-003",
            "discovery-004",
            "discovery-005",
        },
        "candidate_worse": set(),
    }
    hand_converted = {
        "incumbent": {"discovery-006", "discovery-007"},
        "candidate_better": {"discovery-006", "discovery-007", "discovery-008"},
        "candidate_worse": set(),
    }
    for ranking, scores in rankings["discovery"].items():
        top_refs = sorted(scores, key=scores.get, reverse=True)[:9]
        assert {
            ref
            for ref in top_refs
            if discovery_by_ref[ref].outcome.behavior_class
            in {"tour_scheduled", "tour_completed", "converted"}
        } == hand_useful[ranking]
        assert {
            ref for ref in top_refs if discovery_by_ref[ref].outcome.behavior_class == "converted"
        } == hand_converted[ranking]
        assert len(hand_useful[ranking]) == EXPECTED_USEFUL_TOP_K_YIELD[ranking]
        assert len(hand_converted[ranking]) == EXPECTED_CONVERTED_TOP_K_YIELD[ranking]

    inquiry = reference_inquiry_cohort()
    inquiry_by_ref = {
        example.household_record.household_ref: example for example in inquiry.examples
    }
    positives = {
        ref
        for ref, example in inquiry_by_ref.items()
        if example.outcome.status is OutcomeStatus.converted
    }
    # Spec §2 includes both declined and fully observed no-response negatives.
    # Nine conversions against fifteen negatives give 135 pairwise comparisons.
    negatives = {
        ref
        for ref, example in inquiry_by_ref.items()
        if example.outcome.status in {OutcomeStatus.declined, OutcomeStatus.no_response}
    }
    assert len(positives) == 9
    assert len(negatives) == 15
    hand_wins = {"incumbent": 102, "candidate_better": 135, "candidate_worse": 81}
    for ranking, scores in rankings["known_inquiry"].items():
        wins = sum(
            scores[positive] > scores[negative] for positive in positives for negative in negatives
        )
        ties = sum(
            scores[positive] == scores[negative] for positive in positives for negative in negatives
        )
        assert wins == hand_wins[ranking]
        assert ties == 0
        assert (wins + ties / 2) / (
            len(positives) * len(negatives)
        ) == EXPECTED_READINESS_SEPARATION[ranking]


def test_reference_split_and_regime_boundary_are_explicit_and_timely() -> None:
    cohort = reference_discovery_cohort()
    split = reference_time_split()
    assert split.split_at == REFERENCE_SPLIT_AT
    assert split.gap_days == REFERENCE_SPLIT_GAP_DAYS
    assert set(split.train_household_refs).isdisjoint(split.holdout_household_refs)
    by_ref = {example.household_record.household_ref: example for example in cohort.examples}
    assert split.train_household_refs and split.holdout_household_refs
    assert all(
        by_ref[ref].outcome.horizon_end_at < split.split_at for ref in split.train_household_refs
    )
    assert all(
        by_ref[ref].outcome.origin_at >= split.split_at + timedelta(days=split.gap_days)
        for ref in split.holdout_household_refs
    )
    assert by_ref["discovery-007"].outcome.origin_at < REFERENCE_REGIME_BOUNDARY_AT
    assert by_ref["discovery-007"].outcome.effective_at < REFERENCE_REGIME_BOUNDARY_AT
    assert REFERENCE_HOLDOUT_ORIGIN_AT in {
        by_ref[ref].outcome.origin_at for ref in split.holdout_household_refs
    }
    assert all(
        (
            by_ref[ref].outcome.recorded_at is None
            or by_ref[ref].outcome.recorded_at <= split.split_at
        )
        and all(row.recorded_at <= split.split_at for row in by_ref[ref].completeness)
        for ref in split.train_household_refs
    )


def test_only_the_frozen_seed_is_accepted() -> None:
    with pytest.raises(ValueError, match="prediction-ref-v1"):
        reference_discovery_cohort("different-seed")
    with pytest.raises(ValueError, match="prediction-ref-v1"):
        reference_inquiry_cohort("different-seed")
    assert list(inspect.signature(reference_discovery_cohort).parameters) == ["seed"]


def test_adversarial_mutations_have_exact_closed_names_and_boundary_types() -> None:
    expected_names = {
        "future_fact",
        "late_recorded_fact",
        "post_decision_artifact",
        "outcome_proxy_as_feature",
        "acquired_now_research",
        "censored_as_negative",
        "never_approached_as_declined",
        "household_in_both_folds",
        "train_outcome_after_holdout_origin",
        "duplicate_event_credit",
        "cross_household_event",
        "mixed_regime_positive",
        "shortlisted_in_discovery",
    }
    mutations = adversarial_mutations()
    assert set(mutations) == expected_names
    cohort = reference_discovery_cohort()
    raw_names = {
        "future_fact",
        "late_recorded_fact",
        "post_decision_artifact",
        "censored_as_negative",
        "household_in_both_folds",
        "cross_household_event",
    }
    for name, (mutator, rail) in mutations.items():
        assert rail
        mutated = mutator(cohort)
        if name in raw_names:
            assert isinstance(mutated, dict)
            with pytest.raises(ValidationError):
                build_eligible_cohort(**mutated)
        else:
            assert isinstance(mutated, EligibleCohort)
            assert mutated.content_checksum != cohort.content_checksum


def test_valid_semantic_mutations_touch_only_their_named_boundary() -> None:
    cohort = reference_discovery_cohort()
    mutations = adversarial_mutations()

    acquired = mutations["acquired_now_research"][0](cohort)
    assert isinstance(acquired, EligibleCohort)
    observation = acquired.examples[0].observations[0]
    assert observation.research_contributed
    assert observation.availability_basis.value == "acquired_after_cutoff"
    assert observation.research_completed_at == acquired.examples[0].outcome.origin_at + timedelta(
        days=1
    )

    proxy = mutations["outcome_proxy_as_feature"][0](cohort)
    assert isinstance(proxy, EligibleCohort)
    assert proxy.examples[0].observations[0].feature_key == "tour_event"
    assert proxy.examples[0].outcome == cohort.examples[0].outcome

    shortlisted = mutations["shortlisted_in_discovery"][0](cohort)
    assert isinstance(shortlisted, EligibleCohort)
    assert shortlisted.examples[14].outcome.shortlisted_at_origin
    assert not cohort.examples[14].outcome.shortlisted_at_origin


def test_missing_fitted_evaluation_is_an_explicit_raw_boundary_fixture() -> None:
    raw = raw_fitted_without_evaluation()
    observation = raw["examples"][0]["observations"][0]
    assert observation["feature_status"] == "fitted"
    assert observation["evaluation_ref"] is None
    with pytest.raises(ValidationError, match="evaluation_ref"):
        build_eligible_cohort(**raw)


def test_mutators_do_not_mutate_input_and_preserve_named_field_boundaries() -> None:
    cohort = reference_discovery_cohort()
    before = cohort.model_dump(mode="json")
    before_python = cohort.model_dump(mode="python")
    mutations = adversarial_mutations()
    future = mutations["future_fact"][0](cohort)
    late = mutations["late_recorded_fact"][0](cohort)
    assert (
        future["examples"][0]["observations"][0]["effective_at"]
        != before["examples"][0]["observations"][0]["effective_at"]
    )
    assert (
        late["examples"][0]["observations"][0]["recorded_at"]
        != before["examples"][0]["observations"][0]["recorded_at"]
    )
    assert cohort.model_dump(mode="json") == before

    post = mutations["post_decision_artifact"][0](cohort)
    assert isinstance(post, dict)
    post_events = post["examples"][0]["events"]
    post_observations = post["examples"][0]["observations"]
    assert {event["kind"] for event in post_events[-2:]} == {"crm_roster", "pos_transaction"}
    assert len({event["canonical_event_id"] for event in post_events[-2:]}) == 2
    assert {observation["source_event_ref"] for observation in post_observations[-2:]} == {
        event["event_ref"] for event in post_events[-2:]
    }
    duplicate = mutations["duplicate_event_credit"][0](cohort)
    assert isinstance(duplicate, EligibleCohort)
    assert len(duplicate.examples[0].events) == len(cohort.examples[0].events) + 1
    assert len({event.canonical_event_id for event in duplicate.examples[0].events}) == len(
        {event.canonical_event_id for event in cohort.examples[0].events}
    )
    mixed = mutations["mixed_regime_positive"][0](cohort)
    assert isinstance(mixed, EligibleCohort)
    assert mixed.examples[6].outcome.origin_at == cohort.examples[6].outcome.origin_at
    assert mixed.examples[6].outcome.effective_at == REFERENCE_REGIME_BOUNDARY_AT
    crossing = mutations["train_outcome_after_holdout_origin"][0](cohort)
    assert isinstance(crossing, EligibleCohort)
    assert (
        crossing.examples[1].outcome.origin_at
        == before_python["examples"][1]["outcome"]["origin_at"]
    )
    assert crossing.examples[1].outcome.effective_at == cohort.examples[1].outcome.effective_at
    assert crossing.examples[1].outcome.horizon_end_at == cohort.examples[1].outcome.horizon_end_at
    assert crossing.examples[1].outcome.recorded_at > REFERENCE_HOLDOUT_ORIGIN_AT


def _changed_paths(before: object, after: object, path: str = "") -> set[str]:
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        paths: set[str] = set()
        for key in before.keys() | after.keys():
            child = f"{path}.{key}" if path else str(key)
            if key not in before or key not in after:
                paths.add(child)
            else:
                paths |= _changed_paths(before[key], after[key], child)
        return paths
    if (
        isinstance(before, Sequence)
        and not isinstance(before, (str, bytes))
        and isinstance(after, Sequence)
        and not isinstance(after, (str, bytes))
    ):
        paths = set()
        for index in range(max(len(before), len(after))):
            child = f"{path}[{index}]"
            if index >= len(before) or index >= len(after):
                paths.add(child)
            else:
                paths |= _changed_paths(before[index], after[index], child)
        return paths
    return set() if before == after else {path}


def test_every_mutation_has_a_targeted_field_diff_and_preserves_input() -> None:
    cohort = reference_discovery_cohort()
    before = cohort.model_dump(mode="python")
    before.pop("content_checksum")
    allowed_prefixes = {
        "future_fact": ("examples[0].observations[0].effective_at",),
        "late_recorded_fact": ("examples[0].observations[0].recorded_at",),
        "post_decision_artifact": (
            "examples[0].events[5]",
            "examples[0].events[6]",
            "examples[0].observations[1]",
            "examples[0].observations[2]",
        ),
        "outcome_proxy_as_feature": ("examples[0].observations[0].feature_key",),
        "acquired_now_research": (
            "examples[0].observations[0].availability_basis",
            "examples[0].observations[0].research_contributed",
            "examples[0].observations[0].research_run_ref",
            "examples[0].observations[0].research_completed_at",
        ),
        "censored_as_negative": ("examples[54].outcome.status",),
        "never_approached_as_declined": ("examples[14].outcome.status",),
        "household_in_both_folds": ("examples[1]",),
        "train_outcome_after_holdout_origin": ("examples[1].outcome.recorded_at",),
        "duplicate_event_credit": ("examples[0].events[5]",),
        "cross_household_event": ("examples[0].events[0].canonical_event_id",),
        "mixed_regime_positive": (
            "examples[6].outcome.regime",
            "examples[6].outcome.effective_at",
            "examples[6].outcome.recorded_at",
        ),
        "shortlisted_in_discovery": (
            "examples[14].events[3]",
            "examples[14].outcome.shortlisted_at_origin",
        ),
    }
    for name, (mutator, _) in adversarial_mutations().items():
        result = mutator(cohort)
        after = result.model_dump(mode="python") if isinstance(result, EligibleCohort) else result
        after.pop("content_checksum", None)
        changed = _changed_paths(before, after)
        assert changed
        assert all(
            any(
                path == prefix or path.startswith(prefix + ".") for prefix in allowed_prefixes[name]
            )
            for path in changed
        ), (name, sorted(changed))
    assert cohort.model_dump(mode="python") | {"content_checksum": cohort.content_checksum} == {
        **before,
        "content_checksum": cohort.content_checksum,
    }
