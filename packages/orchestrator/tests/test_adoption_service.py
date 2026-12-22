from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from mip_learning.promotion import promote_automatically, rollback_automatically
from mip_learning.training import fit_rank_baseline, fit_regularized_linear

from mip_contracts.adoption import (
    ADOPTION_POLICY_VERSION,
    INTEGRITY_EXECUTION_UNAVAILABLE_OBSERVED,
    AcceptanceCriterion,
    AcceptanceOutcome,
    AdmittedBatchRow,
    AdoptionEventKind,
    AdoptionMetric,
    BatchInput,
    CandidateQualification,
    CandidateSubjectKind,
    DataOrigin,
    ExecutedCheckArtifacts,
    IntegrityFailureKind,
    MetricParameter,
    ReleaseClass,
    ReplayCorrectionObservation,
    RequiredCheck,
    ServiceRegressionSignal,
    UnavailableInputInventory,
    adoption_checksum,
    build_acceptance_decision,
    build_acceptance_evidence,
    build_adoption_candidate,
    build_adoption_event,
    build_batch_assembly_report,
    build_canary_execution_receipt,
    build_canary_window,
    build_evaluation_record,
    build_preregistration,
)
from mip_contracts.first_party import OriginClass
from mip_contracts.ids import HouseholdId, RenderId
from mip_contracts.learning import (
    PRODUCTION_HEURISTIC_CHECKSUM,
    GuardEvaluation,
    LearningCandidateKind,
    ModelPayload,
    ModelPromotionRefused,
    TrainingExample,
    TrainingFeature,
    TrainingGuard,
    TrainingLease,
    build_learning_candidate,
    build_outcome_batch_spec,
    build_training_batch,
)
from mip_contracts.outcomes import (
    BehaviorClass,
    BehaviorTransition,
    OutcomeAppearance,
    OutcomeAttributionState,
    RateDecision,
    RateDecisionState,
)
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.testing.conformance.adoption import adoption_chain
from mip_contracts.testing.integrity_cases import CandidateIntegrityExecution
from mip_contracts.testing.memory_store import InMemoryStore
from mip_gates.integrity_floor import integrity_guards
from mip_orchestrator.adoption_service import (
    EvidenceUnavailable,
    ScoringFunctionalReplay,
    StoreCandidateArtifactResolver,
    StoredScoringCandidateRuntime,
    select_canary_households,
)
from mip_orchestrator.composition import build_adoption_service

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def test_promote_candidate_requires_the_latest_persisted_decision() -> None:
    store = InMemoryStore()
    chain = adoption_chain(seed="latest-decision")
    candidate, preregistration, integrity, evaluation, evidence, promoted, _ = chain
    for writer, record in zip(
        (
            store.put_adoption_candidate,
            store.put_preregistration,
            store.put_integrity_floor_result,
            store.put_evaluation,
            store.put_acceptance_evidence,
        ),
        (candidate, preregistration, integrity, evaluation, evidence),
        strict=True,
    ):
        writer(record)
    newer_chain = adoption_chain(
        payload_ref=candidate.payload_ref,
        incumbent_ref=preregistration.incumbent_ref,
        cohort_ref="d" * 64,
        seed="latest-decision-newer-evaluation",
    )
    (
        _new_candidate,
        newer_preregistration,
        newer_integrity,
        newer_evaluation,
        newer_evidence,
        newer_promoted,
        _,
    ) = newer_chain
    assert _new_candidate == candidate
    store.put_preregistration(newer_preregistration)
    store.put_integrity_floor_result(newer_integrity)
    store.put_evaluation(newer_evaluation)
    store.put_acceptance_evidence(newer_evidence)
    retained = build_acceptance_decision(
        evaluation_ref=newer_promoted.evaluation_ref,
        preregistration_ref=newer_promoted.preregistration_ref,
        candidate_ref=newer_promoted.candidate_ref,
        release_class=newer_promoted.release_class,
        outcome=AcceptanceOutcome.keep_incumbent,
        criteria=tuple(
            row.model_copy(
                update={
                    "satisfied": (
                        False
                        if row.criterion is AcceptanceCriterion.replay_proves_correction
                        else row.satisfied
                    ),
                    "detail": (
                        "replay did not prove the correction"
                        if row.criterion is AcceptanceCriterion.replay_proves_correction
                        else row.detail
                    ),
                }
            )
            for row in newer_promoted.criteria
        ),
        reevaluate_when=None,
        decided_at=NOW + timedelta(seconds=10),
    )
    store.put_acceptance_decision(promoted)
    store.put_acceptance_decision(retained)
    artifacts = {
        candidate.payload_ref: {"content_checksum": candidate.payload_ref},
        preregistration.incumbent_ref: {"content_checksum": preregistration.incumbent_ref},
    }
    service = build_adoption_service(
        store,
        artifact_readers={CandidateSubjectKind.engine_version: lambda ref: artifacts.get(ref)},
        clock=lambda: NOW,
    )
    service._evaluator = lambda *_values: promoted

    with pytest.raises(ModelPromotionRefused, match="latest adoption decision"):
        service.promote_candidate(candidate.content_checksum)


