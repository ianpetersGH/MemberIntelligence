"""#618 S11 production feature-stage integration over the nine-household corpus."""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from mip_features.education import InstitutionCharacteristic, TableInstitutionCharacteristics
from mip_features.stages import features, load_scoring_measurements
from mip_learning.acceptance import evaluate
from packages.features.tests.fixtures.households import HouseholdFixture, fixture_corpus

from mip_assembler import select
from mip_contracts.adoption import (
    CandidateSubjectKind,
    ReplayCorrectionObservation,
    RequiredCheck,
    ServiceRegressionSignal,
    UnavailableInputInventory,
    adoption_checksum,
    build_acceptance_evidence,
)
from mip_contracts.assessment import AssessmentDimension, HouseholdAssessment
from mip_contracts.calibration import (
    AdmissionState,
)
from mip_contracts.config import AppConfig
from mip_contracts.domain import HouseholdSnapshot, Person
from mip_contracts.enums import PersonKind
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.ingest import DateRange
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance.adoption import adoption_chain
from mip_orchestrator.bridges import build_digest_inputs, make_result_sink, profile_score_adapter
from mip_orchestrator.composition import build_adoption_service
from mip_scoring.stages import score

NOW = datetime(2026, 9, 10, 12, tzinfo=UTC)
ROOT = Path(__file__).parents[3]


def _person_ids(item: HouseholdFixture) -> tuple[PersonId, ...]:
    explicit = {PersonId(str(person)) for person in item.profiles}
    explicit.update(record.person_id for record in item.records if record.person_id is not None)
    if item.relationships:
        explicit.update(
            PersonId(edge.subject_key)
            for edge in item.relationships
            if edge.subject_key == "subject"
        )
    if not explicit:
        explicit.add(PersonId(f"{str(item.household_id).lower()}-subject"))
    return tuple(sorted(explicit, key=str))


def seed_fixture(store: object, item: HouseholdFixture) -> HouseholdSnapshot:
    people = [
        Person(
            person_id=person_id,
            household_id=item.household_id,
            full_name=f"Synthetic {person_id}",
            kind=PersonKind.candidate if index == 0 else PersonKind.household_member,
        )
        for index, person_id in enumerate(_person_ids(item))
    ]
    store.create_household(item.household_id, str(item.household_id), people=people)  # type: ignore[attr-defined]
    for index, person in enumerate(people):
        store.instantiate_profile(  # type: ignore[attr-defined]
            PersonProfile(
                profile_id=ProfileId(f"profile-{person.person_id}"),
                household_id=item.household_id,
                person_id=person.person_id,
                display_name=person.full_name,
                instantiation_basis=ProfileInstantiationBasis.operator,
                instantiation_source_ref=f"operator:fixture:{item.household_id}",
                instantiated_by_human="fixture-author",
                instantiated_at=NOW,
                research_posture=(
                    ProfileResearchPosture.ambiguous
                    if str(item.household_id) == "H-IDENT-AMBIGUOUS"
                    else ProfileResearchPosture.confirmed
                ),
                is_origin_profile=index == 0,
            )
        )
    for record in item.records:
        store.append_evidence_record(record)  # type: ignore[attr-defined]
    for relationship in item.relationships:
        store.append_research_relationship(relationship)  # type: ignore[attr-defined]
    return store.snapshot(item.household_id)  # type: ignore[attr-defined,no-any-return]


def run_feature_stage(
    store: object,
    snapshot: HouseholdSnapshot,
    *,
    without: frozenset[str] = frozenset(),
    institution_characteristics: TableInstitutionCharacteristics | None = None,
):
    return features(
        StageContext(
            record=snapshot,
            stage="features",
            config=StageConfig(
                name="features",
                semantics="route",
                settings={
                    "store": store,
                    "clock": lambda: NOW,
                    "feature_ablation_without": without,
                    "institution_characteristics": institution_characteristics,
                },
            ),
        )
    )


