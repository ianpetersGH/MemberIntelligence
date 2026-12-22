"""In-memory autonomous-adoption lifecycle and compare-and-set ledger."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, TypeVar

from pydantic import BaseModel

from mip_contracts.adoption import (
    AcceptanceDecision,
    AcceptanceEvidence,
    AcceptanceOutcome,
    AdoptedVersion,
    AdoptionCandidate,
    AdoptionEvent,
    AdoptionEventKind,
    AdoptionQualificationSnapshot,
    CanaryAssessment,
    CanaryExecutionReceipt,
    CanaryWindow,
    CandidateSubjectKind,
    EvaluationRecord,
    IntegrityFloorResult,
    PreRegistration,
    RollbackTrigger,
    verify_preregistration,
    verify_scoring_candidate_qualification,
)
from mip_contracts.learning import ModelPromotionKind, ModelPromotionRefused

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object

T = TypeVar("T", bound=BaseModel)


def _clone(value: T) -> T:
    """Detach nested mutable values from the durable in-memory representation."""
    return value.__class__.model_validate_json(value.model_dump_json())


def _put_immutable(rows: dict[str, T], key: str, value: T, label: str) -> T:
    old = rows.get(key)
    if old is not None and old != value:
        raise ValueError(f"{label} is immutable")
    stored = _clone(value)
    rows[key] = stored
    return _clone(stored)


class AdoptionRepo(_InMemoryBase):
    def _adoption_state(self) -> None:
        if hasattr(self, "_adoption_candidates"):
            return
        self._adoption_candidates: dict[str, AdoptionCandidate] = {}
        self._adoption_preregistrations: dict[str, PreRegistration] = {}
        self._adoption_integrity_results: dict[str, IntegrityFloorResult] = {}
        self._adoption_evaluations: dict[str, EvaluationRecord] = {}
        self._adoption_evidence: dict[str, AcceptanceEvidence] = {}
        self._adoption_decisions: dict[str, AcceptanceDecision] = {}
        self._adoption_canaries: dict[str, CanaryWindow] = {}
        self._adoption_canary_executions: dict[str, CanaryExecutionReceipt] = {}
        self._adoption_canary_assessments: dict[str, CanaryAssessment] = {}
        self._adoption_events: dict[tuple[CandidateSubjectKind, str], list[AdoptionEvent]] = {}

    def put_adoption_candidate(self, candidate: AdoptionCandidate) -> AdoptionCandidate:
        self._adoption_state()
        with self._learning_lock:
            native_reader = self.learning_candidate_by_ref
            report_reader = self.batch_assembly_report_for_batch
            native = native_reader(candidate.payload_ref)
            report = report_reader(native.training_batch_ref) if native is not None else None
            verify_scoring_candidate_qualification(candidate, native=native, report=report)
            return _put_immutable(
                self._adoption_candidates, candidate.candidate_id, candidate, "adoption candidate"
            )

    def adoption_candidate(self, candidate_id: str) -> AdoptionCandidate | None:
        self._adoption_state()
        row = self._adoption_candidates.get(candidate_id)
        return _clone(row) if row is not None else None

    def adoption_candidate_by_ref(self, candidate_ref: str) -> AdoptionCandidate | None:
        self._adoption_state()
        matches = [
            row
            for row in self._adoption_candidates.values()
            if row.content_checksum == candidate_ref
        ]
        if len(matches) > 1:
            raise ValueError("candidate content checksum is not unique")
        return _clone(matches[0]) if matches else None

    def put_preregistration(self, record: PreRegistration) -> PreRegistration:
        self._adoption_state()
        with self._learning_lock:
            candidate = self.adoption_candidate_by_ref(record.candidate_ref)
            if candidate is None:
                raise ValueError("pre-registration requires its persisted candidate")
            verify_preregistration(record, candidate=candidate)
            native_reader = self.learning_candidate_by_ref
            report_reader = self.batch_assembly_report_for_batch
            native = native_reader(candidate.payload_ref)
            report = report_reader(native.training_batch_ref) if native is not None else None
            verify_scoring_candidate_qualification(candidate, native=native, report=report)
            return _put_immutable(
                self._adoption_preregistrations,
                record.preregistration_id,
                record,
                "adoption pre-registration",
            )

    def preregistration(self, preregistration_id: str) -> PreRegistration | None:
        self._adoption_state()
        row = self._adoption_preregistrations.get(preregistration_id)
        return _clone(row) if row is not None else None

    def put_integrity_floor_result(self, result: IntegrityFloorResult) -> IntegrityFloorResult:
        self._adoption_state()
        with self._learning_lock:
            if self.adoption_candidate_by_ref(result.candidate_ref) is None:
                raise ValueError("integrity result requires its persisted candidate")
            return _put_immutable(
                self._adoption_integrity_results,
                result.result_id,
                result,
                "integrity floor result",
            )

    def integrity_floor_result(self, result_id: str) -> IntegrityFloorResult | None:
        self._adoption_state()
        row = self._adoption_integrity_results.get(result_id)
        return _clone(row) if row is not None else None

    def put_evaluation(self, record: EvaluationRecord) -> EvaluationRecord:
        self._adoption_state()
        with self._learning_lock:
            preregistration = next(
                (
                    row
                    for row in self._adoption_preregistrations.values()
                    if row.content_checksum == record.preregistration_ref
                ),
                None,
            )
            integrity = next(
                (
                    row
                    for row in self._adoption_integrity_results.values()
                    if row.content_checksum == record.integrity_result_ref
                ),
                None,
            )
            if preregistration is None or integrity is None:
                raise ValueError(
                    "evaluation requires persisted pre-registration and integrity result"
                )
            if (
                preregistration.candidate_ref != record.candidate_ref
                or preregistration.release_class is not record.release_class
                or integrity.candidate_ref != record.candidate_ref
                or integrity.subject_kind
                is not self.adoption_candidate_by_ref(record.candidate_ref).subject_kind
            ):
                raise ValueError("evaluation lineage does not identify one candidate")
            if preregistration.frozen_at >= record.computed_at:
                raise ValueError("evaluation must be computed after pre-registration is frozen")
            if not preregistration.frozen_at < integrity.ran_at <= record.computed_at:
                raise ValueError("evaluation chronology does not follow pre-registration")
            return _put_immutable(
                self._adoption_evaluations, record.evaluation_id, record, "adoption evaluation"
            )

    def evaluation(self, evaluation_id: str) -> EvaluationRecord | None:
        self._adoption_state()
        row = self._adoption_evaluations.get(evaluation_id)
        return _clone(row) if row is not None else None

    def put_acceptance_evidence(self, evidence: AcceptanceEvidence) -> AcceptanceEvidence:
        self._adoption_state()
        with self._learning_lock:
            evaluation = next(
                (
                    row
                    for row in self._adoption_evaluations.values()
                    if row.content_checksum == evidence.evaluation_ref
                ),
                None,
            )
            if evaluation is None:
                raise ValueError("acceptance evidence requires its persisted evaluation")
            candidate = self.adoption_candidate_by_ref(evidence.candidate.content_checksum)
            if candidate != evidence.candidate:
                raise ValueError("acceptance evidence must embed the persisted candidate")
            if (
                evidence.preregistration_ref != evaluation.preregistration_ref
                or evidence.integrity_result_ref != evaluation.integrity_result_ref
                or evidence.candidate.content_checksum != evaluation.candidate_ref
            ):
                raise ValueError("acceptance evidence lineage does not match its evaluation")
            existing = self.acceptance_evidence_for_evaluation(evidence.evaluation_ref)
            if existing is not None and existing != evidence:
                raise ValueError("an evaluation has exactly one acceptance evidence record")
            return _put_immutable(
                self._adoption_evidence,
                evidence.acceptance_evidence_id,
                evidence,
                "acceptance evidence",
            )

    def acceptance_evidence(self, evidence_id: str) -> AcceptanceEvidence | None:
        self._adoption_state()
        row = self._adoption_evidence.get(evidence_id)
        return _clone(row) if row is not None else None

    def acceptance_evidence_for_evaluation(self, evaluation_ref: str) -> AcceptanceEvidence | None:
        self._adoption_state()
        matches = [
            row for row in self._adoption_evidence.values() if row.evaluation_ref == evaluation_ref
        ]
        if len(matches) > 1:
            raise ValueError("an evaluation has more than one acceptance evidence record")
        return _clone(matches[0]) if matches else None

    def put_acceptance_decision(self, decision: AcceptanceDecision) -> AcceptanceDecision:
        self._adoption_state()
        with self._learning_lock:
            evaluation = next(
                (
                    row
                    for row in self._adoption_evaluations.values()
                    if row.content_checksum == decision.evaluation_ref
                ),
                None,
            )
            if (
                evaluation is None
                or self.acceptance_evidence_for_evaluation(decision.evaluation_ref) is None
            ):
                raise ValueError(
                    "decision requires its persisted evaluation and acceptance evidence"
                )
            evidence = self.acceptance_evidence_for_evaluation(decision.evaluation_ref)
            if (
                decision.preregistration_ref != evaluation.preregistration_ref
                or decision.candidate_ref != evaluation.candidate_ref
                or evidence is None
                or evidence.preregistration_ref != decision.preregistration_ref
                or evidence.candidate.content_checksum != decision.candidate_ref
            ):
                raise ValueError("decision lineage does not match its persisted evidence")
            existing = next(
                (
                    row
                    for row in self._adoption_decisions.values()
                    if row.evaluation_ref == decision.evaluation_ref
                ),
                None,
            )
            if existing is not None and existing != decision:
                raise ValueError("an evaluation has exactly one acceptance decision")
            return _put_immutable(
                self._adoption_decisions, decision.decision_id, decision, "acceptance decision"
            )

    def acceptance_decision(self, decision_id: str) -> AcceptanceDecision | None:
        self._adoption_state()
        row = self._adoption_decisions.get(decision_id)
        return _clone(row) if row is not None else None

    def acceptance_decision_by_ref(self, decision_ref: str) -> AcceptanceDecision | None:
        self._adoption_state()
        matches = [
            row for row in self._adoption_decisions.values() if row.content_checksum == decision_ref
        ]
        if len(matches) > 1:
            raise ValueError("decision content checksum is not unique")
        return _clone(matches[0]) if matches else None

    def adoption_decisions_for_candidate(
        self, candidate_ref: str
    ) -> tuple[AcceptanceDecision, ...]:
        self._adoption_state()
        return tuple(
            _clone(row)
            for row in sorted(
                (
                    row
                    for row in self._adoption_decisions.values()
                    if row.candidate_ref == candidate_ref
                ),
                key=lambda row: (row.decided_at, row.decision_id),
            )
        )

    def pending_reevaluations(self, *, as_of: datetime) -> tuple[AcceptanceDecision, ...]:
        self._adoption_state()
        latest_by_preregistration: dict[str, AcceptanceDecision] = {}
        for row in self._adoption_decisions.values():
            old = latest_by_preregistration.get(row.preregistration_ref)
            if old is None or (row.decided_at, row.decision_id) > (
                old.decided_at,
                old.decision_id,
            ):
                latest_by_preregistration[row.preregistration_ref] = row
        return tuple(
            _clone(row)
            for row in sorted(
                (
                    row
                    for row in latest_by_preregistration.values()
                    if row.outcome is AcceptanceOutcome.insufficient_evidence
                    and row.reevaluate_when is not None
                    and row.reevaluate_when.earliest_at <= as_of
                ),
                key=lambda row: (row.reevaluate_when.earliest_at, row.decision_id),
            )
        )

    def pending_promotions(self) -> tuple[AcceptanceDecision, ...]:
        self._adoption_state()
        completed = {row.decision_ref for row in self._adoption_canary_executions.values()}
        latest: dict[str, AcceptanceDecision] = {}
        for row in self._adoption_decisions.values():
            current = latest.get(row.preregistration_ref)
            if current is None or (row.decided_at, row.decision_id) > (
                current.decided_at,
                current.decision_id,
            ):
                latest[row.preregistration_ref] = row
        return tuple(
            _clone(row)
            for row in sorted(
                (
                    row
                    for row in latest.values()
                    if row.outcome is AcceptanceOutcome.promote
                    and row.content_checksum not in completed
                ),
                key=lambda row: (row.decided_at, row.decision_id),
            )
        )

    def put_canary_window(self, window: CanaryWindow) -> CanaryWindow:
        self._adoption_state()
        with self._learning_lock:
            decision = self.acceptance_decision_by_ref(window.decision_ref)
            if decision is None or decision.outcome is not AcceptanceOutcome.promote:
                raise ValueError("a canary requires a persisted promotion decision")
            if decision.candidate_ref != window.candidate_ref:
                raise ValueError("canary candidate does not match its decision")
            existing = self.canary_window_for_decision(window.decision_ref)
            if existing is not None and existing != window:
                raise ValueError("a promotion decision has exactly one canary window")
            return _put_immutable(
                self._adoption_canaries, window.window_id, window, "canary window"
            )

    def canary_window(self, window_id: str) -> CanaryWindow | None:
        self._adoption_state()
        row = self._adoption_canaries.get(window_id)
        return _clone(row) if row is not None else None

    def canary_window_for_decision(self, decision_ref: str) -> CanaryWindow | None:
        self._adoption_state()
        matches = [
            row for row in self._adoption_canaries.values() if row.decision_ref == decision_ref
        ]
        if len(matches) > 1:
            raise ValueError("a promotion decision has more than one canary window")
        return _clone(matches[0]) if matches else None

    def put_canary_execution_receipt(
        self, receipt: CanaryExecutionReceipt
    ) -> CanaryExecutionReceipt:
        self._adoption_state()
        with self._learning_lock:
            window = next(
                (
                    row
                    for row in self._adoption_canaries.values()
                    if row.content_checksum == receipt.window_ref
                ),
                None,
            )
            if (
                window is None
                or window.decision_ref != receipt.decision_ref
                or window.candidate_ref != receipt.candidate_ref
                or window.unit_refs != receipt.unit_refs
                or receipt.executed_at < window.opens_at
            ):
                raise ValueError("canary execution does not match its immutable window")
            existing = self.canary_execution_receipt_for_window(receipt.window_ref)
            if existing is not None and existing != receipt:
                raise ValueError("a canary window has exactly one execution receipt")
            return _put_immutable(
                self._adoption_canary_executions,
                receipt.execution_id,
                receipt,
                "canary execution receipt",
            )

    def canary_execution_receipt_for_window(self, window_ref: str) -> CanaryExecutionReceipt | None:
        self._adoption_state()
        matches = [
            row for row in self._adoption_canary_executions.values() if row.window_ref == window_ref
        ]
        if len(matches) > 1:
            raise ValueError("a canary window has more than one execution receipt")
        return _clone(matches[0]) if matches else None

    def canary_windows_due(self, *, as_of: datetime) -> tuple[CanaryWindow, ...]:
        self._adoption_state()
        assessments = {row.window_ref: row for row in self._adoption_canary_assessments.values()}

        def unresolved(window: CanaryWindow) -> bool:
            assessment = assessments.get(window.content_checksum)
            if assessment is None:
                return True
            if assessment.trigger is None:
                return False
            if assessment.trigger.value == "superseded":
                return False
            decision = self.acceptance_decision_by_ref(window.decision_ref)
            candidate = (
                None if decision is None else self.adoption_candidate_by_ref(decision.candidate_ref)
            )
            if candidate is None:
                return True
            if candidate.subject_kind is CandidateSubjectKind.scoring_model:
                events = self.model_promotion_events()
                return bool(
                    events
                    and events[-1].kind is ModelPromotionKind.promotion
                    and events[-1].confirmation == f"decision:{window.decision_ref}"
                )
            events = self._adoption_events.get((candidate.subject_kind, candidate.subject_key), [])
            return bool(
                events
                and events[-1].kind is AdoptionEventKind.promotion
                and events[-1].decision_ref == window.decision_ref
            )

        return tuple(
            _clone(row)
            for row in sorted(
                (
                    row
                    for row in self._adoption_canaries.values()
                    if row.closes_at <= as_of and unresolved(row)
                ),
                key=lambda row: (row.closes_at, row.window_id),
            )
        )

    def put_canary_assessment(self, assessment: CanaryAssessment) -> CanaryAssessment:
        self._adoption_state()
        with self._learning_lock:
            window = next(
                (
                    row
                    for row in self._adoption_canaries.values()
                    if row.content_checksum == assessment.window_ref
                ),
                None,
            )
            integrity = next(
                (
                    row
                    for row in self._adoption_integrity_results.values()
                    if row.content_checksum == assessment.integrity_result_ref
                ),
                None,
            )
            execution = self.canary_execution_receipt_for_window(assessment.window_ref)
            execution_optional = assessment.trigger in {
                RollbackTrigger.integrity_violation,
                RollbackTrigger.superseded,
            }
            if (
                window is None
                or (execution is None and not execution_optional)
                or integrity is None
                or (
                    assessment.trigger is RollbackTrigger.integrity_violation
                    and not integrity.failures
                )
                or window.candidate_ref != assessment.candidate_ref
                or integrity.candidate_ref != assessment.candidate_ref
                or assessment.observed_at < window.closes_at
            ):
                raise ValueError("canary assessment lineage does not identify one candidate")
            existing = self.canary_assessment_for_window(assessment.window_ref)
            if existing is not None and existing != assessment:
                raise ValueError("a canary window has exactly one terminal assessment")
            return _put_immutable(
                self._adoption_canary_assessments,
                assessment.assessment_id,
                assessment,
                "canary assessment",
            )

    def canary_assessment_for_window(self, window_ref: str) -> CanaryAssessment | None:
        self._adoption_state()
        matches = [
            row
            for row in self._adoption_canary_assessments.values()
            if row.window_ref == window_ref
        ]
        if len(matches) > 1:
            raise ValueError("a canary window has more than one terminal assessment")
        return _clone(matches[0]) if matches else None

    def append_adoption_event(
        self, event: AdoptionEvent, *, expected_current: str
    ) -> AdoptionEvent:
        self._adoption_state()
        with self._learning_lock:
            rows = self._adoption_events.setdefault((event.subject_kind, event.subject_key), [])
            replay = next((row for row in rows if row.event_id == event.event_id), None)
            if replay is not None:
                if replay != event:
                    raise ModelPromotionRefused("adoption event identity collision")
                return _clone(replay)
            current = rows[-1].new_version_checksum if rows else expected_current
            if current != expected_current:
                raise ModelPromotionRefused(
                    f"the adopted version moved: current is {current}, not {expected_current}"
                )
            if event.prior_version_checksum != current:
                raise ModelPromotionRefused("an adoption event must name the live prior version")
            if event.sequence != len(rows) + 1:
                raise ModelPromotionRefused("adoption event sequence numbers are dense and ordered")
            decision = self.acceptance_decision_by_ref(event.decision_ref)
            if decision is None:
                raise ModelPromotionRefused("adoption event requires a persisted decision")
            if event.kind is AdoptionEventKind.promotion:
                candidate = self.adoption_candidate_by_ref(decision.candidate_ref)
                if decision.outcome is not AcceptanceOutcome.promote or candidate is None:
                    raise ModelPromotionRefused("promotion requires a persisted promote decision")
                if (
                    candidate.subject_kind is not event.subject_kind
                    or candidate.subject_key != event.subject_key
                    or candidate.payload_ref != event.new_version_checksum
                    or candidate.payload_ref != event.new_payload_ref
                ):
                    raise ModelPromotionRefused("promotion event does not match its candidate")
                native_reader = self.learning_candidate_by_ref
                report_reader = self.batch_assembly_report_for_batch
                native = native_reader(candidate.payload_ref)
                report = report_reader(native.training_batch_ref) if native is not None else None
                try:
                    verify_scoring_candidate_qualification(candidate, native=native, report=report)
                except ValueError as exc:
                    raise ModelPromotionRefused(str(exc)) from exc
            elif event.kind is AdoptionEventKind.rollback:
                if event.reverts_event_id is None or not any(
                    row.event_id == event.reverts_event_id for row in rows
                ):
                    raise ModelPromotionRefused("rollback names no event on this subject ledger")
                if (
                    not rows
                    or rows[-1].event_id != event.reverts_event_id
                    or rows[-1].decision_ref != event.decision_ref
                    or rows[-1].prior_version_checksum != event.new_version_checksum
                    or rows[-1].prior_version_checksum != event.new_payload_ref
                ):
                    raise ModelPromotionRefused(
                        "rollback must restore the exact prior payload of the live affected event"
                    )
            else:
                raise ModelPromotionRefused("disable events require a subject-owned implementation")
            stored = _clone(event)
            rows.append(stored)
            return _clone(stored)

    def adoption_events(self, subject_key: str) -> tuple[AdoptionEvent, ...]:
        self._adoption_state()
        rows = [
            row
            for (_kind, key), events in self._adoption_events.items()
            if key == subject_key
            for row in events
        ]
        return tuple(
            _clone(row)
            for row in sorted(rows, key=lambda row: (row.subject_kind.value, row.sequence))
        )

    def active_adopted_version(
        self, subject_kind: CandidateSubjectKind, subject_key: str
    ) -> AdoptedVersion:
        self._adoption_state()
        rows = self._adoption_events.get((subject_kind, subject_key), [])
        if not rows:
            raise ModelPromotionRefused("that subject has no adoption history")
        latest = rows[-1]
        return AdoptedVersion(
            subject_kind=subject_kind,
            subject_key=subject_key,
            version_checksum=latest.new_version_checksum,
            payload_ref=latest.new_payload_ref,
            adopted_by_event_id=latest.event_id,
            sequence=latest.sequence,
            disabled=latest.kind is AdoptionEventKind.disable,
        )

    def active_adoption_qualification(
        self, *, candidate_ref: str, decision_ref: str
    ) -> AdoptionQualificationSnapshot | None:
        """Read the complete live decision chain while holding the mutation lock."""
        self._adoption_state()
        with self._learning_lock:
            decision = next(
                (
                    row
                    for row in self._adoption_decisions.values()
                    if row.content_checksum == decision_ref
                ),
                None,
            )
            if decision is None or decision.candidate_ref != candidate_ref:
                return None
            candidate = next(
                (
                    row
                    for row in self._adoption_candidates.values()
                    if row.content_checksum == candidate_ref
                ),
                None,
            )
            if candidate is None:
                return None
            events = self._adoption_events.get((candidate.subject_kind, candidate.subject_key), [])
            if not events:
                return None
            event = events[-1]
            active = AdoptedVersion(
                subject_kind=event.subject_kind,
                subject_key=event.subject_key,
                version_checksum=event.new_version_checksum,
                payload_ref=event.new_payload_ref,
                adopted_by_event_id=event.event_id,
                sequence=event.sequence,
                disabled=event.kind is AdoptionEventKind.disable,
            )
            try:
                return AdoptionQualificationSnapshot(
                    candidate=_clone(candidate),
                    decision=_clone(decision),
                    active=active,
                    event=_clone(event),
                )
            except ValueError:
                return None

    def adoption_status(
        self, subject_kind: CandidateSubjectKind | None = None
    ) -> tuple[AdoptedVersion, ...]:
        self._adoption_state()
        self._learning_state()
        with self._learning_lock:
            rows = []
            for (kind, key), events in self._adoption_events.items():
                if events and (subject_kind is None or kind is subject_kind):
                    event = events[-1]
                    rows.append(
                        AdoptedVersion(
                            subject_kind=kind,
                            subject_key=key,
                            version_checksum=event.new_version_checksum,
                            payload_ref=event.new_payload_ref,
                            adopted_by_event_id=event.event_id,
                            sequence=event.sequence,
                            disabled=event.kind is AdoptionEventKind.disable,
                        )
                    )
            if subject_kind in {None, CandidateSubjectKind.scoring_model}:
                model_events = self._promotion_events
                if model_events:
                    event = model_events[-1]
                    decision_ref = (
                        event.confirmation.removeprefix("decision:")
                        if event.confirmation.startswith("decision:")
                        else ""
                    )
                    decision = next(
                        (
                            row
                            for row in self._adoption_decisions.values()
                            if row.content_checksum == decision_ref
                        ),
                        None,
                    )
                    candidate = (
                        next(
                            (
                                row
                                for row in self._adoption_candidates.values()
                                if row.content_checksum == decision.candidate_ref
                            ),
                            None,
                        )
                        if decision is not None
                        else None
                    )
                    if candidate is not None:
                        rows.append(
                            AdoptedVersion(
                                subject_kind=CandidateSubjectKind.scoring_model,
                                subject_key=candidate.subject_key,
                                version_checksum=event.new_version_checksum,
                                payload_ref=(
                                    candidate.payload_ref
                                    if event.kind is ModelPromotionKind.promotion
                                    else event.new_version_checksum
                                ),
                                adopted_by_event_id=event.event_id,
                                sequence=event.sequence,
                                disabled=False,
                            )
                        )
            return tuple(sorted(rows, key=lambda row: (row.subject_kind.value, row.subject_key)))


__all__ = ["AdoptionRepo"]