@pytest.mark.parametrize(
    "subject_kind",
    (CandidateSubjectKind.engine_version, CandidateSubjectKind.scoring_model),
)
def test_rollback_binds_status_to_the_same_latest_event(subject_kind: CandidateSubjectKind) -> None:
    if subject_kind is CandidateSubjectKind.scoring_model:
        _assert_scoring_rollback_race()
        return
    first = adoption_chain(
        subject_kind=subject_kind,
        subject_key="subject/v1",
        payload_ref="b" * 64,
        incumbent_ref="a" * 64,
        seed=f"rollback-race-first-{subject_kind.value}",
    )
    second = adoption_chain(
        subject_kind=subject_kind,
        subject_key="subject/v1",
        payload_ref="c" * 64,
        incumbent_ref="b" * 64,
        seed=f"rollback-race-second-{subject_kind.value}",
    )
    store = InMemoryStore()
    for chain in (first, second):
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
    store.append_adoption_event(first[6], expected_current=first[1].incumbent_ref)
    second_event = build_adoption_event(
        sequence=2,
        subject_kind=subject_kind,
        subject_key=second[0].subject_key,
        kind=AdoptionEventKind.promotion,
        decision_ref=second[5].content_checksum,
        prior_version_checksum=second[1].incumbent_ref,
        new_version_checksum=second[0].payload_ref,
        new_payload_ref=second[0].payload_ref,
        trigger=None,
        reverts_event_id=None,
        caller_context="service.adoption.promote",
        recorded_at=NOW + timedelta(seconds=10),
    )
    original_events = store.adoption_events
    revealed = False

    def reveal_next_event(subject_key: str):
        nonlocal revealed
        if not revealed:
            revealed = True
            store.append_adoption_event(second_event, expected_current=first[0].payload_ref)
        return original_events(subject_key)

    store.adoption_events = reveal_next_event  # type: ignore[method-assign]
    window = build_canary_window(
        decision_ref=second[5].content_checksum,
        candidate_ref=second[0].content_checksum,
        subject_key=second[0].subject_key,
        share=0.2,
        max_units=1,
        opens_at=NOW,
        closes_at=NOW + timedelta(hours=1),
        unit_refs=("unit-1",),
        shadow_cohort_ref=adoption_checksum(("unit-1",)),
    )
    store.put_canary_window(window)
    store.put_canary_execution_receipt(
        build_canary_execution_receipt(
            window_ref=window.content_checksum,
            decision_ref=second[5].content_checksum,
            candidate_ref=second[0].content_checksum,
            unit_refs=("unit-1",),
            output_refs=(adoption_checksum({"unit": "unit-1", "result": "ok"}),),
            executed_at=NOW + timedelta(hours=1),
        )
    )

    class PassingRunner:
        def run(self, *_args: object, **_kwargs: object):
            return second[2]

    class Regression:
        def observe(self, **_values: object):
            return {
                ServiceRegressionSignal.review_pass_rate: 0.0,
                ServiceRegressionSignal.measured_cost: 1.0,
                ServiceRegressionSignal.latency_p95: 1.0,
                ServiceRegressionSignal.error_rate: 1.0,
            }

    artifacts = {
        second[0].payload_ref: {"content_checksum": second[0].payload_ref},
        second[1].incumbent_ref: {"content_checksum": second[1].incumbent_ref},
    }
    service = build_adoption_service(
        store,
        artifact_readers={subject_kind: lambda ref: artifacts.get(ref)},
        regression_monitor=Regression(),
        clock=lambda: NOW + timedelta(hours=2),
    )
    service._evaluator = lambda *_values: second[5]
    service._integrity_runner = PassingRunner()

    with pytest.raises(ModelPromotionRefused, match="changed during rollback read"):
        service.rollback_subject(first[0].subject_key, subject_kind=subject_kind)
    assert revealed
    assert store.adoption_events(first[0].subject_key)[-1] == second_event