def run_score_stage(store: object, snapshot: HouseholdSnapshot) -> HouseholdAssessment:
    result = score(
        StageContext(
            record=snapshot,
            stage="score",
            config=StageConfig(
                name="score",
                semantics="route",
                settings={
                    "store": store,
                    "profile_score_adapter": profile_score_adapter,
                    "feature_measurement_loader": lambda row: load_scoring_measurements(store, row),
                },
            ),
        )
    )
    make_result_sink(store)(snapshot.household_id, "score", result)  # type: ignore[arg-type]
    return HouseholdAssessment.model_validate(result.detail["assessment"])


class _LifecycleClock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class _FeatureCanaryExecutor:
    def execute(self, *, unit_refs: tuple[str, ...], **_values: Any) -> tuple[Any, ...]:
        return tuple({"household": row, "candidate_executed": True} for row in unit_refs)


class _FeatureRegressionMonitor:
    def __init__(self, *, trip: bool) -> None:
        self.trip = trip

    def observe(self, **_values: Any) -> dict[ServiceRegressionSignal, float]:
        return {
            ServiceRegressionSignal.review_pass_rate: 0.0,
            ServiceRegressionSignal.measured_cost: 1.0,
            ServiceRegressionSignal.latency_p95: 1.0,
            ServiceRegressionSignal.error_rate: 1.0 if self.trip else 0.0,
        }


class _PassingIntegrityRunner:
    def __init__(self, result: Any) -> None:
        self.result = result

    def run(self, *_args: Any, **_kwargs: Any) -> Any:
        return self.result


def _artifact(**values: object) -> dict[str, object]:
    document = dict(values)
    document["content_checksum"] = adoption_checksum(document)
    return document


def feature_adoption_service(
    store: Any,
    *,
    trip: bool,
    payload_label: str = "candidate-v1",
    incumbent: dict[str, object] | None = None,
):
    """Persist a complete #622 decision chain for one real #618 registry subject."""
    clock = _LifecycleClock()
    incumbent = incumbent or _artifact(feature="institution_characteristics", enabled=False)
    candidate_artifact = _artifact(
        feature="institution_characteristics", enabled=True, version=payload_label
    )
    artifacts = {
        str(incumbent["content_checksum"]): incumbent,
        str(candidate_artifact["content_checksum"]): candidate_artifact,
    }
    chain = list(
        adoption_chain(
            subject_kind=CandidateSubjectKind.feature_set,
            subject_key="use_case_fit/institution_characteristics",
            payload_ref=str(candidate_artifact["content_checksum"]),
            incumbent_ref=str(incumbent["content_checksum"]),
            seed=f"feature-lifecycle-{payload_label}",
        )
    )
    evidence = chain[4]
    result_ref = next(
        row.result_ref
        for row in evidence.required_checks
        if row.check is RequiredCheck.functional_replay
    )
    assert evidence.replay_correction is not None
    assert evidence.unavailable_input_inventory is not None
    chain[4] = build_acceptance_evidence(
        preregistration_ref=evidence.preregistration_ref,
        evaluation_ref=evidence.evaluation_ref,
        integrity_result_ref=evidence.integrity_result_ref,
        candidate=evidence.candidate,
        required_checks=evidence.required_checks,
        replay_correction=ReplayCorrectionObservation(
            before_ref=evidence.replay_correction.before_ref,
            after_ref=evidence.replay_correction.after_ref,
            result_ref=result_ref,
            correction_observed=True,
            observed_at=evidence.replay_correction.observed_at,
        ),
        unavailable_input_inventory=UnavailableInputInventory(
            inventory_ref=evidence.unavailable_input_inventory.inventory_ref,
            result_ref=result_ref,
            unavailable_inputs=evidence.unavailable_input_inventory.unavailable_inputs,
            observed_at=evidence.unavailable_input_inventory.observed_at,
        ),
        split_observation=None,
        primary_metric_observation=None,
        observed_at=evidence.observed_at,
    )
    chain[5] = evaluate(chain[1], chain[3], chain[2], chain[4])
    assert chain[5].outcome.value == "promote"
    for writer, record in zip(
        (
            store.put_adoption_candidate,
            store.put_preregistration,
            store.put_integrity_floor_result,
            store.put_evaluation,
            store.put_acceptance_evidence,
            store.put_acceptance_decision,
        ),
        chain[:6],
        strict=True,
    ):
        writer(record)
    service = build_adoption_service(
        store,
        artifact_readers={CandidateSubjectKind.feature_set: artifacts.get},
        regression_monitor=_FeatureRegressionMonitor(trip=trip),
        canary_executor=_FeatureCanaryExecutor(),
        clock=clock,
    )
    service._integrity_runner = _PassingIntegrityRunner(chain[2])
    return service, clock, tuple(chain), incumbent, candidate_artifact


