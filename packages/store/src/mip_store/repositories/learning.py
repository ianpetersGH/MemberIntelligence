# ruff: noqa: F401, F403, F405, F811
"""Workbench learning and read-model repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mip_contracts.assessment import HouseholdAssessment

from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


class LearningRepo(_PostgresBase):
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
        if any(member.cohort_id != cohort.cohort_id for member in normalized):
            raise ValueError("quality cohort membership names another cohort")
        run_ids = [member.run_id for member in normalized]
        if len(run_ids) != len(set(run_ids)):
            raise ValueError("quality cohort membership needs distinct persisted runs")
        with self._write("workbench"):
            existing = (
                self._fetchall(
                    "SELECT run_id FROM evaluation_run WHERE run_id = ANY(%s::text[])",
                    (list(run_ids),),
                )
                if run_ids
                else []
            )
            if run_ids and len(existing) != len(run_ids):
                raise ValueError("quality cohort membership needs persisted runs")
            self._conn.execute(
                """INSERT INTO evaluation_quality_cohort
                   (cohort_id,name,metric_version,created_at) VALUES (%s,%s,%s,COALESCE(%s,now()))""",
                (cohort.cohort_id, cohort.name, cohort.metric_version, cohort.created_at),
            )
            for member in normalized:
                self._conn.execute(
                    """INSERT INTO evaluation_quality_cohort_membership (cohort_id,run_id)
                       VALUES (%s,%s)""",
                    (member.cohort_id, member.run_id),
                )
        return cohort.cohort_id

    def add_quality_cohort_member(self, member: EvaluationQualityCohortMembership) -> None:
        with self._write("workbench"):
            self._conn.execute(
                """INSERT INTO evaluation_quality_cohort_membership (cohort_id,run_id)
                   VALUES (%s,%s)""",
                (member.cohort_id, member.run_id),
            )

    def quality_cohort(self, cohort: EvaluationCohortId) -> EvaluationQualityCohort | None:
        row = self._fetchone(
            "SELECT * FROM evaluation_quality_cohort WHERE cohort_id=%s", (cohort,)
        )
        return EvaluationQualityCohort.model_validate(row) if row else None

    def quality_cohort_run_ids(self, cohort: EvaluationCohortId) -> tuple[EvaluationRunId, ...]:
        return tuple(
            EvaluationRunId(row["run_id"])
            for row in self._fetchall(
                """SELECT run_id FROM evaluation_quality_cohort_membership
                   WHERE cohort_id=%s ORDER BY run_id""",
                (cohort,),
            )
        )

    def link_golden_case(self, link: EvaluationGoldenCaseLink) -> GoldenCaseId:
        with self._write("workbench"):
            self._conn.execute(
                """INSERT INTO evaluation_golden_case_link
                   (golden_case_id,seed_revision_id,source_run_id,expected,created_at)
                   VALUES (%s,%s,%s,%s,COALESCE(%s,now()))""",
                (
                    link.golden_case_id,
                    link.seed_revision_id,
                    link.source_run_id,
                    Jsonb(link.expected),
                    link.created_at,
                ),
            )
        return link.golden_case_id

    def golden_case(self, golden_case_id: GoldenCaseId) -> EvaluationGoldenCaseLink | None:
        row = self._fetchone(
            "SELECT * FROM evaluation_golden_case_link WHERE golden_case_id=%s", (golden_case_id,)
        )
        return EvaluationGoldenCaseLink.model_validate(row) if row else None

    def quality_cohorts(self) -> tuple[EvaluationQualityCohort, ...]:
        return tuple(
            EvaluationQualityCohort.model_validate(row)
            for row in self._fetchall(
                "SELECT * FROM evaluation_quality_cohort ORDER BY created_at DESC,cohort_id"
            )
        )

    def latest_quality_metric(self, cohort: EvaluationCohortId) -> QualityMetric | None:
        row = self._fetchone(
            """SELECT * FROM evaluation_quality_metric WHERE cohort_id=%s
               ORDER BY created_at DESC,metric_id DESC LIMIT 1""",
            (cohort,),
        )
        return QualityMetric.model_validate(row) if row else None

    def audit_local_download(self, run_id: EvaluationRunId, artifact_id: str) -> None:
        self._audit_read("local_download", "evaluation_artifact", f"{run_id}:{artifact_id}")

    def workbench_system_status(self) -> WorkbenchSystemStatus:
        schema = self._fetchone("SELECT max(version) AS version FROM schema_migrations")
        counts = self._fetchone(
            """SELECT count(*) FILTER (WHERE state='queued') AS queued,
                      count(*) FILTER (WHERE state='running') AS running,
                      count(*) FILTER (WHERE state='attention_required') AS attention
               FROM evaluation_job"""
        )
        lease = self._fetchone(
            "SELECT owner,expires_at FROM evaluation_execution_lease WHERE only_row=true"
        )
        active = self._fetchone(
            """SELECT job.run_id,
                      (SELECT stage.stage FROM evaluation_stage_event stage
                       WHERE stage.run_id=job.run_id AND stage.state='running'
                       ORDER BY stage.started_at DESC,stage.attempt DESC LIMIT 1) AS current_stage,
                      (SELECT count(DISTINCT stage.stage) FROM evaluation_stage_event stage
                       WHERE stage.run_id=job.run_id
                         AND stage.state NOT IN ('pending','running')) AS completed_stage_count
               FROM evaluation_job job
               WHERE job.state IN ('leased','running')
               ORDER BY job.sequence LIMIT 1"""
        )
        return WorkbenchSystemStatus(
            schema_version=str(schema["version"] if schema else "unavailable"),
            queued_jobs=int(counts["queued"] if counts else 0),
            running_jobs=int(counts["running"] if counts else 0),
            attention_jobs=int(counts["attention"] if counts else 0),
            active_worker=lease["owner"] if lease else None,
            lease_expires_at=lease["expires_at"] if lease else None,
            active_run_id=active["run_id"] if active else None,
            current_stage=active["current_stage"] if active else None,
            completed_stage_count=int(active["completed_stage_count"] if active else 0),
            components=(
                WorkbenchComponentStatus(name="PostgreSQL", status="ready"),
                WorkbenchComponentStatus(
                    name="evaluation worker",
                    status="ready" if lease and lease["owner"] else "unavailable",
                    detail="No active lease" if not lease or not lease["owner"] else "Lease active",
                ),
                WorkbenchComponentStatus(
                    name="optional CRM read feed",
                    status="unavailable",
                    detail="Optional feed is not configured; no live check was attempted.",
                ),
                WorkbenchComponentStatus(
                    name="optional public event feed",
                    status="unavailable",
                    detail="Optional feed is not configured; no live check was attempted.",
                ),
            ),
        )

    def quality_metric(
        self,
        cohort: tuple[EvaluationRunId, ...],
        *,
        cohort_id: EvaluationCohortId | None = None,
        metric_version: str = "phase6-v1",
    ) -> QualityMetric:
        if not cohort:
            return QualityMetric(
                cohort_id=cohort_id,
                metric_version=metric_version,
                cohort_run_ids=(),
                denominator=0,
                human_feedback_count=0,
                preferred_count=0,
            )
        if len(set(cohort)) != len(cohort):
            raise ValueError("quality metric cohort must contain distinct run IDs")
        rows = [self.run_detail(run_id) for run_id in cohort]
        if any(detail is None for detail in rows):
            raise ValueError("quality metric cohort names an unknown evaluation run")
        if cohort_id is not None and self.quality_cohort_run_ids(cohort_id) != tuple(
            sorted(cohort)
        ):
            raise ValueError(
                "quality metric run IDs must exactly match persisted cohort membership"
            )
        known = sum((detail.actual_cost for detail in rows if detail is not None), Decimal(0))
        possible = sum((detail.possible_cost for detail in rows if detail is not None), Decimal(0))
        feedback_rows = self._fetchall("SELECT * FROM evaluation_feedback WHERE actor_type='human'")
        comparison_ids = {
            row["comparison_id"] for row in feedback_rows if row["comparison_id"] is not None
        }
        comparisons = (
            [
                EvaluationComparison.model_validate(row)
                for row in self._fetchall(
                    "SELECT * FROM evaluation_comparison WHERE comparison_id = ANY(%s)",
                    (list(comparison_ids),),
                )
            ]
            if comparison_ids
            else []
        )
        feedback = [FeedbackRecord.model_validate(row) for row in feedback_rows]
        projection = project_quality_feedback(cohort, comparisons=comparisons, feedback=feedback)
        return QualityMetric(
            cohort_id=cohort_id,
            metric_version=metric_version,
            cohort_run_ids=cohort,
            denominator=len(cohort),
            human_feedback_count=projection.human_feedback_count,
            preferred_count=projection.preferred_count,
            known_cost=Money(known),
            possible_cost=Money(possible),
            label_counts=projection.label_counts,
            preference_denominator=projection.preference_denominator,
            comparison_excluded_count=projection.comparison_excluded_count,
        )

    def persist_quality_metric(self, metric: QualityMetric) -> QualityMetric:
        if metric.cohort_id is None:
            raise ValueError("persisted quality metrics require a named cohort")
        persisted = metric.model_copy(update={"metric_id": metric.metric_id or str(uuid4())})
        with self._write("workbench"):
            self._conn.execute(
                """INSERT INTO evaluation_quality_metric
                   (metric_id,cohort_id,metric_version,cohort_run_ids,denominator,
                    human_feedback_count,preferred_count,known_cost,possible_cost,label_counts,
                    preference_denominator,comparison_excluded_count)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    persisted.metric_id,
                    persisted.cohort_id,
                    persisted.metric_version,
                    Jsonb(list(persisted.cohort_run_ids)),
                    persisted.denominator,
                    persisted.human_feedback_count,
                    persisted.preferred_count,
                    persisted.known_cost,
                    persisted.possible_cost,
                    Jsonb({key.value: value for key, value in persisted.label_counts.items()}),
                    persisted.preference_denominator,
                    persisted.comparison_excluded_count,
                ),
            )
        return persisted

    def record_run_state(self, row: RunStateRow) -> None:
        """Append one attempt; the latest-per-stage read drives resumability.

        Attempt history is retained because an owed stage may spend before deferring and
        later advance from cache at zero marginal cost. Durable ceilings must see both
        outcomes even though only the latest one is the current stage state.
        """
        with self._write("orchestrator"):
            self._conn.execute(
                """
                INSERT INTO run_state (run_id, record_id, stage, status, cost, completed_at)
                VALUES (%s,%s,%s,%s::stage_status,%s,%s)
                """,
                (
                    row.run_id,
                    row.record_id,
                    row.stage,
                    row.status.value,
                    row.cost,
                    row.completed_at,
                ),
            )

    def run_state_for(self, run_id: RunId, record_id: HouseholdId) -> list[RunStateRow]:
        """Latest attempt for each stage, deterministically projected for resume checks."""
        return [
            RunStateRow(
                run_id=RunId(row["run_id"]),
                record_id=HouseholdId(row["record_id"]),
                stage=row["stage"],
                status=row["status"],
                cost=row["cost"],
                completed_at=row["completed_at"],
            )
            for row in self._fetchall(
                """SELECT DISTINCT ON (stage) * FROM run_state
                   WHERE run_id = %s AND record_id = %s
                   ORDER BY stage, attempt_seq DESC""",
                (run_id, record_id),
            )
        ]

    def run_state_rows(self) -> list[RunStateRow]:
        """All attempt rows, including those written by earlier processes."""
        return [
            RunStateRow(
                run_id=RunId(row["run_id"]),
                record_id=HouseholdId(row["record_id"]),
                stage=row["stage"],
                status=row["status"],
                cost=row["cost"],
                completed_at=row["completed_at"],
            )
            for row in self._fetchall(
                """SELECT * FROM run_state
                   ORDER BY completed_at NULLS LAST, attempt_seq"""
            )
        ]

    def record_score(self, row: ScoreRow) -> None:
        with self._write("scoring"):
            self._conn.execute(
                """
                INSERT INTO score (household_id, run_id, fit, evidence_strength, completeness,
                                   quadrant, tier, capacity_norm, lookalike_norm, social_boost,
                                   families_evidenced, reason_codes, referral_route,
                                   surfaced_by, model_version, include_research,
                                   exploration_eligible, territorial_ceiling_applied,
                                   computed_at)
                VALUES (%s,%s,%s,%s,%s,%s::quadrant,%s::tier,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    row.household_id,
                    row.run_id,
                    row.fit,
                    row.evidence_strength,
                    row.completeness,
                    row.quadrant.value,
                    row.tier.value,
                    row.capacity_norm,
                    row.lookalike_norm,
                    row.social_boost,
                    row.families_evidenced,
                    Jsonb([code.model_dump() for code in row.reason_codes]),
                    row.referral_route,
                    row.surfaced_by,
                    row.model_version,
                    row.include_research,
                    row.exploration_eligible,
                    row.territorial_ceiling_applied,
                    row.computed_at or _now(),
                ),
            )
            if row.evaluation_run_id is not None:
                self._conn.execute(
                    """UPDATE score SET evaluation_run_id=%s
                       WHERE score_seq=(SELECT max(score_seq) FROM score
                                        WHERE household_id=%s
                                          AND run_id IS NOT DISTINCT FROM %s)""",
                    (row.evaluation_run_id, row.household_id, row.run_id),
                )

    def record_assessment(self, assessment: HouseholdAssessment, score_row: ScoreRow) -> None:
        if assessment.household_id != score_row.household_id:
            raise ValueError("assessment and score row must name the same household")
        with self._write("scoring"):
            self.record_score(score_row)
            score_record = self._fetchone(
                "SELECT currval(pg_get_serial_sequence('score', 'score_seq')) AS seq"
            )
            assert score_record is not None
            score_seq = score_record["seq"]
            self._conn.execute(
                """INSERT INTO household_assessment
                   (household_id, model_version, weights_version, opportunity_point,
                    readiness_state, readiness_point, confidence, completeness,
                    unavailable_share, assessed_weight, assessment_state, lane, document, score_seq,
                    computed_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,now()))""",
                (
                    assessment.household_id,
                    score_row.model_version,
                    assessment.weights_version,
                    assessment.opportunity_point,
                    assessment.readiness_state.value,
                    assessment.readiness_point,
                    assessment.confidence,
                    assessment.completeness,
                    assessment.unavailable_share,
                    assessment.assessed_weight,
                    assessment.assessment_state.value,
                    assessment.lane.value,
                    Jsonb(assessment.model_dump(mode="json")),
                    score_seq,
                    assessment.as_of,
                ),
            )

    def scores_for(self, household: HouseholdId) -> list[ScoreRow]:
        return [
            ScoreRow(
                household_id=HouseholdId(row["household_id"]),
                run_id=RunId(row["run_id"]) if row["run_id"] else None,
                evaluation_run_id=(
                    EvaluationRunId(row["evaluation_run_id"])
                    if row.get("evaluation_run_id")
                    else None
                ),
                fit=row["fit"],
                evidence_strength=row["evidence_strength"],
                completeness=row["completeness"],
                quadrant=row["quadrant"],
                tier=row["tier"],
                capacity_norm=row["capacity_norm"],
                lookalike_norm=row["lookalike_norm"],
                social_boost=row["social_boost"],
                families_evidenced=row["families_evidenced"],
                reason_codes=row["reason_codes"],
                referral_route=PersonId(row["referral_route"]) if row["referral_route"] else None,
                surfaced_by=row["surfaced_by"],
                model_version=row["model_version"],
                include_research=row["include_research"],
                exploration_eligible=row["exploration_eligible"],
                territorial_ceiling_applied=row["territorial_ceiling_applied"],
                computed_at=row["computed_at"],
            )
            for row in self._fetchall(
                "SELECT * FROM score WHERE household_id = %s ORDER BY score_seq", (household,)
            )
        ]

    def assessments_for(self, household: HouseholdId) -> list[HouseholdAssessment]:
        return [
            HouseholdAssessment.model_validate(row["document"])
            for row in self._fetchall(
                """SELECT document FROM household_assessment WHERE household_id=%s
                   ORDER BY computed_at, assessment_seq""",
                (household,),
            )
        ]

    def latest_assessment(self, household: HouseholdId) -> HouseholdAssessment | None:
        row = self._fetchone(
            """SELECT document FROM household_assessment WHERE household_id=%s
               ORDER BY computed_at DESC, assessment_seq DESC LIMIT 1""",
            (household,),
        )
        return HouseholdAssessment.model_validate(row["document"]) if row else None