def _assert_scoring_rollback_race() -> None:
    # Seed a real native candidate and its assembly report, then create two typed
    # adoption wrappers over distinct native payloads for the two model-ledger events.
    store = InMemoryStore()
    seed, _seed_preregistration = _scoring_candidate(store)
    native_a = store.learning_candidate_by_ref(seed.payload_ref)
    assert native_a is not None
    native_b = build_learning_candidate(
        training_batch_ref=native_a.training_batch_ref,
        kind=native_a.kind,
        payload=ModelPayload(label="weight-change-b", weights={"intent": 2.0}),
        metrics=(),
        stability=None,
        research_separable=True,
        created_at=NOW,
    )
    store.put_learning_candidate(native_b)
    incumbent = store.active_model_version().version_checksum
    first = adoption_chain(
        subject_kind=CandidateSubjectKind.scoring_model,
        subject_key="subject/v1",
        payload_ref=native_a.content_checksum,
        incumbent_ref=incumbent,
        cohort_ref=native_a.training_batch_ref,
        seed="scoring-rollback-race-first",
    )
    second = adoption_chain(
        subject_kind=CandidateSubjectKind.scoring_model,
        subject_key="subject/v1",
        payload_ref=native_b.content_checksum,
        incumbent_ref=native_a.content_checksum,
        cohort_ref=native_b.training_batch_ref,
        seed="scoring-rollback-race-second",
    )
    for chain in (first, second):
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
    from mip_contracts.learning import ModelPromotionKind, build_model_promotion_event

    first_event = build_model_promotion_event(
        sequence=1,
        kind=ModelPromotionKind.promotion,
        actor="race-test",
        confirmation=f"decision:{first[5].content_checksum}",
        prior_version_checksum=incumbent,
        new_payload=native_a.payload,
        candidate_ref=native_a.content_checksum,
        backtest_before_ref=incumbent,
        backtest_after_ref=first[3].content_checksum,
        shadow_ref=None,
        caller_context="service.adoption.promote",
        recorded_at=NOW,
    )
    store.append_model_promotion(first_event, expected_current=incumbent)
    second_event = build_model_promotion_event(
        sequence=2,
        kind=ModelPromotionKind.promotion,
        actor="race-test",
        confirmation=f"decision:{second[5].content_checksum}",
        prior_version_checksum=first_event.new_version_checksum,
        new_payload=native_b.payload,
        candidate_ref=native_b.content_checksum,
        backtest_before_ref=first_event.new_version_checksum,
        backtest_after_ref=second[3].content_checksum,
        shadow_ref=None,
        caller_context="service.adoption.promote",
        recorded_at=NOW + timedelta(seconds=1),
    )
    revealed = False
    original_events = store.model_promotion_events

    def reveal_next_model_event():
        nonlocal revealed
        if not revealed:
            revealed = True
            store.append_model_promotion(
                second_event, expected_current=first_event.new_version_checksum
            )
        return original_events()

    store.model_promotion_events = reveal_next_model_event  # type: ignore[method-assign]
    window = build_canary_window(
        decision_ref=second[5].content_checksum,
        candidate_ref=second[0].content_checksum,
        subject_key=second[0].subject_key,
        share=0.2,
        max_units=1,
        opens_at=NOW,
        closes_at=NOW + timedelta(hours=1),
        unit_refs=("unit-1",),
        shadow_cohort_ref=adoption_checksum(("unit-1",)),
    )
    store.put_canary_window(window)
    store.put_canary_execution_receipt(
        build_canary_execution_receipt(
            window_ref=window.content_checksum,
            decision_ref=second[5].content_checksum,
            candidate_ref=second[0].content_checksum,
            unit_refs=("unit-1",),
            output_refs=(adoption_checksum({"unit": "unit-1", "result": "ok"}),),
            executed_at=NOW + timedelta(hours=1),
        )
    )

    class PassingRunner:
        def run(self, *_args: object, **_kwargs: object):
            return second[2]

    class Regression:
        def observe(self, **_values: object):
            return {
                ServiceRegressionSignal.review_pass_rate: 0.0,
                ServiceRegressionSignal.measured_cost: 1.0,
                ServiceRegressionSignal.latency_p95: 1.0,
                ServiceRegressionSignal.error_rate: 1.0,
            }

    service = build_adoption_service(
        store,
        regression_monitor=Regression(),
        clock=lambda: NOW + timedelta(hours=2),
    )
    service._evaluator = lambda *_values: second[5]
    service._integrity_runner = PassingRunner()
    with pytest.raises(ModelPromotionRefused, match="changed during rollback read"):
        service.rollback_subject("subject/v1", subject_kind=CandidateSubjectKind.scoring_model)
    assert revealed
    assert store.model_promotion_events()[-1] == second_event

    # The exact B canary and regression are complete: if the event-binding guard were
    # removed, the service would perform the harmful rollback against B here.
    unguarded_effect = service.check_and_rollback(second[5].decision_id, window_id=window.window_id)
    assert unguarded_effect is not None
    assert unguarded_effect.kind.value == "rollback"
    assert unguarded_effect.prior_version_checksum == second_event.new_version_checksum


@pytest.mark.parametrize(
    ("population", "expected"),
    ((1, 0), (2, 0), (4, 0), (5, 1), (6, 1), (124, 24), (125, 25), (126, 25)),
)
def test_canary_selection_never_exceeds_actual_twenty_percent(
    population: int, expected: int
) -> None:
    selected = select_canary_households(
        "a" * 64, tuple(f"household-{index}" for index in range(population))
    )
    assert len(selected) == expected
    assert not selected or len(selected) / population <= 0.20


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