def _institution_source() -> TableInstitutionCharacteristics:
    return TableInstitutionCharacteristics(
        rows=(
            InstitutionCharacteristic(
                institution_key="northbridge-university",
                source_url="https://example.test/institution-table",
                as_of_year=2026,
                characteristic="tested affinity ratio",
                unit=MeasurementUnit.ratio,
                value=0.8,
            ),
        )
    )


class _FailingFeatureAppendStore(InMemoryStore):
    """Inject a failure after the real append to exercise the outer unit of work."""

    def append_feature_measurements(self, measurements):
        super().append_feature_measurements(measurements)
        raise RuntimeError("injected feature append failure")


def test_feature_stage_rolls_back_registry_sync_when_measurement_append_fails() -> None:
    persisted = _FailingFeatureAppendStore()
    item = next(row for row in fixture_corpus() if str(row.household_id) == "H-FIN-OKAFOR")
    snapshot = seed_fixture(persisted, item)

    with pytest.raises(RuntimeError, match="injected feature append failure"):
        run_feature_stage(persisted, snapshot)

    assert persisted.current_feature_admissions() == {}
    assert persisted.feature_measurements_for(item.household_id).measurements == ()


def test_nine_households_persist_and_reach_missing_aware_scoring_in_memory() -> None:
    store = InMemoryStore()
    assessments: dict[str, HouseholdAssessment] = {}
    fixtures = {str(item.household_id): item for item in fixture_corpus()}
    for item in fixtures.values():
        snapshot = seed_fixture(store, item)
        result = run_feature_stage(store, snapshot)
        persisted = store.feature_measurements_for(item.household_id)
        assert persisted.measurements, item.household_id
        assert result.detail["measurements"] == len(persisted.measurements)
        assessments[str(item.household_id)] = run_score_stage(store, snapshot)

    engagement = store.feature_measurements_for(HouseholdId("H-ENG-NONE")).measurements
    assert len([row for row in engagement if row.feature_key == "visits_per_season"]) == 1
    assert all(
        row.value is None and row.band_low is None and row.band_high is None
        for row in engagement
        if row.availability is not MeasurementAvailability.available
    )
    assert assessments["H-ENG-NONE"].opportunity_point is None

    education = next(
        dimension
        for dimension in assessments["H-EDU-TWO-ADULTS"].dimensions
        if dimension.dimension is AssessmentDimension.use_case_fit
    )
    assert education.value is not None
    assert any(
        row.producer == "mip_features.education.EDUCATION_ATTENDANCE"
        for row in education.measurements
    )

    ambiguous = store.feature_measurements_for(HouseholdId("H-IDENT-AMBIGUOUS")).measurements
    assert all(row.value is None and row.band_low is None for row in ambiguous)

    prohibited_record_ids = {
        str(record.record_id)
        for household in ("H-FIN-OKAFOR", "H-FAM-THORNBURY-LIKE")
        for record in fixtures[household].records
        if record.subject_attribution.value in {"foundation", "other"}
    }
    production_record_ids = {
        record_id
        for household in ("H-FIN-OKAFOR", "H-FAM-THORNBURY-LIKE")
        for row in store.feature_measurements_for(HouseholdId(household)).measurements
        for record_id in row.contributing_record_ids
    }
    assert prohibited_record_ids
    assert prohibited_record_ids.isdisjoint(production_record_ids)


