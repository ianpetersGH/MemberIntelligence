"""Executable shape and provenance checks for the #493 S2 contract."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from mip_contracts.backtest import OUTCOME_EVENT_KINDS, BacktestLabelClass
from mip_contracts.first_party import CanonicalEventKind, OriginClass, PipelineClass
from mip_contracts.prediction import (
    LABEL_CLASS_BRIDGE,
    POST_DECISION_ARTIFACT_KINDS,
    PRIMARY_POSITIVE,
    SHORTLIST_PIPELINE_CLASSES,
    USEFUL_RESPONSE_CLASSES,
    AvailabilityBasis,
    PredictionEventRecord,
    PredictionObservationRecord,
    PredictionOutcomeRecord,
    PredictionPersonRecord,
    build_eligible_cohort,
    build_prediction_target_spec,
)

NOW = datetime(2025, 1, 1, tzinfo=UTC)


def _target(**overrides: object):
    values: dict[str, object] = {
        "spec_version": "prediction-target-v1",
        "population": "discovery",
        "objective": "useful_top_k_yield",
        "primary_metric": "useful_top_k_yield",
        "horizon_days": 365,
        "censoring": "right_censored_at_horizon",
        "top_k": 9,
        "k_basis": "configured_not_observed",
        "k_inputs": {"ranked_capacity": 10, "exploration_share": 0.1},
        "admitted_regimes": ("post_private",),
        "baselines": ("current_source_rule",),
        "materiality": 1.0,
        "origin_class": "synthetic",
    }
    values.update(overrides)
    return build_prediction_target_spec(**values)


def _person(*, household_ref: str = "household-1") -> PredictionPersonRecord:
    return PredictionPersonRecord(
        person_ref="person-1",
        household_ref=household_ref,
        identity_confirmed=True,
        independent_anchor_count=2,
        effective_at=NOW - timedelta(days=2),
        recorded_at=NOW - timedelta(days=2),
        source_id="crm",
        origin_class=OriginClass.synthetic,
    )


def _event() -> PredictionEventRecord:
    return PredictionEventRecord(
        event_ref="event-1",
        canonical_event_id="canonical-1",
        kind=CanonicalEventKind.crm_pipeline,
        household_ref="household-1",
        person_ref="person-1",
        effective_at=NOW - timedelta(days=1),
        recorded_at=NOW - timedelta(days=1),
        source_id="crm",
        pipeline_class=PipelineClass.new_inquiry,
        origin_class=OriginClass.synthetic,
    )


def _observation(**overrides: object) -> PredictionObservationRecord:
    values: dict[str, object] = {
        "observation_ref": "observation-1",
        "feature_key": "prior_visits",
        "value": 2,
        "household_ref": "household-1",
        "person_ref": "person-1",
        "source_id": "crm",
        "source_event_ref": "event-1",
        "source_event_kind": CanonicalEventKind.crm_pipeline,
        "attribution": "personal",
        "effective_at": NOW - timedelta(days=1),
        "recorded_at": NOW - timedelta(days=1),
        "availability_basis": AvailabilityBasis.unknown,
        "research_contributed": False,
        "feature_status": "descriptive",
        "origin_class": OriginClass.synthetic,
    }
    values.update(overrides)
    return PredictionObservationRecord(**values)


def _outcome(**overrides: object) -> PredictionOutcomeRecord:
    values: dict[str, object] = {
        "household_ref": "household-1",
        "origin_ref": "lead-1",
        "origin_kind": "first_crm_lead",
        "origin_at": NOW,
        "horizon_end_at": NOW + timedelta(days=365),
        "shortlisted_at_origin": True,
        "status": "no_response",
        "behavior_class": None,
        "approach_state": "never_approached",
        "regime": "post_private",
        "completeness_ref": "complete-1",
        "contributing_event_ids": (),
        "exclusion_reason": "",
    }
    values.update(overrides)
    return PredictionOutcomeRecord(**values)


def _example(*, household_ref: str = "household-1", event: PredictionEventRecord | None = None):
    from mip_contracts.prediction import (
        PredictionExample,
        PredictionHouseholdRecord,
        PredictionSourceCompletenessRecord,
    )

    event = event or _event()
    person = _person(household_ref=household_ref)
    household = PredictionHouseholdRecord(
        household_ref=household_ref,
        person_refs=(person.person_ref,),
        effective_at=NOW - timedelta(days=2),
        recorded_at=NOW - timedelta(days=2),
        source_id="crm",
        origin_class=OriginClass.synthetic,
    )
    completeness = PredictionSourceCompletenessRecord(
        completeness_ref="complete-1",
        source_id="crm",
        household_ref=household_ref,
        event_kinds=(CanonicalEventKind.crm_pipeline,),
        coverage_start_at=NOW - timedelta(days=365),
        coverage_end_at=NOW + timedelta(days=365),
        recorded_at=NOW,
        is_complete=True,
        declaration_basis="full_snapshot",
        origin_class=OriginClass.synthetic,
    )
    outcome = _outcome(household_ref=household_ref)
    return PredictionExample(
        person_records=(person,),
        household_record=household,
        events=(event,),
        observations=(
            _observation(
                household_ref=household_ref,
                person_ref=event.person_ref,
                source_id=event.source_id,
                source_event_ref=event.event_ref,
                source_event_kind=event.kind,
            ),
        ),
        completeness=(completeness,),
        outcome=outcome,
    )


def _validated_copy(model: object, **updates: object):
    model_type = type(model)
    return model_type.model_validate({**model.model_dump(), **updates})


def test_vocabularies_and_rails_are_closed() -> None:
    assert PRIMARY_POSITIVE < USEFUL_RESPONSE_CLASSES
    assert set(LABEL_CLASS_BRIDGE) == set(BacktestLabelClass)
    assert set(CanonicalEventKind) >= POST_DECISION_ARTIFACT_KINDS
    assert not OUTCOME_EVENT_KINDS.intersection(
        {kind.value for kind in POST_DECISION_ARTIFACT_KINDS}
    )
    assert PipelineClass.new_inquiry in SHORTLIST_PIPELINE_CLASSES


def test_target_builder_is_deterministic_and_checksum_mutation_is_refused() -> None:
    first = _target()
    second = _target()
    assert first == second
    assert first.target_spec_id.endswith(first.content_checksum)
    changed = _target(materiality=2.0)
    assert changed.content_checksum != first.content_checksum
    with pytest.raises(ValidationError, match="checksum"):
        type(first).model_validate({**first.model_dump(), "materiality": 2.0})


def test_target_rejects_incompatible_objective_hazard_and_k_inputs() -> None:
    with pytest.raises(ValidationError, match="known_inquiry"):
        _target(population="known_inquiry")
    with pytest.raises(ValidationError, match="right_censored"):
        _target(
            baselines=("current_source_rule", "discrete_time_hazard"), censoring="complete_only"
        )
    with pytest.raises(ValueError, match="exactly"):
        _target(k_inputs={"ranked_capacity": 10})
    with pytest.raises(ValueError, match="k_inputs"):
        _target(k_inputs={"ranked_capacity": 10, "exploration_share": float("nan")})
    with pytest.raises(ValidationError, match="top_k"):
        _target(top_k=8)
    spec = _target()
    with pytest.raises(TypeError, match="mapping mutation"):
        spec.k_inputs["ranked_capacity"] = 11


def test_target_capacity_matches_production_truncation() -> None:
    # Production reserves int(capacity * share), so 11 at 10% leaves ten ranked slots.
    target = _target(top_k=10, k_inputs={"ranked_capacity": 11, "exploration_share": 0.1})
    assert target.top_k == 10
    with pytest.raises(ValidationError, match="top_k"):
        _target(top_k=9, k_inputs={"ranked_capacity": 11, "exploration_share": 0.1})


def test_builders_hash_normalized_inputs_and_round_trip_json() -> None:
    from mip_contracts.prediction import EligibleCohort, PredictionTargetSpec

    target = _target()
    assert _target(spec_version=" prediction-target-v1 ") == target
    assert build_prediction_target_spec(**target.model_dump(mode="json")) == target
    assert PredictionTargetSpec.model_validate_json(target.model_dump_json()) == target
    cohort = build_eligible_cohort(
        spec_ref="spec-1",
        assembled_at=NOW + timedelta(days=365),
        examples=(_example(),),
        origin_class=OriginClass.synthetic,
    )
    assert build_eligible_cohort(**cohort.model_dump(mode="json")) == cohort
    assert EligibleCohort.model_validate_json(cohort.model_dump_json()) == cohort


def test_no_response_cannot_be_admitted_before_its_horizon_finishes() -> None:
    with pytest.raises(ValidationError, match="completed horizon"):
        build_eligible_cohort(
            spec_ref="spec-1",
            assembled_at=NOW,
            examples=(_example(),),
            origin_class=OriginClass.synthetic,
        )


def test_event_and_record_shape_validators_refuse_unknown_or_missing_fields() -> None:
    with pytest.raises(ValidationError, match="pipeline_class"):
        _validated_copy(_event(), pipeline_class=None)
    with pytest.raises(ValidationError, match="fitted"):
        _observation(feature_status="fitted")
    with pytest.raises(ValidationError, match="research run"):
        _observation(research_contributed=True)
    with pytest.raises(ValidationError, match="paired"):
        _observation(source_event_ref=None)
    with pytest.raises(ValidationError, match="independent_anchor"):
        _validated_copy(_person(), independent_anchor_count=-1)


def test_example_resolves_lineage_and_rejects_missing_or_late_provenance() -> None:
    example = _example()
    assert example.outcome.completeness_ref == "complete-1"
    with pytest.raises(ValidationError, match="does not resolve"):
        type(example).model_validate(
            {**example.model_dump(), "observations": (_observation(source_event_ref="unknown"),)}
        )
    with pytest.raises(ValidationError, match="no later than origin"):
        type(example).model_validate(
            {
                **example.model_dump(),
                "observations": (_observation(recorded_at=NOW + timedelta(days=1)),),
            }
        )
    assert example.events[0].canonical_event_id == "canonical-1"
    with pytest.raises(ValidationError, match="shortlisted"):
        type(example).model_validate(
            {**example.model_dump(), "outcome": _outcome(shortlisted_at_origin=False)}
        )


def test_shortlist_derivation_applies_same_owner_supersession() -> None:
    from mip_contracts.prediction import PredictionExample

    base = _example()
    supersession = PredictionEventRecord(
        event_ref="event-supersession",
        canonical_event_id="canonical-supersession",
        kind=CanonicalEventKind.supersession,
        household_ref="household-1",
        effective_at=NOW,
        recorded_at=NOW,
        source_id="crm",
        supersedes_event_ref="event-1",
        origin_class=OriginClass.synthetic,
    )
    revised = PredictionExample.model_validate(
        {
            **base.model_dump(),
            "events": (base.events[0], supersession),
            "outcome": _outcome(shortlisted_at_origin=False),
        }
    )
    assert revised.outcome.shortlisted_at_origin is False
    with pytest.raises(ValidationError, match="same source household"):
        PredictionExample.model_validate(
            {
                **base.model_dump(),
                "events": (
                    base.events[0],
                    supersession.model_copy(update={"source_id": "other-source"}),
                ),
                "outcome": _outcome(shortlisted_at_origin=False),
            }
        )


def test_no_response_requires_complete_horizon_coverage_and_excluded_reason() -> None:
    with pytest.raises(ValidationError, match="complete source"):
        example = _example()
        type(example).model_validate(
            {**example.model_dump(), "outcome": _outcome(completeness_ref="")}
        )
    with pytest.raises(ValidationError, match="exclusion_reason"):
        _outcome(status="excluded")


def test_cohort_is_unique_and_owns_canonical_events_across_households() -> None:
    from mip_contracts.prediction import PredictionExample

    first = _example()
    second = _example()
    with pytest.raises(ValidationError, match="at most one"):
        build_eligible_cohort(
            spec_ref="spec-1",
            assembled_at=NOW + timedelta(days=365),
            examples=(first, second),
            household_count=2,
            origin_class=OriginClass.synthetic,
        )
    other_event = _validated_copy(
        _event(), event_ref="event-2", household_ref="household-2", person_ref="person-1"
    )
    other_base = _example(household_ref="household-2", event=other_event)
    other = type(other_base).model_validate(
        {
            **other_base.model_dump(),
            "observations": (
                _observation(household_ref="household-2", source_event_ref="event-2"),
            ),
        }
    )
    with pytest.raises(ValidationError, match="ownership conflict"):
        build_eligible_cohort(
            spec_ref="spec-1",
            assembled_at=NOW + timedelta(days=365),
            examples=(first, other),
            household_count=2,
            origin_class=OriginClass.synthetic,
        )
    cohort = build_eligible_cohort(
        spec_ref="spec-1",
        assembled_at=NOW + timedelta(days=365),
        examples=(first,),
        household_count=1,
        origin_class=OriginClass.synthetic,
    )
    assert cohort.content_checksum
    assert isinstance(cohort.examples[0], PredictionExample)


def test_contract_module_imports_only_allowed_contract_modules() -> None:
    import ast

    path = Path(__file__).parents[1] / "src/mip_contracts/prediction.py"
    tree = ast.parse(path.read_text())
    imported = {
        node.module.split(".")[-1]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 1
    }
    assert imported <= {"backtest", "first_party", "outcomes", "source_chassis", "timeutil"}