def _scoring_candidate(
    store: InMemoryStore,
    *,
    qualified_batch: bool = True,
    persist_report: bool = True,
):
    evidence_scope = EvidenceScope.production if qualified_batch else EvidenceScope.fixture
    origin_class = OriginClass.live if qualified_batch else OriginClass.synthetic
    spec = build_outcome_batch_spec(
        evidence_scope=evidence_scope,
        origin_class=origin_class,
        window_start=datetime(2026, 1, 1, tzinfo=UTC),
        window_end=datetime(2027, 1, 1, tzinfo=UTC),
        label_classes=(BehaviorClass.converted, BehaviorClass.declined),
        min_sample_size=1,
        min_per_class=1,
        class_balance_min=0.0,
        class_balance_max=1.0,
    )
    store.put_outcome_batch_spec(spec)
    lease = TrainingLease(
        spec_ref=spec.content_checksum,
        claim_token="3" * 64,
        owner="adoption-test",
        claimed_at=NOW - timedelta(minutes=3),
        expires_at=NOW + timedelta(minutes=3),
    )
    assert store.claim_training_run(lease) is not None
    guards = tuple(
        GuardEvaluation(guard=guard, satisfied=True, observed="passed", required="passed")
        for guard in TrainingGuard
    )
    lineage = []
    examples = []
    for index, (household, label, value) in enumerate(
        (
            ("hh-positive", BehaviorClass.converted, 1.0),
            ("hh-negative", BehaviorClass.declined, 0.0),
        )
    ):
        label_time = NOW - timedelta(days=2 - index)
        rate = RateDecision(
            decision_id=f"rate-{household}",
            source_id="live-crm",
            evidence_scope=evidence_scope,
            origin_class=origin_class,
            subject_node_id=f"subject-{household}",
            assignment_id=f"assignment-{household}",
            product_household_id=HouseholdId(household),
            product_person_id=f"person-{household}",
            lead_event_id=f"lead-{household}",
            lead_revision_id=f"lead-revision-{household}",
            policy_version="adoption-test-v1",
            policy_checksum="a" * 64,
            provenance_checksum="b" * 64,
            source_effective_at=NOW - timedelta(days=5),
            source_observed_at=NOW - timedelta(days=5),
            canonical_applied_at=NOW - timedelta(days=5),
            safety_checksum="c" * 64,
            state=RateDecisionState.surfaced,
            score_id=f"score-{household}",
            model_version="live-score-v1",
            reason_input_checksum="d" * 64,
            decided_at=NOW - timedelta(days=4),
            content_checksum="e" * 64,
        )
        appearance = OutcomeAppearance(
            appearance_id=f"appearance-{household}",
            household_id=HouseholdId(household),
            render_id=RenderId("render-000001"),
            render_checksum="f" * 64,
            section="net_new",
            row_ordinal=index,
            row_checksum="1" * 64,
            delivery_key=f"delivery-{household}",
            rate_decision_id=rate.decision_id,
            lead_event_id=rate.lead_event_id,
            lead_revision_id=rate.lead_revision_id,
            evidence_scope=evidence_scope,
            origin_class=origin_class,
            attribution_eligible=qualified_batch,
            appeared_at=NOW - timedelta(days=3),
            content_checksum="2" * 64,
        )
        transition = BehaviorTransition(
            transition_id=f"transition-{household}",
            source_id=rate.source_id,
            evidence_scope=evidence_scope,
            origin_class=origin_class,
            subject_node_id=rate.subject_node_id,
            assignment_id=rate.assignment_id,
            product_household_id=rate.product_household_id,
            product_person_id=rate.product_person_id,
            canonical_event_id=f"event-{household}",
            canonical_revision_id=f"revision-{household}",
            lead_event_id=rate.lead_event_id,
            lead_revision_id=rate.lead_revision_id,
            source_pipeline_class=label.value,
            behavior_class=label,
            source_event_at=label_time,
            observed_at=label_time,
            canonical_revision_effective_at=label_time,
            canonical_revision_observed_at=label_time,
            canonical_revision_applied_at=label_time,
            mapping_version="adoption-test-v1",
            mapping_checksum="3" * 64,
            provenance_checksum="4" * 64,
            appearance_id=appearance.appearance_id,
            attribution_state=OutcomeAttributionState.attributed,
            interpreted_at=label_time,
            content_checksum="5" * 64,
        )
        lineage.append((transition, appearance, rate))
        examples.append(
            TrainingExample(
                household_ref=household,
                label=label,
                label_time=label_time,
                transition_ref=transition.transition_id,
                appearance_ref=appearance.appearance_id,
                features=(TrainingFeature(name="intent", value=value, research_contributed=False),),
            )
        )
    batch = build_training_batch(
        spec_ref=spec.content_checksum,
        assembled_at=NOW - timedelta(minutes=2),
        examples=tuple(examples),
        guards=guards,
    )
    store.complete_training_batch(batch, lease.claim_token)
    for transition, appearance, rate in lineage:
        store.record_rate_decision(rate)
        store.record_outcome_appearance(appearance)
        store.record_behavior_transition(transition)
    inputs = tuple(
        BatchInput(input_ref=str(index + 1) * 64, transition_ref=transition.transition_id)
        for index, (transition, _appearance, _rate) in enumerate(lineage)
    )
    report = build_batch_assembly_report(
        spec=spec,
        terminal=batch,
        inputs=inputs,
        admitted=tuple(
            AdmittedBatchRow(
                input_ref=inputs[index].input_ref,
                transition_ref=transition.transition_id,
                appearance_ref=appearance.appearance_id,
                rate_decision_ref=rate.decision_id,
                evidence_scope=evidence_scope,
                origin_class=origin_class,
                attribution_eligible=qualified_batch,
            )
            for index, (transition, appearance, rate) in enumerate(lineage)
        ),
        excluded=(),
    )
    if persist_report:
        store.put_batch_assembly_report(report)
    native = build_learning_candidate(
        training_batch_ref=batch.content_checksum,
        kind=LearningCandidateKind.heuristic_weights,
        payload=ModelPayload(label="weight-change", weights={"intent": 1.0}),
        metrics=(),
        stability=None,
        research_separable=True,
        created_at=NOW - timedelta(minutes=1),
    )
    store.put_learning_candidate(native)
    candidate = build_adoption_candidate(
        subject_kind=CandidateSubjectKind.scoring_model,
        subject_key="production-score",
        release_class=ReleaseClass.functional_measurement,
        qualification=CandidateQualification.qualified,
        payload_ref=native.content_checksum,
        submitted_by="#622",
        supersedes=PRODUCTION_HEURISTIC_CHECKSUM,
        created_at=NOW - timedelta(seconds=30),
    )
    preregistration = build_preregistration(
        candidate_ref=candidate.content_checksum,
        release_class=candidate.release_class,
        incumbent_ref=PRODUCTION_HEURISTIC_CHECKSUM,
        baseline_ref=None,
        target_spec_ref=None,
        cohort_ref=batch.content_checksum,
        primary_metric=AdoptionMetric.replay_correction,
        secondary_metrics=(AdoptionMetric.unavailable_input_exposure,),
        metric_parameters=(
            MetricParameter(
                metric=AdoptionMetric.replay_correction,
                name="expected_score_delta_sign",
                value="positive",
            ),
        ),
        top_k=1,
        materiality=0.01,
        non_inferiority_bound=-0.01,
        min_relative_improvement=0.05,
        resampling_unit="household",
        resamples=2,
        seed="arbitrary-weight-relabel",
        policy_version=ADOPTION_POLICY_VERSION,
        frozen_at=NOW - timedelta(seconds=1),
    )
    return candidate, preregistration