def test_feature_layer_ablation_changes_the_real_score_input_without_rewriting_history() -> None:
    item = next(row for row in fixture_corpus() if str(row.household_id) == "H-EDU-TWO-ADULTS")
    baseline_store = InMemoryStore()
    baseline_snapshot = seed_fixture(baseline_store, item)
    baseline_result = run_feature_stage(baseline_store, baseline_snapshot)
    baseline = run_score_stage(baseline_store, baseline_snapshot)

    ablated_store = InMemoryStore()
    ablated_snapshot = seed_fixture(ablated_store, item)
    ablated_result = run_feature_stage(
        ablated_store,
        ablated_snapshot,
        without=frozenset({"education_attendance"}),
    )
    ablated = run_score_stage(ablated_store, ablated_snapshot)

    assert baseline.opportunity_point is not None
    assert ablated.opportunity_point is None
    assert baseline_result.detail["ablation"]["features_removed"] == ()
    assert ablated_result.detail["ablation"]["features_removed"] == ("education_attendance",)
    assert not any(
        row.feature_key == "education_attendance"
        for row in ablated_store.feature_measurements_for(item.household_id).measurements
    )


def test_family_ablation_report_reaches_engine_without_crossing_the_zero_weight_rail() -> None:
    item = next(row for row in fixture_corpus() if str(row.household_id) == "H-FAM-THORNBURY-LIKE")
    baseline_store = InMemoryStore()
    baseline_snapshot = seed_fixture(baseline_store, item)
    run_feature_stage(baseline_store, baseline_snapshot)
    baseline = run_score_stage(baseline_store, baseline_snapshot)

    ablated_store = InMemoryStore()
    ablated_snapshot = seed_fixture(ablated_store, item)
    result = run_feature_stage(
        ablated_store,
        ablated_snapshot,
        without=frozenset({"family_regional_context", "family_resource_context"}),
    )
    ablated = run_score_stage(ablated_store, ablated_snapshot)

    assert result.detail["ablation"]["features_removed"] == (
        "family_regional_context",
        "family_resource_context",
    )
    assert not any(
        row.feature_key.startswith("family_")
        for row in ablated_store.feature_measurements_for(item.household_id).measurements
    )
    # The relative lane is deliberately zero-weight by default: both executions complete,
    # but family context cannot silently become the subject's opportunity score.
    assert baseline.opportunity_point is None
    assert ablated.opportunity_point is None


def exercise_feature_decision_lifecycle(store: Any, *, trip: bool) -> tuple[Any, Any]:
    """Drive production stage → #622 decision → canary → #618 authority."""
    item = next(row for row in fixture_corpus() if str(row.household_id) == "H-EDU-TWO-ADULTS")
    snapshot = seed_fixture(store, item)
    run_feature_stage(
        store,
        snapshot,
        without=frozenset({"education_attendance"}),
        institution_characteristics=_institution_source(),
    )
    declaration = store.current_feature_admissions()["institution_characteristics"]
    assert declaration.to_state is AdmissionState.not_admitted
    assert run_score_stage(store, snapshot).opportunity_point is None

    service, clock, chain, _incumbent, _candidate_artifact = feature_adoption_service(
        store, trip=trip
    )
    decision = chain[5]
    promotion = service.apply_decision(decision.decision_id)
    trial = store.current_feature_admissions()["institution_characteristics"]
    assert trial.to_state is AdmissionState.trial
    assert trial.decision_ref == decision.content_checksum
    assert run_score_stage(store, snapshot).opportunity_point is None

    window, _selected, _outputs = service.open_canary(
        decision.decision_id,
        household_refs=tuple(f"household-{index}" for index in range(10)),
        closes_at=NOW + timedelta(hours=1),
    )
    clock.now = NOW + timedelta(hours=2)
    rollback = service.check_and_rollback(decision.decision_id, window_id=window.window_id)
    current = store.current_feature_admissions()["institution_characteristics"]
    expected = AdmissionState.rolled_back if trip else AdmissionState.admitted
    assert current.to_state is expected
    assert current.decision_ref == decision.content_checksum

    history_before_replay = store.feature_admission_events("institution_characteristics")
    service.apply_decision(decision.decision_id)
    run_feature_stage(
        store,
        snapshot,
        without=frozenset({"education_attendance"}),
        institution_characteristics=_institution_source(),
    )
    assert store.feature_admission_events("institution_characteristics") == history_before_replay
    score = run_score_stage(store, snapshot)
    if trip:
        assert rollback is not None
        assert score.opportunity_point is None
    else:
        assert rollback is None
        assert score.opportunity_point == pytest.approx(80.0)
        assert any(
            row.producer == "mip_features.education.INSTITUTION_CHARACTERISTICS"
            for row in load_scoring_measurements(store, snapshot).measurements
        )
    return promotion, rollback


