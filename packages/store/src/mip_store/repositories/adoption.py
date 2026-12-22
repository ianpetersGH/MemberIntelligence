"""PostgreSQL persistence for the autonomous adoption lifecycle."""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING, Any

from psycopg import sql
from psycopg.types.json import Jsonb

from mip_contracts.adoption import (
    AcceptanceDecision,
    AcceptanceEvidence,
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
    verify_preregistration,
    verify_scoring_candidate_qualification,
)
from mip_contracts.learning import ModelPromotionEvent, ModelPromotionKind, ModelPromotionRefused

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _model(model: type[Any], document: dict[str, Any]) -> Any:
    return model.model_validate_json(json.dumps(document, default=str))


class AdoptionRepo(_PostgresBase):
    def _put_document(
        self,
        *,
        table: str,
        id_column: str,
        record_id: str,
        checksum: str,
        document: Any,
    ) -> None:
        with self._write("learning"):
            row = self._fetchone(
                sql.SQL(
                    "INSERT INTO {table}({id_column},content_checksum,document) "
                    "VALUES(%s,%s,%s) ON CONFLICT ({id_column}) DO NOTHING "
                    "RETURNING content_checksum"
                )
                .format(table=sql.Identifier(table), id_column=sql.Identifier(id_column))
                .as_string(),
                (record_id, checksum, Jsonb(document.model_dump(mode="json"))),
            )
            if row is None:
                row = self._fetchone(
                    sql.SQL("SELECT content_checksum FROM {table} WHERE {id_column}=%s")
                    .format(table=sql.Identifier(table), id_column=sql.Identifier(id_column))
                    .as_string(),
                    (record_id,),
                )
        if row is None or row["content_checksum"] != checksum:
            raise ValueError(f"{table} is immutable")

    def put_adoption_candidate(self, candidate: AdoptionCandidate) -> AdoptionCandidate:
        native_reader = getattr(self, "learning_candidate_by_ref")  # noqa: B009
        report_reader = getattr(self, "batch_assembly_report_for_batch")  # noqa: B009
        native = native_reader(candidate.payload_ref)
        report = report_reader(native.training_batch_ref) if native is not None else None
        verify_scoring_candidate_qualification(candidate, native=native, report=report)
        self._put_document(
            table="adoption_candidate",
            id_column="candidate_id",
            record_id=candidate.candidate_id,
            checksum=candidate.content_checksum,
            document=candidate,
        )
        return candidate

    def adoption_candidate(self, candidate_id: str) -> AdoptionCandidate | None:
        row = self._fetchone(
            "SELECT document FROM adoption_candidate WHERE candidate_id=%s", (candidate_id,)
        )
        return _model(AdoptionCandidate, row["document"]) if row else None

    def adoption_candidate_by_ref(self, candidate_ref: str) -> AdoptionCandidate | None:
        row = self._fetchone(
            "SELECT document FROM adoption_candidate WHERE content_checksum=%s", (candidate_ref,)
        )
        return _model(AdoptionCandidate, row["document"]) if row else None

    def put_preregistration(self, record: PreRegistration) -> PreRegistration:
        candidate = self.adoption_candidate_by_ref(record.candidate_ref)
        if candidate is None:
            raise ValueError("pre-registration requires its persisted candidate")
        verify_preregistration(record, candidate=candidate)
        native_reader = getattr(self, "learning_candidate_by_ref")  # noqa: B009
        report_reader = getattr(self, "batch_assembly_report_for_batch")  # noqa: B009
        native = native_reader(candidate.payload_ref)
        report = report_reader(native.training_batch_ref) if native is not None else None
        verify_scoring_candidate_qualification(candidate, native=native, report=report)
        self._put_document(
            table="adoption_preregistration",
            id_column="preregistration_id",
            record_id=record.preregistration_id,
            checksum=record.content_checksum,
            document=record,
        )
        return record

    def preregistration(self, preregistration_id: str) -> PreRegistration | None:
        row = self._fetchone(
            "SELECT document FROM adoption_preregistration WHERE preregistration_id=%s",
            (preregistration_id,),
        )
        return _model(PreRegistration, row["document"]) if row else None

    def put_integrity_floor_result(self, result: IntegrityFloorResult) -> IntegrityFloorResult:
        self._put_document(
            table="integrity_floor_result",
            id_column="result_id",
            record_id=result.result_id,
            checksum=result.content_checksum,
            document=result,
        )
        return result

    def integrity_floor_result(self, result_id: str) -> IntegrityFloorResult | None:
        row = self._fetchone(
            "SELECT document FROM integrity_floor_result WHERE result_id=%s", (result_id,)
        )
        return _model(IntegrityFloorResult, row["document"]) if row else None

    def put_evaluation(self, record: EvaluationRecord) -> EvaluationRecord:
        self._put_document(
            table="adoption_evaluation",
            id_column="evaluation_id",
            record_id=record.evaluation_id,
            checksum=record.content_checksum,
            document=record,
        )
        return record

    def evaluation(self, evaluation_id: str) -> EvaluationRecord | None:
        row = self._fetchone(
            "SELECT document FROM adoption_evaluation WHERE evaluation_id=%s", (evaluation_id,)
        )
        return _model(EvaluationRecord, row["document"]) if row else None

    def put_acceptance_evidence(self, evidence: AcceptanceEvidence) -> AcceptanceEvidence:
        self._put_document(
            table="acceptance_evidence",
            id_column="acceptance_evidence_id",
            record_id=evidence.acceptance_evidence_id,
            checksum=evidence.content_checksum,
            document=evidence,
        )
        return evidence

    def acceptance_evidence(self, evidence_id: str) -> AcceptanceEvidence | None:
        row = self._fetchone(
            "SELECT document FROM acceptance_evidence WHERE acceptance_evidence_id=%s",
            (evidence_id,),
        )
        return _model(AcceptanceEvidence, row["document"]) if row else None

    def acceptance_evidence_for_evaluation(self, evaluation_ref: str) -> AcceptanceEvidence | None:
        row = self._fetchone(
            "SELECT document FROM acceptance_evidence WHERE evaluation_ref=%s", (evaluation_ref,)
        )
        return _model(AcceptanceEvidence, row["document"]) if row else None

    def put_acceptance_decision(self, decision: AcceptanceDecision) -> AcceptanceDecision:
        self._put_document(
            table="adoption_decision",
            id_column="decision_id",
            record_id=decision.decision_id,
            checksum=decision.content_checksum,
            document=decision,
        )
        return decision

    def acceptance_decision(self, decision_id: str) -> AcceptanceDecision | None:
        row = self._fetchone(
            "SELECT document FROM adoption_decision WHERE decision_id=%s", (decision_id,)
        )
        return _model(AcceptanceDecision, row["document"]) if row else None

    def acceptance_decision_by_ref(self, decision_ref: str) -> AcceptanceDecision | None:
        row = self._fetchone(
            "SELECT document FROM adoption_decision WHERE content_checksum=%s", (decision_ref,)
        )
        return _model(AcceptanceDecision, row["document"]) if row else None

    def adoption_decisions_for_candidate(
        self, candidate_ref: str
    ) -> tuple[AcceptanceDecision, ...]:
        rows = self._fetchall(
            "SELECT document FROM adoption_decision WHERE candidate_ref=%s "
            "ORDER BY (document->>'decided_at')::timestamptz,decision_id",
            (candidate_ref,),
        )
        return tuple(_model(AcceptanceDecision, row["document"]) for row in rows)

    def pending_reevaluations(self, *, as_of: datetime) -> tuple[AcceptanceDecision, ...]:
        rows = self._fetchall(
            """SELECT decision.document FROM adoption_decision decision
               WHERE decision.outcome='insufficient_evidence'
                 AND decision.reevaluate_earliest_at<=%s
                 AND NOT EXISTS (
                   SELECT 1 FROM adoption_decision newer
                    WHERE newer.preregistration_ref=decision.preregistration_ref
                      AND (newer.document->>'decided_at')::timestamptz>
                          (decision.document->>'decided_at')::timestamptz)
               ORDER BY decision.reevaluate_earliest_at,decision.decision_id""",
            (as_of,),
        )
        return tuple(_model(AcceptanceDecision, row["document"]) for row in rows)

    def pending_promotions(self) -> tuple[AcceptanceDecision, ...]:
        rows = self._fetchall(
            """SELECT decision.document FROM adoption_decision decision
               WHERE decision.outcome='promote'
                 AND NOT EXISTS (
                   SELECT 1 FROM adoption_decision newer
                    WHERE newer.preregistration_ref=decision.preregistration_ref
                      AND ((newer.document->>'decided_at')::timestamptz,
                           newer.decision_id)>
                          ((decision.document->>'decided_at')::timestamptz,
                           decision.decision_id))
                 AND NOT EXISTS (
                   SELECT 1 FROM canary_execution_receipt execution
                    WHERE execution.decision_ref=decision.content_checksum)
               ORDER BY (decision.document->>'decided_at')::timestamptz,
                        decision.decision_id"""
        )
        return tuple(_model(AcceptanceDecision, row["document"]) for row in rows)

    def put_canary_window(self, window: CanaryWindow) -> CanaryWindow:
        self._put_document(
            table="canary_window",
            id_column="window_id",
            record_id=window.window_id,
            checksum=window.content_checksum,
            document=window,
        )
        return window

    def canary_window(self, window_id: str) -> CanaryWindow | None:
        row = self._fetchone("SELECT document FROM canary_window WHERE window_id=%s", (window_id,))
        return _model(CanaryWindow, row["document"]) if row else None

    def canary_window_for_decision(self, decision_ref: str) -> CanaryWindow | None:
        row = self._fetchone(
            "SELECT document FROM canary_window WHERE decision_ref=%s", (decision_ref,)
        )
        return _model(CanaryWindow, row["document"]) if row else None

    def put_canary_execution_receipt(
        self, receipt: CanaryExecutionReceipt
    ) -> CanaryExecutionReceipt:
        self._put_document(
            table="canary_execution_receipt",
            id_column="execution_id",
            record_id=receipt.execution_id,
            checksum=receipt.content_checksum,
            document=receipt,
        )
        return receipt

    def canary_execution_receipt_for_window(self, window_ref: str) -> CanaryExecutionReceipt | None:
        row = self._fetchone(
            "SELECT document FROM canary_execution_receipt WHERE window_ref=%s",
            (window_ref,),
        )
        return _model(CanaryExecutionReceipt, row["document"]) if row else None

    def canary_windows_due(self, *, as_of: datetime) -> tuple[CanaryWindow, ...]:
        rows = self._fetchall(
            """SELECT cw.document FROM canary_window cw
               JOIN adoption_candidate candidate
                 ON candidate.content_checksum=cw.candidate_ref
               LEFT JOIN canary_assessment assessment
                 ON assessment.window_ref=cw.content_checksum
               WHERE cw.closes_at<=%s
                 AND (
                   assessment.window_ref IS NULL OR (
                     assessment.document->>'trigger' IS NOT NULL
                     AND assessment.document->>'trigger'<>'superseded'
                     AND (
                       (candidate.document->>'subject_kind'='scoring_model'
                        AND (SELECT event.kind::text FROM model_promotion_event event
                              ORDER BY event.sequence DESC LIMIT 1)='promotion'
                        AND (SELECT event.event_json->>'confirmation'
                               FROM model_promotion_event event
                              ORDER BY event.sequence DESC LIMIT 1)=
                            'decision:'||cw.decision_ref)
                       OR
                       (candidate.document->>'subject_kind'<>'scoring_model'
                        AND EXISTS (
                          SELECT 1 FROM adoption_event event
                           WHERE event.subject_kind=candidate.document->>'subject_kind'
                             AND event.subject_key=candidate.document->>'subject_key'
                             AND event.decision_ref=cw.decision_ref
                             AND event.document->>'kind'='promotion'
                             AND event.sequence=(
                               SELECT max(latest.sequence) FROM adoption_event latest
                                WHERE latest.subject_kind=event.subject_kind
                                  AND latest.subject_key=event.subject_key))))))
               ORDER BY cw.closes_at,cw.window_id""",
            (as_of,),
        )
        return tuple(_model(CanaryWindow, row["document"]) for row in rows)

    def put_canary_assessment(self, assessment: CanaryAssessment) -> CanaryAssessment:
        self._put_document(
            table="canary_assessment",
            id_column="assessment_id",
            record_id=assessment.assessment_id,
            checksum=assessment.content_checksum,
            document=assessment,
        )
        return assessment

    def canary_assessment_for_window(self, window_ref: str) -> CanaryAssessment | None:
        row = self._fetchone(
            "SELECT document FROM canary_assessment WHERE window_ref=%s", (window_ref,)
        )
        return _model(CanaryAssessment, row["document"]) if row else None

    def append_adoption_event(
        self, event: AdoptionEvent, *, expected_current: str
    ) -> AdoptionEvent:
        try:
            with self._write("learning"):
                row = self._fetchone(
                    "SELECT learning_append_adoption(%s,%s) AS document",
                    (Jsonb(event.model_dump(mode="json")), expected_current),
                )
        except Exception as exc:  # noqa: BLE001 - preserve guarded SQL refusal detail
            raise ModelPromotionRefused(str(exc)) from exc
        assert row is not None
        return _model(AdoptionEvent, row["document"])

    def adoption_events(self, subject_key: str) -> tuple[AdoptionEvent, ...]:
        rows = self._fetchall(
            "SELECT document FROM adoption_event WHERE subject_key=%s "
            "ORDER BY subject_kind,sequence",
            (subject_key,),
        )
        return tuple(_model(AdoptionEvent, row["document"]) for row in rows)

    def active_adopted_version(
        self, subject_kind: CandidateSubjectKind, subject_key: str
    ) -> AdoptedVersion:
        row = self._fetchone(
            "SELECT document FROM adoption_event WHERE subject_kind=%s AND subject_key=%s "
            "ORDER BY sequence DESC LIMIT 1",
            (subject_kind.value, subject_key),
        )
        if row is None:
            raise ModelPromotionRefused("that subject has no adoption history")
        event = _model(AdoptionEvent, row["document"])
        return AdoptedVersion(
            subject_kind=event.subject_kind,
            subject_key=event.subject_key,
            version_checksum=event.new_version_checksum,
            payload_ref=event.new_payload_ref,
            adopted_by_event_id=event.event_id,
            sequence=event.sequence,
            disabled=event.kind.value == "disable",
        )

    def active_adoption_qualification(
        self, *, candidate_ref: str, decision_ref: str
    ) -> AdoptionQualificationSnapshot | None:
        """Return one statement-level MVCC snapshot of the exact live decision chain."""
        row = self._fetchone(
            """SELECT candidate.document AS candidate,decision.document AS decision,
                      event.document AS event
                 FROM adoption_decision decision
                 JOIN adoption_candidate candidate
                   ON candidate.content_checksum=decision.candidate_ref
                 JOIN LATERAL (
                   SELECT latest.document
                     FROM adoption_event latest
                    WHERE latest.subject_kind=candidate.document->>'subject_kind'
                      AND latest.subject_key=candidate.document->>'subject_key'
                    ORDER BY latest.sequence DESC LIMIT 1
                 ) event ON event.document->>'decision_ref'=decision.content_checksum
                WHERE decision.content_checksum=%s
                  AND candidate.content_checksum=%s""",
            (decision_ref, candidate_ref),
        )
        if row is None:
            return None
        candidate = _model(AdoptionCandidate, row["candidate"])
        decision = _model(AcceptanceDecision, row["decision"])
        event = _model(AdoptionEvent, row["event"])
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
                candidate=candidate,
                decision=decision,
                active=active,
                event=event,
            )
        except ValueError:
            return None

    def adoption_status(
        self, subject_kind: CandidateSubjectKind | None = None
    ) -> tuple[AdoptedVersion, ...]:
        kind = subject_kind.value if subject_kind is not None else None
        rows = self._fetchall(
            """SELECT DISTINCT ON (subject_kind,subject_key) document
                  FROM adoption_event
                 WHERE (%s::text IS NULL OR subject_kind=%s)
                 ORDER BY subject_kind,subject_key,sequence DESC""",
            (kind, kind),
        )
        statuses = []
        for row in rows:
            event = _model(AdoptionEvent, row["document"])
            statuses.append(
                AdoptedVersion(
                    subject_kind=event.subject_kind,
                    subject_key=event.subject_key,
                    version_checksum=event.new_version_checksum,
                    payload_ref=event.new_payload_ref,
                    adopted_by_event_id=event.event_id,
                    sequence=event.sequence,
                    disabled=event.kind is AdoptionEventKind.disable,
                )
            )
        if subject_kind in {None, CandidateSubjectKind.scoring_model}:
            model_row = self._fetchone(
                """SELECT event.event_json,candidate.document AS candidate
                     FROM (SELECT event_json FROM model_promotion_event
                            ORDER BY sequence DESC LIMIT 1) event
                     JOIN adoption_decision decision
                       ON decision.content_checksum=
                          CASE WHEN event.event_json->>'confirmation' LIKE 'decision:%'
                               THEN substr(event.event_json->>'confirmation',10)
                               ELSE '' END
                     JOIN adoption_candidate candidate
                       ON candidate.content_checksum=decision.candidate_ref
                    WHERE candidate.document->>'subject_kind'='scoring_model'"""
            )
            if model_row is not None:
                event = _model(ModelPromotionEvent, model_row["event_json"])
                candidate = _model(AdoptionCandidate, model_row["candidate"])
                statuses.append(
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
        return tuple(sorted(statuses, key=lambda row: (row.subject_kind.value, row.subject_key)))


__all__ = ["AdoptionRepo"]
