"""Typed workbench-owned history and learning application service."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Callable
from uuid import uuid4

from mip_contracts.enums import (
    DerivationKind,
    EvaluationProfile,
    EvaluationRunMode,
    FeedbackLabel,
    FeedbackScope,
)
from mip_contracts.evaluation import (
    DerivedRunRequest,
    EvaluationComparison,
    EvaluationCorrectionIntent,
    EvaluationCorrectionLink,
    EvaluationGoldenCaseLink,
    EvaluationQualityCohort,
    EvaluationQualityCohortMembership,
    EvaluationRubricResponse,
    FeedbackRecord,
    QualityMetric,
)
from mip_contracts.ids import (
    EvaluationCohortId,
    EvaluationComparisonId,
    EvaluationRunId,
    FeedbackId,
    GoldenCaseId,
    SeedRevisionId,
)
from mip_contracts.outcomes import Correction


def _now() -> datetime:
    return datetime.now(tz=UTC)


class WorkbenchLearningService:
    """Owns human learning records while delegating execution and corrections to owners."""

    def __init__(
        self,
        *,
        store: Any,
        evaluation_service: Any,
        correction_owner: Callable[..., Any] | None = None,
        bench_executor: Callable[[EvaluationGoldenCaseLink], Any] | None = None,
    ) -> None:
        self.store = store
        self.evaluation_service = evaluation_service
        self.correction_owner = correction_owner
        self.bench_executor = bench_executor

    def for_store(self, store: Any) -> WorkbenchLearningService:
        bench_executor = self.bench_executor
        binder = getattr(bench_executor, "for_store", None)
        if callable(binder):
            bench_executor = binder(store)
        return WorkbenchLearningService(
            store=store,
            evaluation_service=self.evaluation_service.for_store(store),
            correction_owner=self.correction_owner,
            bench_executor=bench_executor,
        )

    def compare(
        self, run_ids: tuple[EvaluationRunId, ...], *, varied_dimension: str
    ) -> EvaluationComparison:
        return self.store.compare_runs(run_ids, varied_dimension=varied_dimension)

    def append_feedback(
        self,
        *,
        scope: FeedbackScope,
        label: FeedbackLabel,
        rubric_version: str,
        run_id: EvaluationRunId | None = None,
        comparison_id: EvaluationComparisonId | None = None,
        claim_id: str | None = None,
        stage: str | None = None,
        response: dict[str, Any] | None = None,
        supersedes: FeedbackId | None = None,
        actor: str = "operator",
    ) -> FeedbackRecord:
        bounded = EvaluationRubricResponse.model_validate(response or {})
        if scope is FeedbackScope.comparison and bounded.preferred_run_id is not None:
            comparison = self.store.comparison_detail(comparison_id)
            if comparison is None or bounded.preferred_run_id not in comparison.comparison.run_ids:
                raise ValueError("preferred run must be a member of the feedback comparison")
        elif bounded.preferred_run_id is not None:
            raise ValueError("preferred_run_id is valid only for comparison feedback")
        feedback = FeedbackRecord(
            feedback_id=FeedbackId(str(uuid4())),
            scope=scope,
            label=label,
            rubric_version=rubric_version,
            run_id=run_id,
            comparison_id=comparison_id,
            claim_id=claim_id,
            stage=stage,
            response=bounded.model_dump(mode="json", exclude_none=True),
            supersedes=supersedes,
            created_at=_now(),
            actor=actor,
        )
        self.store.append_feedback(feedback)
        return feedback

    def correct_claim(
        self, *, source_run_id: EvaluationRunId, claim_id: str, correction: Correction
    ) -> EvaluationCorrectionLink:
        if str(correction.claim_ref or "") != claim_id:
            raise ValueError("correction claim must match the evaluation claim target")
        source = self.store.run_detail(source_run_id)
        if source is None:
            raise ValueError("source evaluation run does not exist")
        target = self.store.resolve_correction_target(source_run_id, claim_id, correction.render_id)
        request = DerivedRunRequest(
            seed_revision_id=source.run.seed_revision_id,
            profile=EvaluationProfile(source.run.snapshot.profile),
            mode=EvaluationRunMode.rerender,
            source_run_id=source_run_id,
            cache_generation=source.run.snapshot.cache_generation,
            experiment_id=source.run.experiment_id,
            derivation=DerivationKind.correction,
        )
        intent = EvaluationCorrectionIntent(
            intent_id=f"correction-intent-{uuid4()}",
            run_id=source_run_id,
            claim_id=claim_id,
            render_id=correction.render_id,
            household_id=target["household_id"],
            target_slot=target["target_slot"],
            old_value=target["old_value"],
            new_value={"state": "UNKNOWN", "fact_ref": None, "resolved_by": None},
            correction=correction,
            derived_request=request.model_dump(mode="json"),
            actor="operator",
            created_at=_now(),
        )
        self.store.record_correction_intent(intent)
        return self._apply_correction_intent(intent.intent_id)

    def _apply_correction_intent(self, intent_id: str) -> EvaluationCorrectionLink:
        intent = self.store.correction_intent(intent_id)
        if intent is None:
            raise ValueError("correction intent does not exist")
        if intent.state == "abandoned":
            raise ValueError(
                f"correction intent {intent_id} is abandoned: {intent.reason or 'unknown'}"
            )
        if intent.state == "completed":
            existing = self._correction_link_for_intent(intent)
            if existing is not None:
                return existing
        correction_ref = self.store.apply_correction_mutation(intent_id)
        intent = self.store.correction_intent(intent_id)
        assert intent is not None
        derived_run_id = intent.derived_run_id
        if derived_run_id is None:
            request = DerivedRunRequest.model_validate(intent.derived_request)
            derived_run_id = self.evaluation_service.derive(intent.run_id, request)
            self.store.update_correction_intent(
                intent_id,
                state="queued",
                correction_ref=correction_ref,
                derived_run_id=derived_run_id,
            )
        elif intent.state == "mutated":
            self.store.update_correction_intent(
                intent_id,
                state="queued",
                correction_ref=correction_ref,
                derived_run_id=derived_run_id,
            )
        link = EvaluationCorrectionLink(
            run_id=intent.run_id,
            claim_id=intent.claim_id,
            correction_ref=correction_ref,
            derived_run_id=derived_run_id,
            created_at=intent.created_at or _now(),
        )
        self.store.link_evaluation_correction(link)
        self.store.update_correction_intent(
            intent_id,
            state="completed",
            correction_ref=correction_ref,
            derived_run_id=derived_run_id,
        )
        return link

    def _correction_link_for_intent(
        self, intent: EvaluationCorrectionIntent
    ) -> EvaluationCorrectionLink | None:
        detail = self.store.run_detail(intent.run_id)
        if detail is None:
            return None
        return next(
            (
                link
                for link in detail.corrections
                if link.claim_id == intent.claim_id and link.correction_ref == intent.correction_ref
            ),
            None,
        )

    def recover_correction_intents(self) -> tuple[EvaluationCorrectionLink, ...]:
        recovered: list[EvaluationCorrectionLink] = []
        for intent in self.store.correction_intents_needing_recovery():
            try:
                recovered.append(self._apply_correction_intent(intent.intent_id))
            except ValueError as exc:
                self.store.update_correction_intent(
                    intent.intent_id, state="abandoned", reason=str(exc)
                )
        return tuple(recovered)

    def create_quality_cohort(
        self,
        *,
        name: str,
        run_ids: tuple[EvaluationRunId, ...],
        metric_version: str = "phase6-v1",
    ) -> EvaluationQualityCohort:
        if not run_ids or len(set(run_ids)) != len(run_ids):
            raise ValueError("quality cohort requires distinct persisted run IDs")
        if any(self.store.run_detail(run_id) is None for run_id in run_ids):
            raise ValueError("quality cohort names an unknown evaluation run")
        cohort = EvaluationQualityCohort(
            cohort_id=EvaluationCohortId(str(uuid4())),
            name=name,
            metric_version=metric_version,
            created_at=_now(),
        )
        self.store.create_quality_cohort(
            cohort,
            tuple(
                EvaluationQualityCohortMembership(cohort_id=cohort.cohort_id, run_id=run_id)
                for run_id in run_ids
            ),
        )
        return cohort

    def persist_quality_metric(self, cohort_id: EvaluationCohortId) -> QualityMetric:
        cohort = self.store.quality_cohort(cohort_id)
        if cohort is None:
            raise ValueError("quality cohort does not exist")
        run_ids = self.store.quality_cohort_run_ids(cohort_id)
        metric = self.store.quality_metric(
            run_ids, cohort_id=cohort_id, metric_version=cohort.metric_version
        )
        return self.store.persist_quality_metric(metric)

    def link_golden_case(
        self,
        *,
        seed_revision_id: SeedRevisionId,
        source_run_id: EvaluationRunId,
        expected: dict[str, Any],
    ) -> EvaluationGoldenCaseLink:
        source = self.store.run_detail(source_run_id)
        if source is None or source.run.seed_revision_id != seed_revision_id:
            raise ValueError("golden case seed and source run must match")
        link = EvaluationGoldenCaseLink(
            golden_case_id=GoldenCaseId(str(uuid4())),
            seed_revision_id=seed_revision_id,
            source_run_id=source_run_id,
            expected=expected,
            created_at=_now(),
        )
        self.store.link_golden_case(link)
        return link

    def execute_golden_case(self, golden_case_id: GoldenCaseId) -> Any:
        if self.bench_executor is None:
            raise ValueError("the existing bench execution path is not configured")
        link = self.store.golden_case(golden_case_id)
        if link is None:
            raise ValueError("golden case does not exist")
        return self.bench_executor(link)

    def archive(self, run_id: EvaluationRunId) -> None:
        archive = getattr(self.evaluation_service, "archive", None)
        if not callable(archive):
            raise ValueError("evaluation archive owner is not configured")
        archive(run_id)


__all__ = ["WorkbenchLearningService"]