def test_arbitrary_weight_delta_cannot_be_relabelled_as_functional_correction() -> None:
    store = InMemoryStore()
    candidate, preregistration = _scoring_candidate(store)
    resolver = StoreCandidateArtifactResolver(store, clock=lambda: NOW)
    replay = ScoringFunctionalReplay(
        store, StoredScoringCandidateRuntime(store), clock=lambda: NOW
    ).run(
        candidate=candidate,
        artifact=resolver.resolve(candidate),
        preregistration=preregistration,
    )

    assert replay.correction_observed is None


@pytest.mark.parametrize(
    ("kind", "fitter"),
    (
        (LearningCandidateKind.rank_baseline, fit_rank_baseline),
        (LearningCandidateKind.regularized_linear, fit_regularized_linear),
    ),
)
def test_stored_scoring_runtime_executes_fitted_payload_parameters(kind, fitter) -> None:
    store = InMemoryStore()
    original_candidate, _preregistration = _scoring_candidate(store)
    original = store.learning_candidate_by_ref(original_candidate.payload_ref)
    assert original is not None
    batch = store.training_batch_by_ref(original.training_batch_ref)
    assert batch is not None
    weights, parameters = fitter(batch)
    fitted = build_learning_candidate(
        training_batch_ref=batch.content_checksum,
        kind=kind,
        payload=ModelPayload(
            label=f"runtime-{kind.value}",
            weights=weights,
            parameters=parameters,
        ),
        created_at=NOW,
    )
    store.put_learning_candidate(fitted)
    adoption_candidate = build_adoption_candidate(
        subject_kind=CandidateSubjectKind.scoring_model,
        subject_key="production-score",
        release_class=ReleaseClass.learned_predictive,
        qualification=CandidateQualification.qualified,
        payload_ref=fitted.content_checksum,
        submitted_by="#622",
        supersedes=PRODUCTION_HEURISTIC_CHECKSUM,
        created_at=NOW,
    )
    artifact = StoreCandidateArtifactResolver(store, clock=lambda: NOW).resolve(adoption_candidate)
    scores = dict(StoredScoringCandidateRuntime(store).execute(artifact))
    assert scores["hh-positive"] > scores["hh-negative"]


def test_unavailable_candidate_fixture_boundary_is_durable_insufficient() -> None:
    store = InMemoryStore()
    candidate, preregistration = _scoring_candidate(store)
    service = build_adoption_service(store, clock=lambda: NOW)
    service.submit(candidate)
    service.preregister(preregistration)

    decision = service.evaluate(preregistration.preregistration_id)

    assert decision.outcome is AcceptanceOutcome.insufficient_evidence
    assert decision.reevaluate_when is not None
    evaluation_record = store.evaluation(f"evaluation-{decision.evaluation_ref}")
    assert evaluation_record is not None
    integrity = store.integrity_floor_result(
        f"integrity-result-{evaluation_record.integrity_result_ref}"
    )
    assert integrity is not None
    assert integrity.failures
    assert {row.observed for row in integrity.case_results} == {
        INTEGRITY_EXECUTION_UNAVAILABLE_OBSERVED
    }
    assert store.pending_reevaluations(as_of=NOW) == (decision,)


def test_scoring_submission_requires_the_exact_native_batch_report() -> None:
    store = InMemoryStore()
    candidate, _preregistration = _scoring_candidate(store, persist_report=False)

    with pytest.raises(EvidenceUnavailable, match="has no assembly report"):
        build_adoption_service(store, clock=lambda: NOW).submit(candidate)

    with pytest.raises(ValueError, match="requires its batch assembly report"):
        store.put_adoption_candidate(candidate)


def test_experimental_scoring_artifact_remains_recordable_without_a_report() -> None:
    store = InMemoryStore()
    seed, _preregistration = _scoring_candidate(store, qualified_batch=False, persist_report=False)
    candidate = build_adoption_candidate(
        **{
            **seed.model_dump(
                mode="python", exclude={"candidate_id", "qualification", "content_checksum"}
            ),
            "qualification": CandidateQualification.experimental,
        }
    )

    assert build_adoption_service(store, clock=lambda: NOW).submit(candidate) == candidate


def test_fixture_batch_cannot_be_submitted_with_a_forged_qualified_wrapper() -> None:
    store = InMemoryStore()
    candidate, _preregistration = _scoring_candidate(store, qualified_batch=False)

    with pytest.raises(ValueError, match="qualification disagrees"):
        build_adoption_service(store, clock=lambda: NOW).submit(candidate)

    with pytest.raises(ValueError, match="qualification disagrees"):
        store.put_adoption_candidate(candidate)