def test_clean_feature_decision_admits_and_changes_the_real_score_then_replays_once() -> None:
    exercise_feature_decision_lifecycle(InMemoryStore(), trip=False)


def test_automatic_rollback_blocks_scoring_and_survives_stage_replay() -> None:
    store = InMemoryStore()
    promotion, rollback = exercise_feature_decision_lifecycle(store, trip=True)
    assert rollback is not None
    assert rollback.reverts_event_id == promotion.event_id


class _FailingAutomaticFeatureAuthorityStore(InMemoryStore):
    fail_automatic = False

    def record_feature_admission(self, event, *, expected_sequence):
        recorded = super().record_feature_admission(event, expected_sequence=expected_sequence)
        if self.fail_automatic and event.decision_source.value != "registry_declaration":
            raise RuntimeError("injected feature authority failure")
        return recorded


def test_feature_decision_rolls_back_generic_promotion_when_authority_write_fails() -> None:
    store = _FailingAutomaticFeatureAuthorityStore()
    item = next(row for row in fixture_corpus() if str(row.household_id) == "H-EDU-TWO-ADULTS")
    snapshot = seed_fixture(store, item)
    run_feature_stage(store, snapshot)
    before = store.feature_admission_events("institution_characteristics")
    service, _clock, chain, _incumbent, _candidate = feature_adoption_service(store, trip=False)
    store.fail_automatic = True

    with pytest.raises(RuntimeError, match="injected feature authority failure"):
        service.apply_decision(chain[5].decision_id)

    assert store.adoption_events("use_case_fit/institution_characteristics") == ()
    assert store.feature_admission_events("institution_characteristics") == before
    store.fail_automatic = False
    recovered = service.apply_decision(chain[5].decision_id)
    assert recovered is not None
    assert len(store.adoption_events("use_case_fit/institution_characteristics")) == 1
    assert (
        store.current_feature_admissions()["institution_characteristics"].to_state
        is AdmissionState.trial
    )


def test_feature_rollback_recovers_without_a_partial_generic_rollback() -> None:
    store = _FailingAutomaticFeatureAuthorityStore()
    item = next(row for row in fixture_corpus() if str(row.household_id) == "H-EDU-TWO-ADULTS")
    snapshot = seed_fixture(store, item)
    run_feature_stage(store, snapshot)
    service, clock, chain, _incumbent, _candidate = feature_adoption_service(store, trip=True)
    promotion = service.apply_decision(chain[5].decision_id)
    window, *_rest = service.open_canary(
        chain[5].decision_id,
        household_refs=tuple(f"household-{index}" for index in range(10)),
        closes_at=NOW + timedelta(hours=1),
    )
    clock.now = NOW + timedelta(hours=2)
    store.fail_automatic = True

    with pytest.raises(RuntimeError, match="injected feature authority failure"):
        service.check_and_rollback(chain[5].decision_id, window_id=window.window_id)

    assert store.adoption_events("use_case_fit/institution_characteristics") == (promotion,)
    assert (
        store.current_feature_admissions()["institution_characteristics"].to_state
        is AdmissionState.trial
    )
    store.fail_automatic = False
    recovered = service.check_and_rollback(chain[5].decision_id, window_id=window.window_id)
    assert recovered is not None
    assert recovered.reverts_event_id == promotion.event_id
    assert (
        store.current_feature_admissions()["institution_characteristics"].to_state
        is AdmissionState.rolled_back
    )


def test_stale_feature_decision_cannot_move_either_authority_ledger() -> None:
    store = InMemoryStore()
    item = next(row for row in fixture_corpus() if str(row.household_id) == "H-EDU-TWO-ADULTS")
    snapshot = seed_fixture(store, item)
    run_feature_stage(store, snapshot)
    first, _clock, first_chain, incumbent, _artifact_one = feature_adoption_service(
        store, trip=False, payload_label="candidate-one"
    )
    first.apply_decision(first_chain[5].decision_id)
    authority_before = store.feature_admission_events("institution_characteristics")

    stale, _clock, stale_chain, _incumbent, _artifact_two = feature_adoption_service(
        store,
        trip=False,
        payload_label="candidate-two",
        incumbent=incumbent,
    )
    with pytest.raises(Exception, match="pre-registered incumbent is no longer live"):
        stale.apply_decision(stale_chain[5].decision_id)

    assert len(store.adoption_events("use_case_fit/institution_characteristics")) == 1
    assert store.feature_admission_events("institution_characteristics") == authority_before


