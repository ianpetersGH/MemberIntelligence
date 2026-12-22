"""Shared autonomous-adoption persistence conformance for memory and PostgreSQL stores."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from mip_contracts.adoption import (
    ADOPTION_POLICY_VERSION,
    APPLICABLE_CRITERIA_BY_RELEASE_CLASS,
    REQUIRED_CHECK_VERSION_BY_KIND,
    REQUIRED_CHECKS_BY_RELEASE_CLASS,
    AcceptanceCriterion,
    AcceptanceOutcome,
    AdoptionEventKind,
    AdoptionMetric,
    AdoptionQualificationSnapshot,
    CandidateQualification,
    CandidateSubjectKind,
    CriterionEvaluation,
    DataOrigin,
    IntegrityCaseResult,
    ReleaseClass,
    ReplayCorrectionObservation,
    RequiredCheckReceipt,
    RequiredCheckStatus,
    RollbackTrigger,
    UnavailableInputInventory,
    adoption_checksum,
    build_acceptance_decision,
    build_acceptance_evidence,
    build_adoption_candidate,
    build_adoption_event,
    build_evaluation_record,
    build_integrity_floor_result,
    build_preregistration,
)
from mip_contracts.learning import (
    LearningCandidateVersion,
    ModelPayload,
    ModelPromotionKind,
    build_model_promotion_event,
)
from mip_contracts.testing.integrity_cases import INTEGRITY_FLOOR_SUITE

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def _ref(value: str) -> str:
    return value * 64


def adoption_chain(
    *,
    subject_key: str = "engine/conformance",
    subject_kind: CandidateSubjectKind = CandidateSubjectKind.engine_version,
    payload_ref: str | None = None,
    incumbent_ref: str | None = None,
    cohort_ref: str | None = None,
    seed: str = "adoption-conformance",
) -> tuple[Any, ...]:
    """Build one internally consistent, promotable functional chain and event."""
    payload_ref = payload_ref or _ref("a")
    incumbent_ref = incumbent_ref or _ref("b")
    cohort_ref = cohort_ref or _ref("c")
    candidate = build_adoption_candidate(
        subject_kind=subject_kind,
        subject_key=subject_key,
        release_class=ReleaseClass.functional_measurement,
        qualification=CandidateQualification.qualified,
        payload_ref=payload_ref,
        submitted_by="#622",
        supersedes=incumbent_ref,
        created_at=NOW,
    )
    preregistration = build_preregistration(
        candidate_ref=candidate.content_checksum,
        release_class=candidate.release_class,
        incumbent_ref=incumbent_ref,
        baseline_ref=None,
        target_spec_ref=None,
        cohort_ref=cohort_ref,
        primary_metric=AdoptionMetric.replay_correction,
        secondary_metrics=(AdoptionMetric.unavailable_input_exposure,),
        metric_parameters=(),
        top_k=1,
        materiality=0.01,
        non_inferiority_bound=-0.01,
        min_relative_improvement=0.05,
        resampling_unit="household",
        resamples=2,
        seed=seed,
        policy_version=ADOPTION_POLICY_VERSION,
        frozen_at=NOW + timedelta(seconds=1),
    )
    integrity = build_integrity_floor_result(
        suite=INTEGRITY_FLOOR_SUITE,
        candidate=candidate,
        subject_kind=candidate.subject_kind,
        case_results=tuple(
            IntegrityCaseResult(
                case_id=case.case_id,
                kind=case.kind,
                candidate_ref=candidate.content_checksum,
                passed=True,
                observed="candidate pipeline refused the exact negative fixture",
                detail="",
            )
            for case in INTEGRITY_FLOOR_SUITE.cases
            if candidate.subject_kind in case.subject_kinds
        ),
        ran_at=NOW + timedelta(seconds=2),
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
        sample_size=2,
        household_count=2,
        excluded_row_counts={},
        holdout_touch_count=0,
        computed_at=NOW + timedelta(seconds=3),
    )
    checks = tuple(
        RequiredCheckReceipt(
            check=check,
            check_version=REQUIRED_CHECK_VERSION_BY_KIND[check],
            candidate_ref=candidate.content_checksum,
            candidate_artifact_ref=candidate.payload_ref,
            run_ref=adoption_checksum({"check": check.value, "kind": "run"}),
            result_ref=adoption_checksum({"check": check.value, "kind": "result"}),
            status=RequiredCheckStatus.passed,
            started_at=NOW + timedelta(seconds=1),
            completed_at=NOW + timedelta(seconds=2),
        )
        for check in sorted(
            REQUIRED_CHECKS_BY_RELEASE_CLASS[candidate.release_class], key=lambda row: row.value
        )
    )
    replay_result = adoption_checksum({"correction": "conformance"})
    evidence = build_acceptance_evidence(
        preregistration_ref=preregistration.content_checksum,
        evaluation_ref=evaluation.content_checksum,
        integrity_result_ref=integrity.content_checksum,
        candidate=candidate,
        required_checks=checks,
        replay_correction=ReplayCorrectionObservation(
            before_ref=preregistration.incumbent_ref,
            after_ref=candidate.payload_ref,
            result_ref=replay_result,
            correction_observed=True,
            observed_at=NOW + timedelta(seconds=3),
        ),
        unavailable_input_inventory=UnavailableInputInventory(
            inventory_ref=adoption_checksum({"unavailable": []}),
            result_ref=replay_result,
            unavailable_inputs=(),
            observed_at=NOW + timedelta(seconds=3),
        ),
        split_observation=None,
        primary_metric_observation=None,
        observed_at=NOW + timedelta(seconds=3),
    )
    applicable = APPLICABLE_CRITERIA_BY_RELEASE_CLASS[candidate.release_class]
    criteria = tuple(
        CriterionEvaluation(
            criterion=criterion,
            policy_version=ADOPTION_POLICY_VERSION,
            satisfied=criterion in applicable,
            applicable=criterion in applicable,
            observed="conformance",
            required="conformance",
            detail="",
        )
        for criterion in AcceptanceCriterion
    )
    decision = build_acceptance_decision(
        evaluation_ref=evaluation.content_checksum,
        preregistration_ref=preregistration.content_checksum,
        candidate_ref=candidate.content_checksum,
        release_class=candidate.release_class,
        outcome=AcceptanceOutcome.promote,
        criteria=criteria,
        reevaluate_when=None,
        decided_at=NOW + timedelta(seconds=4),
    )
    event = build_adoption_event(
        sequence=1,
        subject_kind=candidate.subject_kind,
        subject_key=candidate.subject_key,
        kind=AdoptionEventKind.promotion,
        decision_ref=decision.content_checksum,
        prior_version_checksum=preregistration.incumbent_ref,
        new_version_checksum=candidate.payload_ref,
        new_payload_ref=candidate.payload_ref,
        trigger=None,
        reverts_event_id=None,
        caller_context="service.adoption.promote",
        recorded_at=NOW + timedelta(seconds=5),
    )
    return candidate, preregistration, integrity, evaluation, evidence, decision, event


def check_automatic_model_adoption_store(store: Any, native: LearningCandidateVersion) -> None:
    """Assert the model ledger cannot bypass the autonomous decision chain."""

    def persist_chain(chain: tuple[Any, ...]) -> None:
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

    current = store.active_model_version()
    scoring = adoption_chain(
        subject_kind=CandidateSubjectKind.scoring_model,
        subject_key="production-score",
        payload_ref=native.content_checksum,
        incumbent_ref=current.version_checksum,
        cohort_ref=native.training_batch_ref,
        seed="automatic-model-conformance",
    )
    persist_chain(scoring)
    decision = scoring[5]
    wrong_subject = adoption_chain(
        subject_kind=CandidateSubjectKind.feature_set,
        subject_key="not-a-scoring-model",
        payload_ref=native.content_checksum,
        incumbent_ref=current.version_checksum,
        cohort_ref=native.training_batch_ref,
        seed="automatic-model-wrong-subject",
    )
    persist_chain(wrong_subject)

    def promotion_event(*, decision_ref: str, payload: ModelPayload):
        return build_model_promotion_event(
            sequence=current.sequence + 1,
            kind=ModelPromotionKind.promotion,
            actor="adoption-conformance",
            confirmation=f"decision:{decision_ref}",
            prior_version_checksum=current.version_checksum,
            new_payload=payload,
            candidate_ref=native.content_checksum,
            backtest_before_ref=current.version_checksum,
            backtest_after_ref=scoring[3].content_checksum,
            shadow_ref=None,
            caller_context="service.adoption.promote",
            recorded_at=NOW + timedelta(seconds=10),
        )

    wrong_payload = ModelPayload(label="wrong-automatic-payload", weights={"x": 1.0})
    invalid_promotions = (
        (
            promotion_event(decision_ref=_ref("f"), payload=native.payload),
            "missing decision",
        ),
        (
            promotion_event(decision_ref=wrong_subject[5].content_checksum, payload=native.payload),
            "wrong subject",
        ),
        (
            promotion_event(decision_ref=decision.content_checksum, payload=wrong_payload),
            "wrong native payload",
        ),
    )
    for invalid, label in invalid_promotions:
        try:
            store.append_model_promotion(invalid, expected_current=current.version_checksum)
        except Exception:  # noqa: BLE001 - store exception types differ
            pass
        else:
            raise AssertionError(f"automatic model promotion accepted {label}")

    promotion = promotion_event(
        decision_ref=decision.content_checksum,
        payload=native.payload,
    )
    assert (
        store.append_model_promotion(promotion, expected_current=current.version_checksum)
        == promotion
    )
    for confirmation, payload, label in (
        (
            f"decision:{wrong_subject[5].content_checksum}",
            current.payload,
            "wrong affected decision",
        ),
        (
            f"decision:{decision.content_checksum}",
            wrong_payload,
            "wrong restored payload",
        ),
    ):
        bad_rollback = build_model_promotion_event(
            sequence=promotion.sequence + 1,
            kind=ModelPromotionKind.rollback,
            actor="adoption-conformance",
            confirmation=confirmation,
            prior_version_checksum=promotion.new_version_checksum,
            new_payload=payload,
            reverts_event_id=promotion.event_id,
            caller_context="service.adoption.rollback",
            recorded_at=NOW + timedelta(seconds=11),
        )
        try:
            store.append_model_promotion(
                bad_rollback, expected_current=promotion.new_version_checksum
            )
        except Exception:  # noqa: BLE001 - store exception types differ
            pass
        else:
            raise AssertionError(f"automatic model rollback accepted {label}")

    rollback = build_model_promotion_event(
        sequence=promotion.sequence + 1,
        kind=ModelPromotionKind.rollback,
        actor="adoption-conformance",
        confirmation=f"decision:{decision.content_checksum}",
        prior_version_checksum=promotion.new_version_checksum,
        new_payload=current.payload,
        reverts_event_id=promotion.event_id,
        caller_context="service.adoption.rollback",
        recorded_at=NOW + timedelta(seconds=12),
    )
    assert (
        store.append_model_promotion(rollback, expected_current=promotion.new_version_checksum)
        == rollback
    )
    restored = store.active_model_version()
    assert restored.version_checksum == current.version_checksum
    assert restored.payload == current.payload


def check_adoption_store(store: Any) -> None:
    """Assert lifecycle ordering, immutability, uniqueness, CAS, and live qualification."""
    candidate, preregistration, integrity, evaluation, evidence, decision, event = adoption_chain()
    assert store.put_adoption_candidate(candidate) == candidate
    assert store.put_preregistration(preregistration) == preregistration
    assert store.put_integrity_floor_result(integrity) == integrity
    assert store.put_evaluation(evaluation) == evaluation
    assert store.put_acceptance_evidence(evidence) == evidence
    assert store.put_acceptance_decision(decision) == decision

    bad_promotion = build_adoption_event(
        **{
            **event.model_dump(mode="python", exclude={"event_id", "content_checksum"}),
            "new_version_checksum": _ref("e"),
        }
    )
    try:
        store.append_adoption_event(bad_promotion, expected_current=preregistration.incumbent_ref)
    except Exception:  # noqa: BLE001 - store exception types differ
        pass
    else:
        raise AssertionError("promotion accepted a version outside its candidate payload")
    assert (
        store.append_adoption_event(event, expected_current=preregistration.incumbent_ref) == event
    )

    snapshot = store.active_adoption_qualification(
        candidate_ref=candidate.content_checksum,
        decision_ref=decision.content_checksum,
    )
    assert snapshot is not None
    assert snapshot.candidate == candidate
    assert snapshot.decision == decision
    assert snapshot.event == event
    assert snapshot.active.payload_ref == candidate.payload_ref
    for invalid in (
        {"event": event.model_copy(update={"new_version_checksum": _ref("e")})},
        {"active": snapshot.active.model_copy(update={"version_checksum": _ref("e")})},
        {"event": event.model_copy(update={"subject_key": "another-subject"})},
    ):
        values = snapshot.model_dump()
        values.update(invalid)
        try:
            AdoptionQualificationSnapshot.model_validate(values)
        except ValueError:
            pass
        else:
            raise AssertionError("qualification snapshot accepted mixed lineage")
    assert store.adoption_decisions_for_candidate(candidate.content_checksum) == (decision,)
    assert store.adoption_status(candidate.subject_kind) == (snapshot.active,)
    assert (
        store.active_adoption_qualification(
            candidate_ref=_ref("f"), decision_ref=decision.content_checksum
        )
        is None
    )
    # Even a caller deliberately bypassing Pydantic's frozen facade cannot alias a nested
    # model held by the durable memory representation.
    object.__setattr__(decision.criteria[0], "observed", "caller-forgery")
    stored_decision = store.acceptance_decision(decision.decision_id)
    assert stored_decision is not None
    assert stored_decision.criteria[0].observed == "conformance"

    try:
        store.append_adoption_event(event, expected_current=preregistration.incumbent_ref)
    except Exception as exc:  # noqa: BLE001 - store exception types differ
        raise AssertionError("exact event replay must be idempotent") from exc
    assert store.adoption_events(candidate.subject_key) == (event,)

    disable = build_adoption_event(
        sequence=2,
        subject_kind=candidate.subject_kind,
        subject_key=candidate.subject_key,
        kind=AdoptionEventKind.disable,
        decision_ref=decision.content_checksum,
        prior_version_checksum=candidate.payload_ref,
        new_version_checksum=preregistration.incumbent_ref,
        new_payload_ref=preregistration.incumbent_ref,
        trigger=None,
        reverts_event_id=None,
        caller_context="service.adoption.disable",
        recorded_at=NOW + timedelta(seconds=6),
    )
    try:
        store.append_adoption_event(disable, expected_current=candidate.payload_ref)
    except Exception:  # noqa: BLE001 - store exception types differ
        pass
    else:
        raise AssertionError("generic adoption ledger accepted unsupported disable semantics")

    other = adoption_chain(
        subject_key="engine/other",
        payload_ref=_ref("d"),
        incumbent_ref=_ref("e"),
        cohort_ref=_ref("f"),
        seed="other-adoption-conformance",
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
        other[:6],
        strict=True,
    ):
        writer(record)
    wrong_decision_rollback = build_adoption_event(
        sequence=2,
        subject_kind=candidate.subject_kind,
        subject_key=candidate.subject_key,
        kind=AdoptionEventKind.rollback,
        decision_ref=other[5].content_checksum,
        prior_version_checksum=candidate.payload_ref,
        new_version_checksum=preregistration.incumbent_ref,
        new_payload_ref=preregistration.incumbent_ref,
        trigger=RollbackTrigger.integrity_violation,
        reverts_event_id=event.event_id,
        caller_context="service.adoption.rollback",
        recorded_at=NOW + timedelta(seconds=6),
    )
    try:
        store.append_adoption_event(wrong_decision_rollback, expected_current=candidate.payload_ref)
    except Exception:  # noqa: BLE001 - store exception types differ
        pass
    else:
        raise AssertionError("rollback accepted a decision other than the live event's decision")

    rollback = build_adoption_event(
        sequence=2,
        subject_kind=candidate.subject_kind,
        subject_key=candidate.subject_key,
        kind=AdoptionEventKind.rollback,
        decision_ref=decision.content_checksum,
        prior_version_checksum=candidate.payload_ref,
        new_version_checksum=preregistration.incumbent_ref,
        new_payload_ref=preregistration.incumbent_ref,
        trigger=RollbackTrigger.integrity_violation,
        reverts_event_id=event.event_id,
        caller_context="service.adoption.rollback",
        recorded_at=NOW + timedelta(seconds=6),
    )
    assert store.append_adoption_event(rollback, expected_current=candidate.payload_ref) == rollback
    assert (
        store.active_adoption_qualification(
            candidate_ref=candidate.content_checksum,
            decision_ref=decision.content_checksum,
        )
        is None
    )
    status = store.adoption_status(candidate.subject_kind)
    assert len(status) == 1 and status[0].payload_ref == preregistration.incumbent_ref


__all__ = [
    "adoption_chain",
    "check_adoption_store",
    "check_automatic_model_adoption_store",
]