def test_preregistration_rechecks_the_native_batch_report() -> None:
    class MissingReportStore(InMemoryStore):
        hide_report = False

        def batch_assembly_report_for_batch(self, batch_ref: str):
            if self.hide_report:
                return None
            return super().batch_assembly_report_for_batch(batch_ref)

    store = MissingReportStore()
    candidate, preregistration = _scoring_candidate(store)
    service = build_adoption_service(store, clock=lambda: NOW)
    service.submit(candidate)
    store.hide_report = True

    with pytest.raises(EvidenceUnavailable, match="has no assembly report"):
        service.preregister(preregistration)

    with pytest.raises(ValueError, match="requires its batch assembly report"):
        store.put_preregistration(preregistration)


def test_scoring_submission_rejects_a_drifted_report_document() -> None:
    class DriftedReportStore(InMemoryStore):
        def batch_assembly_report_for_batch(self, batch_ref: str):
            report = super().batch_assembly_report_for_batch(batch_ref)
            assert report is not None
            return report.model_copy(update={"batch_ref": "0" * 64})

    store = DriftedReportStore()
    candidate, _preregistration = _scoring_candidate(store)

    with pytest.raises(ValueError, match="checksum mismatch"):
        build_adoption_service(store, clock=lambda: NOW).submit(candidate)


def test_missing_historical_batch_report_cannot_block_model_rollback() -> None:
    store = InMemoryStore()
    seed, _preregistration = _scoring_candidate(store)
    native = store.learning_candidate_by_ref(seed.payload_ref)
    assert native is not None
    chain = adoption_chain(
        subject_kind=CandidateSubjectKind.scoring_model,
        subject_key="historical-score",
        payload_ref=native.content_checksum,
        incumbent_ref=store.active_model_version().version_checksum,
        cohort_ref=native.training_batch_ref,
        seed="historical-missing-report",
    )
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
    decision = chain[5]
    incumbent = store.active_model_version().version_checksum
    promotion = promote_automatically(
        store,
        candidate=native,
        decision=decision,
        expected_current=incumbent,
        backtest_before_ref=incumbent,
        backtest_after_ref=chain[3].content_checksum,
        actor="historical-test",
        now=NOW,
    )
    window = build_canary_window(
        decision_ref=decision.content_checksum,
        candidate_ref=chain[0].content_checksum,
        subject_key=chain[0].subject_key,
        share=0.2,
        max_units=25,
        opens_at=NOW + timedelta(minutes=1),
        closes_at=NOW + timedelta(hours=1),
        unit_refs=("hh-positive",),
        shadow_cohort_ref=adoption_checksum(("hh-positive",)),
    )
    store.put_canary_window(window)
    store._batch_assembly_reports.clear()

    class PassingRunner:
        def run(self, *_args: Any, **_kwargs: Any):
            return chain[2]

    service = build_adoption_service(store, clock=lambda: NOW + timedelta(hours=2))
    service._integrity_runner = PassingRunner()
    service._evaluator = lambda *_args: decision
    with pytest.raises(EvidenceUnavailable, match="execution has not completed"):
        service.check_and_rollback(decision.decision_id, window_id=window.window_id)
    assert store.active_model_version().version_checksum == promotion.new_version_checksum

    rollback = rollback_automatically(
        store,
        decision=decision,
        expected_current=promotion.new_version_checksum,
        actor="historical-test",
        now=NOW + timedelta(seconds=1),
    )
    assert rollback.new_version_checksum == incumbent


def _artifact(**values: object) -> dict[str, object]:
    payload = dict(values)
    payload["content_checksum"] = adoption_checksum(payload)
    return payload


class FunctionalProducer:
    def __init__(self, artifacts: dict[str, dict[str, object]]) -> None:
        self.artifacts = artifacts

    def produce(self, **values: Any):
        candidate = values["candidate"]
        preregistration = values["preregistration"]
        integrity = values["integrity_result"]
        receipts = values["check_receipts"]
        before = self.artifacts[preregistration.incumbent_ref]
        after = json.loads(values["artifact"].document_json)
        input_value = "  Alice  "
        before_value = input_value.strip() if before["operation"] == "trim" else input_value
        after_value = input_value.strip() if after["operation"] == "trim" else input_value
        corrected = before_value == input_value and after_value == "Alice"
        result_ref = next(
            row.result_ref for row in receipts if row.check is RequiredCheck.functional_replay
        )
        evaluation = build_evaluation_record(
            preregistration_ref=preregistration.content_checksum,
            candidate_ref=candidate.content_checksum,
            release_class=candidate.release_class,
            data_origin=DataOrigin.reference_fixture,
            comparisons=(),
            integrity_result_ref=integrity.content_checksum,
            replay_before_ref=preregistration.incumbent_ref,
            replay_after_ref=candidate.payload_ref,
            unavailable_inputs=(),
            sample_size=1,
            household_count=1,
            excluded_row_counts={},
            holdout_touch_count=0,
            computed_at=NOW,
        )
        evidence = build_acceptance_evidence(
            preregistration_ref=preregistration.content_checksum,
            evaluation_ref=evaluation.content_checksum,
            integrity_result_ref=integrity.content_checksum,
            candidate=candidate,
            required_checks=receipts,
            replay_correction=ReplayCorrectionObservation(
                before_ref=preregistration.incumbent_ref,
                after_ref=candidate.payload_ref,
                result_ref=result_ref,
                correction_observed=corrected,
                observed_at=NOW,
            ),
            unavailable_input_inventory=UnavailableInputInventory(
                inventory_ref=adoption_checksum({"inputs": []}),
                result_ref=result_ref,
                unavailable_inputs=(),
                observed_at=NOW,
            ),
            split_observation=None,
            primary_metric_observation=None,
            observed_at=NOW,
        )
        return evaluation, evidence