def test_feature_version_switch_uses_the_live_checksum_and_new_decision_authority() -> None:
    store = InMemoryStore()
    item = next(row for row in fixture_corpus() if str(row.household_id) == "H-EDU-TWO-ADULTS")
    snapshot = seed_fixture(store, item)
    run_feature_stage(store, snapshot)
    first, first_clock, first_chain, _incumbent, first_artifact = feature_adoption_service(
        store, trip=False, payload_label="candidate-one"
    )
    first.apply_decision(first_chain[5].decision_id)
    first_window, *_rest = first.open_canary(
        first_chain[5].decision_id,
        household_refs=tuple(f"household-{index}" for index in range(10)),
        closes_at=NOW + timedelta(hours=1),
    )
    first_clock.now = NOW + timedelta(hours=2)
    assert (
        first.check_and_rollback(first_chain[5].decision_id, window_id=first_window.window_id)
        is None
    )

    second, second_clock, second_chain, _old, second_artifact = feature_adoption_service(
        store,
        trip=False,
        payload_label="candidate-two",
        incumbent=first_artifact,
    )
    second.apply_decision(second_chain[5].decision_id)
    active = store.active_adopted_version(
        CandidateSubjectKind.feature_set, "use_case_fit/institution_characteristics"
    )
    assert active.version_checksum == second_artifact["content_checksum"]
    assert active.version_checksum != first_artifact["content_checksum"]
    trial = store.current_feature_admissions()["institution_characteristics"]
    assert trial.to_state is AdmissionState.trial
    assert trial.decision_ref == second_chain[5].content_checksum

    second_window, *_rest = second.open_canary(
        second_chain[5].decision_id,
        household_refs=tuple(f"household-{index}" for index in range(10)),
        closes_at=NOW + timedelta(hours=1),
    )
    second_clock.now = NOW + timedelta(hours=2)
    assert (
        second.check_and_rollback(second_chain[5].decision_id, window_id=second_window.window_id)
        is None
    )
    admitted = store.current_feature_admissions()["institution_characteristics"]
    assert admitted.to_state is AdmissionState.admitted
    assert admitted.decision_ref == second_chain[5].content_checksum


def exercise_feature_replacement_rollback(store: Any) -> None:
    """A failed replacement restores both ledgers to the prior admitted candidate."""
    item = next(row for row in fixture_corpus() if str(row.household_id) == "H-EDU-TWO-ADULTS")
    snapshot = seed_fixture(store, item)
    run_feature_stage(
        store,
        snapshot,
        without=frozenset({"education_attendance"}),
        institution_characteristics=_institution_source(),
    )
    first, first_clock, first_chain, _incumbent, first_artifact = feature_adoption_service(
        store, trip=False, payload_label="candidate-one"
    )
    first.apply_decision(first_chain[5].decision_id)
    first_window, *_rest = first.open_canary(
        first_chain[5].decision_id,
        household_refs=tuple(f"household-{index}" for index in range(10)),
        closes_at=NOW + timedelta(hours=1),
    )
    first_clock.now = NOW + timedelta(hours=2)
    assert (
        first.check_and_rollback(first_chain[5].decision_id, window_id=first_window.window_id)
        is None
    )
    assert run_score_stage(store, snapshot).opportunity_point == pytest.approx(80.0)

    second, second_clock, second_chain, _old, _second_artifact = feature_adoption_service(
        store,
        trip=True,
        payload_label="candidate-two",
        incumbent=first_artifact,
    )
    second.apply_decision(second_chain[5].decision_id)
    second_window, *_rest = second.open_canary(
        second_chain[5].decision_id,
        household_refs=tuple(f"household-{index}" for index in range(10)),
        closes_at=NOW + timedelta(hours=1),
    )
    second_clock.now = NOW + timedelta(hours=2)
    rollback = second.check_and_rollback(
        second_chain[5].decision_id, window_id=second_window.window_id
    )
    assert rollback is not None
    active = store.active_adopted_version(
        CandidateSubjectKind.feature_set, "use_case_fit/institution_characteristics"
    )
    assert active.version_checksum == first_artifact["content_checksum"]
    restored = store.current_feature_admissions()["institution_characteristics"]
    assert restored.to_state is AdmissionState.admitted
    assert restored.decision_ref == first_chain[5].content_checksum
    history = store.feature_admission_events("institution_characteristics")
    failed = next(
        row
        for row in history
        if row.decision_ref == second_chain[5].content_checksum
        and row.to_state is AdmissionState.rolled_back
    )
    assert failed.rollback_to_version == restored.feature_version
    assert run_score_stage(store, snapshot).opportunity_point == pytest.approx(80.0)


