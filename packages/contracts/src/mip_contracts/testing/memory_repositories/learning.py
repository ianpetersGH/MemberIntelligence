# ruff: noqa: F401, F403, F405, F811
"""Workbench learning and read-model repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mip_contracts.assessment import HouseholdAssessment

from .. import memory_store as _facade
from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


def _now() -> datetime:
    return _facade._now()


class LearningRepo(_InMemoryBase):
    """Mechanical LearningRepo mixin; state and transaction ownership remain on the facade."""

    def create_quality_cohort(
        self,
        cohort: EvaluationQualityCohort,
        members: Sequence[EvaluationQualityCohortMembership | EvaluationRunId] = (),
    ) -> EvaluationCohortId:
        normalized = tuple(
            member
            if isinstance(member, EvaluationQualityCohortMembership)
            else EvaluationQualityCohortMembership(cohort_id=cohort.cohort_id, run_id=member)
            for member in members
        )
        if cohort.cohort_id in self.evaluation_quality_cohorts:
            raise ValueError("quality cohort already exists")
        if any(member.cohort_id != cohort.cohort_id for member in normalized):
            raise ValueError("quality cohort membership names another cohort")
        run_ids = [member.run_id for member in normalized]
        if len(run_ids) != len(set(run_ids)) or any(
            run_id not in self.evaluation_runs for run_id in run_ids
        ):
            raise ValueError("quality cohort membership needs distinct persisted runs")
        new_cohorts = dict(self.evaluation_quality_cohorts)
        new_members = set(self.evaluation_quality_members)
        new_cohorts[cohort.cohort_id] = cohort
        new_members.update((member.cohort_id, member.run_id) for member in normalized)
        self.evaluation_quality_cohorts = new_cohorts
        self.evaluation_quality_members = new_members
        return cohort.cohort_id

    def add_quality_cohort_member(self, member: EvaluationQualityCohortMembership) -> None:
        if (
            member.cohort_id not in self.evaluation_quality_cohorts
            or member.run_id not in self.evaluation_runs
        ):
            raise ValueError("quality cohort membership needs persisted parents")
        self.evaluation_quality_members.add((member.cohort_id, member.run_id))

    def quality_cohort(self, cohort: EvaluationCohortId) -> EvaluationQualityCohort | None:
        return self.evaluation_quality_cohorts.get(cohort)

    def quality_cohort_run_ids(self, cohort: EvaluationCohortId) -> tuple[EvaluationRunId, ...]:
        return tuple(
            sorted(run for cohort_id, run in self.evaluation_quality_members if cohort_id == cohort)
        )

    def link_golden_case(self, link: EvaluationGoldenCaseLink) -> GoldenCaseId:
        self.evaluation_golden_cases[link.golden_case_id] = link
        return link.golden_case_id

    def golden_case(self, golden_case_id: GoldenCaseId) -> EvaluationGoldenCaseLink | None:
        return self.evaluation_golden_cases.get(golden_case_id)

    def quality_cohorts(self) -> tuple[EvaluationQualityCohort, ...]:
        return tuple(self.evaluation_quality_cohorts.values())

    def latest_quality_metric(self, cohort: EvaluationCohortId) -> QualityMetric | None:
        return next(
            (row for row in reversed(self.evaluation_quality_metrics) if row.cohort_id == cohort),
            None,
        )

    def audit_local_download(self, run_id: EvaluationRunId, artifact_id: str) -> None:
        self._record_audit(
            "store", "local_download", "evaluation_artifact", f"{run_id}:{artifact_id}"
        )

    def workbench_system_status(self) -> WorkbenchSystemStatus:
        active_jobs = tuple(
            row for row in self.evaluation_jobs.values() if row.state.value in {"leased", "running"}
        )
        active_job = min(active_jobs, key=lambda row: row.sequence) if active_jobs else None
        active_stages = tuple(
            row
            for row in self.evaluation_stages
            if active_job is not None and row.run_id == active_job.run_id
        )
        return WorkbenchSystemStatus(
            schema_version="memory-test-only",
            queued_jobs=sum(
                1 for row in self.evaluation_jobs.values() if row.state.value == "queued"
            ),
            running_jobs=sum(
                1 for row in self.evaluation_jobs.values() if row.state.value == "running"
            ),
            attention_jobs=sum(
                1
                for row in self.evaluation_jobs.values()
                if row.state.value == "attention_required"
            ),
            active_worker=active_job.lease_owner if active_job else None,
            lease_expires_at=active_job.lease_expires_at if active_job else None,
            active_run_id=active_job.run_id if active_job else None,
            current_stage=next(
                (row.stage for row in reversed(active_stages) if row.state.value == "running"),
                None,
            ),
            completed_stage_count=len(
                {
                    row.stage
                    for row in active_stages
                    if row.state.value not in {"pending", "running"}
                }
            ),
            components=(WorkbenchComponentStatus(name="InMemoryStore", status="unavailable"),),
        )

    def quality_metric(
        self,
        cohort: tuple[EvaluationRunId, ...],
        *,
        cohort_id: EvaluationCohortId | None = None,
        metric_version: str = "phase6-v1",
    ) -> QualityMetric:
        if len(set(cohort)) != len(cohort) or any(
            run not in self.evaluation_runs for run in cohort
        ):
            raise ValueError("quality metric cohort must contain distinct persisted run IDs")
        details = [self.run_detail(run_id) for run_id in cohort]
        projection = project_quality_feedback(
            cohort,
            comparisons=self.evaluation_comparisons.values(),
            feedback=self.evaluation_feedback.values(),
        )
        return QualityMetric(
            cohort_id=cohort_id,
            metric_version=metric_version,
            cohort_run_ids=cohort,
            denominator=len(cohort),
            human_feedback_count=projection.human_feedback_count,
            preferred_count=projection.preferred_count,
            known_cost=sum((item.actual_cost for item in details if item is not None), 0),
            possible_cost=sum((item.possible_cost for item in details if item is not None), 0),
            label_counts=projection.label_counts,
            preference_denominator=projection.preference_denominator,
            comparison_excluded_count=projection.comparison_excluded_count,
        )

    def persist_quality_metric(self, metric: QualityMetric) -> QualityMetric:
        if metric.cohort_id is None:
            raise ValueError("persisted quality metrics require a named cohort")
        if self.quality_cohort_run_ids(metric.cohort_id) != tuple(sorted(metric.cohort_run_ids)):
            raise ValueError(
                "quality metric run IDs must exactly match persisted cohort membership"
            )
        persisted = metric.model_copy(
            update={"metric_id": metric.metric_id or self._next("quality")}
        )
        self.evaluation_quality_metrics.append(persisted)
        return persisted

    def run_state_rows(self) -> list[RunStateRow]:
        """The in-memory store has no durable run-state table; composition uses JSON state."""
        return []

    def record_score(self, row: ScoreRow) -> None:
        self.scores.append(row)

    def record_assessment(self, assessment: HouseholdAssessment, score_row: ScoreRow) -> None:
        if assessment.household_id != score_row.household_id:
            raise ValueError("assessment and score row must name the same household")
        self.record_score(score_row)
        self._assessment_sequence += 1
        self.assessments.append((self._assessment_sequence, assessment.as_of or _now(), assessment))

    def scores_for(self, household: HouseholdId) -> list[ScoreRow]:
        return [row for row in self.scores if row.household_id == household]

    def assessments_for(self, household: HouseholdId) -> list[HouseholdAssessment]:
        return [row for _, _, row in self.assessments if row.household_id == household]

    def latest_assessment(self, household: HouseholdId) -> HouseholdAssessment | None:
        rows = [
            (computed_at, seq, row)
            for seq, computed_at, row in self.assessments
            if row.household_id == household
        ]
        if not rows:
            return None
        return max(rows, key=lambda item: (item[0], item[1]))[2]