class Monitor:
    trip = False

    def observe(self, **_values: Any):
        return {
            ServiceRegressionSignal.review_pass_rate: 0.0,
            ServiceRegressionSignal.measured_cost: 1.0,
            ServiceRegressionSignal.latency_p95: 1.0,
            ServiceRegressionSignal.error_rate: 0.03 if self.trip else 0.0,
        }


class CanaryExecutor:
    def __init__(self, *, fail_once: bool = False) -> None:
        self.fail_once = fail_once
        self.calls = 0

    def execute(self, **values: Any):
        self.calls += 1
        if self.fail_once:
            self.fail_once = False
            raise EvidenceUnavailable("simulated crash after canary window persistence")
        return tuple(
            (unit, json.loads(values["artifact"].document_json)["operation"])
            for unit in values["unit_refs"]
        )


def test_registered_functional_lifecycle_is_executable_and_crash_resumable() -> None:
    store = InMemoryStore()
    clock = Clock()
    incumbent = _artifact(operation="identity", refused_kinds=[])
    candidate_document = _artifact(
        operation="trim",
        enabled_integrity_boundaries=sorted(kind.value for kind in IntegrityFailureKind),
    )
    artifacts = {
        incumbent["content_checksum"]: incumbent,
        candidate_document["content_checksum"]: candidate_document,
    }

    def reader(reference: str):
        return artifacts.get(reference)

    def integrity_processor(*, candidate, artifact, fixture):
        behavior = json.loads(artifact.document_json)
        enabled = fixture.case.kind.value in behavior["enabled_integrity_boundaries"]

        def future_guard(payload):
            return (
                "candidate rejected a feature timestamp after the cutoff"
                if any(row.as_of > payload.cutoff for row in payload.features)
                else None
            )

        guard = integrity_guards(future_guard)[fixture.case.kind]
        guard_detail = guard(fixture.payload) if enabled else None
        refused = guard_detail is not None
        return CandidateIntegrityExecution(
            candidate_ref=candidate.content_checksum,
            artifact_ref=candidate.payload_ref,
            subject_kind=candidate.subject_kind,
            case_id=fixture.case.case_id,
            kind=fixture.case.kind,
            fixture_ref=fixture.case.fixture_ref,
            refused=refused,
            observed=f"immutable {behavior['operation']} boundary executed "
            f"{fixture.case.kind.value} guard and "
            + ("refused" if refused else "admitted")
            + " fixture",
            detail=(
                guard_detail or ""
                if refused
                else "candidate policy skipped the boundary and admitted the negative fixture"
            ),
        )

    def semantic_check(**values: Any):
        behavior = json.loads(values["artifact"].document_json)
        sample = "  Alice  "
        output = sample.strip() if behavior["operation"] == "trim" else sample
        observed = {
            "input": sample,
            "output": output,
            "operation": behavior["operation"],
            "artifact_ref": values["candidate"].payload_ref,
        }
        return ExecutedCheckArtifacts(
            run_ref=adoption_checksum(
                {
                    "check": values["check"].value,
                    "input": sample,
                    "artifact_ref": values["candidate"].payload_ref,
                }
            ),
            result_ref=adoption_checksum({"check": values["check"].value, "observed": observed}),
            candidate_ref=values["candidate"].content_checksum,
            artifact_ref=values["candidate"].payload_ref,
            check=values["check"],
            check_version=values["check_version"],
            started_at=NOW,
            completed_at=NOW,
        )

    monitor = Monitor()
    canary_executor = CanaryExecutor(fail_once=True)
    service = build_adoption_service(
        store,
        artifact_readers={CandidateSubjectKind.engine_version: reader},
        measurement_executors={check: semantic_check for check in RequiredCheck},
        evidence_producers={ReleaseClass.functional_measurement: FunctionalProducer(artifacts)},
        integrity_processors={CandidateSubjectKind.engine_version: integrity_processor},
        canary_unit_providers={
            CandidateSubjectKind.engine_version: lambda **_values: tuple(
                f"unit-{index}" for index in range(10)
            )
        },
        canary_executor=canary_executor,
        regression_monitor=monitor,
        clock=clock,
    )
    candidate = build_adoption_candidate(
        subject_kind=CandidateSubjectKind.engine_version,
        subject_key="normalizer",
        release_class=ReleaseClass.functional_measurement,
        qualification=CandidateQualification.qualified,
        payload_ref=candidate_document["content_checksum"],
        submitted_by="#622",
        supersedes=incumbent["content_checksum"],
        created_at=NOW - timedelta(minutes=2),
    )
    preregistration = build_preregistration(
        candidate_ref=candidate.content_checksum,
        release_class=candidate.release_class,
        incumbent_ref=incumbent["content_checksum"],
        baseline_ref=None,
        target_spec_ref=None,
        cohort_ref=adoption_checksum({"fixture": "whitespace-name"}),
        primary_metric=AdoptionMetric.replay_correction,
        secondary_metrics=(AdoptionMetric.unavailable_input_exposure,),
        metric_parameters=(),
        top_k=1,
        materiality=0.01,
        non_inferiority_bound=-0.01,
        min_relative_improvement=0.05,
        resampling_unit="household",
        resamples=2,
        seed="functional-normalizer",
        policy_version=ADOPTION_POLICY_VERSION,
        frozen_at=NOW - timedelta(minutes=1),
    )
    service.submit(candidate)
    service.preregister(preregistration)
    decision = service.evaluate(preregistration.preregistration_id)
    assert decision.outcome is AcceptanceOutcome.promote, next(
        row.observed for row in decision.criteria if row.criterion.value == "integrity_floor"
    )

    report = service.run_cadence(as_of=NOW)
    assert report.evidence_unavailable == 1
    event = store.adoption_events(candidate.subject_key)[-1]
    assert event.new_payload_ref == candidate.payload_ref
    window = store.canary_window_for_decision(decision.content_checksum)
    assert window is not None
    assert store.canary_execution_receipt_for_window(window.content_checksum) is None
    clock.now = NOW + timedelta(days=1)
    saved_artifact = artifacts.pop(candidate.payload_ref)
    with pytest.raises(RuntimeError, match="rollback probe complete"), store.transaction():
        corruption_rollback = service.check_and_rollback(
            decision.decision_id, window_id=window.window_id
        )
        assert corruption_rollback is not None
        raise RuntimeError("rollback probe complete")
    artifacts[candidate.payload_ref] = saved_artifact
    assert store.adoption_events(candidate.subject_key) == (event,)
    with pytest.raises(EvidenceUnavailable, match="execution has not completed"):
        service.check_and_rollback(decision.decision_id, window_id=window.window_id)
    assert store.canary_windows_due(as_of=clock.now) == (window,)

    clock.now = NOW + timedelta(hours=1)
    report = service.run_cadence(as_of=clock.now)
    assert report.evidence_unavailable == 0
    assert canary_executor.calls == 2
    assert store.canary_window_for_decision(decision.content_checksum) == window
    assert store.canary_execution_receipt_for_window(window.content_checksum) is not None

    monitor.trip = True
    with pytest.raises(EvidenceUnavailable, match="has not closed"):
        service.check_and_rollback(decision.decision_id, window_id=window.window_id)
    assert store.canary_assessment_for_window(window.content_checksum) is None

    clock.now = NOW + timedelta(days=1)
    original_append = store.append_adoption_event

    def crash_after_assessment(*_args: Any, **_kwargs: Any):
        raise ModelPromotionRefused("simulated crash before effect")

    store.append_adoption_event = crash_after_assessment  # type: ignore[method-assign]
    with pytest.raises(ModelPromotionRefused, match="simulated crash"):
        service.check_and_rollback(decision.decision_id, window_id=window.window_id)
    assessment = store.canary_assessment_for_window(window.content_checksum)
    assert assessment is not None and assessment.trigger is not None
    assert store.canary_windows_due(as_of=clock.now) == (window,)

    store.append_adoption_event = original_append  # type: ignore[method-assign]
    report = service.run_cadence(as_of=clock.now)
    assert report.rollbacks == 1
    assert store.canary_windows_due(as_of=clock.now) == ()
    assert len(store.adoption_events(candidate.subject_key)) == 2