def test_failed_feature_replacement_restores_prior_authority_and_score() -> None:
    exercise_feature_replacement_rollback(InMemoryStore())


def test_c17_exact_band_is_persisted_but_never_fabricated_into_a_score_scalar() -> None:
    store = InMemoryStore()
    item = next(row for row in fixture_corpus() if str(row.household_id) == "H-FIN-OKAFOR")
    snapshot = seed_fixture(store, item)
    run_feature_stage(store, snapshot)

    c17 = next(
        row
        for row in store.feature_measurements_for(item.household_id).measurements
        if row.feature_key == "personal_capacity_estimate"
        and row.availability is MeasurementAvailability.available
    )
    assert (c17.band_low, c17.band_high, c17.currency) == (
        1_200_000_00,
        1_800_000_00,
        "USD",
    )
    loaded = load_scoring_measurements(store, snapshot)
    assert not any(
        row.producer.endswith("PERSONAL_CAPACITY_ESTIMATE") for row in loaded.measurements
    )


def test_production_feature_stage_c17_band_reaches_digest_rank_and_ablates_cleanly() -> None:
    okafor = next(row for row in fixture_corpus() if str(row.household_id) == "H-FIN-OKAFOR")
    duplicate = next(row for row in fixture_corpus() if str(row.household_id) == "H-DUP-ONE-EVENT")

    def with_exact_capacity(record):
        assert record.detail is not None
        return record.model_copy(
            update={"detail": record.detail.model_copy(update={"amount_minor_units": 3_000_000_00})}
        )

    duplicate = replace(
        duplicate,
        records=tuple(with_exact_capacity(record) for record in duplicate.records),
    )
    capacity_items = (okafor, duplicate)

    def ranked(*, without: frozenset[str]) -> list[str]:
        store = InMemoryStore()
        for item in capacity_items:
            snapshot = seed_fixture(store, item)
            run_feature_stage(store, snapshot, without=without)
            run_score_stage(store, snapshot)
        inputs = build_digest_inputs(
            store,
            AppConfig(),
            DateRange(start=date(2026, 9, 1), end=date(2026, 9, 10)),
        )
        return [str(row.household) for row in select(inputs).promising_thin]

    # This designed variant gives H-DUP an exact $3m, strictly above H-FIN's
    # $1.2m-$1.8m band.  With C17
    # removed, the already-authorized stable household-id fallback is restored.
    assert ranked(without=frozenset()) == ["H-DUP-ONE-EVENT", "H-FIN-OKAFOR"]
    assert ranked(without=frozenset({"personal_capacity_estimate"})) == [
        "H-FIN-OKAFOR",
        "H-DUP-ONE-EVENT",
    ]


def test_features_stage_is_the_only_production_measurement_append_caller() -> None:
    callers: list[Path] = []
    for path in (ROOT / "packages").glob("*/src/**/*.py"):
        if "testing" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "append_feature_measurements"
            for node in ast.walk(tree)
        ):
            callers.append(path.relative_to(ROOT))
    assert callers == [Path("packages/features/src/mip_features/stages.py")]


def test_production_ladders_put_features_immediately_before_score() -> None:
    from mip_contracts.config import MVP_LADDER
    from mip_orchestrator import load_config

    assert [row.name for row in MVP_LADDER][1:4] == ["research_deep", "features", "score"]
    config, _runtime, _components = load_config(ROOT / "config.yaml")
    names = [row.name for row in config.ladder]
    assert names[names.index("score") - 1] == "features"