def test_integrity_processor_mutation_that_admits_fixture_cannot_promote() -> None:
    # The registered processor's disposition is candidate behavior. Removing one immutable
    # refusal kind changes the actual output and the independent floor runner rejects it.
    store = InMemoryStore()
    document = _artifact(operation="trim", enabled_integrity_boundaries=[])
    candidate = build_adoption_candidate(
        subject_kind=CandidateSubjectKind.engine_version,
        subject_key="broken-normalizer",
        release_class=ReleaseClass.functional_measurement,
        qualification=CandidateQualification.qualified,
        payload_ref=document["content_checksum"],
        submitted_by="#622",
        supersedes="b" * 64,
        created_at=NOW - timedelta(minutes=2),
    )

    def processor(*, candidate, artifact, fixture):
        return CandidateIntegrityExecution(
            candidate_ref=candidate.content_checksum,
            artifact_ref=candidate.payload_ref,
            subject_kind=candidate.subject_kind,
            case_id=fixture.case.case_id,
            kind=fixture.case.kind,
            fixture_ref=fixture.case.fixture_ref,
            refused=False,
            observed="mutated candidate boundary admitted fixture",
            detail="admitted",
        )

    service = build_adoption_service(
        store,
        artifact_readers={CandidateSubjectKind.engine_version: lambda _ref: document},
        integrity_processors={CandidateSubjectKind.engine_version: processor},
        clock=lambda: NOW,
    )
    service.submit(candidate)
    # Execution is proved directly here; full lifecycle lineage is covered above.
    execution = service._integrity_runner.run(  # noqa: SLF001
        __import__(
            "mip_contracts.testing.integrity_cases", fromlist=["INTEGRITY_FLOOR_SUITE"]
        ).INTEGRITY_FLOOR_SUITE,
        candidate=candidate,
        subject_kind=candidate.subject_kind,
    )
    assert execution.failures
