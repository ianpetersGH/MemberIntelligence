"""PostgreSQL repository for the Phase 8.7 exploration allocator and learning loop.

Reads are plain SQL. The training lease and the promotion append go through the guarded
functions the baseline installs, so a caller without learning write authority is refused by
name rather than by a bare permission error, and a concurrent promotion loser is told which
version actually won.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from mip_contracts.adoption import (
    BatchAssemblyReport,
    CandidateQualification,
    batch_example_lineage_error,
    batch_lineage_error,
    verify_batch_assembly_report,
)
from mip_contracts.learning import (
    ActiveModelVersion,
    DigestSelectionReceipt,
    ExplorationAppearanceLink,
    ExplorationCohort,
    ExplorationPlan,
    LearningCandidateVersion,
    ModelPromotionEvent,
    ModelPromotionRefused,
    OutcomeBatchSpec,
    ShadowComparisonRow,
    TrainingBatch,
    TrainingLease,
    TrainingRefusal,
    active_model_version,
    build_exploration_cohort,
)
from mip_contracts.outcomes import BehaviorTransition, OutcomeAppearance, RateDecision
from mip_contracts.render import RenderDoc

if TYPE_CHECKING:
    from mip_contracts.ids import RenderId

    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _model(model: type[Any], document: dict[str, Any]) -> Any:
    return model.model_validate_json(json.dumps(document, default=str))


class ExplorationLearningRepo(_PostgresBase):
    if TYPE_CHECKING:
        # Supplied by ``RendersRepo`` on the composed facade. It is declared rather than
        # ignored because mypy cannot see a sibling mixin's methods through the
        # repositories' star imports, and the seam is worth naming.
        def create_draft(self, doc: RenderDoc, *, actor: str = ...) -> RenderId: ...

    # -- exploration --------------------------------------------------------------------

    def create_digest_draft(
        self, doc: RenderDoc, plan: ExplorationPlan, *, actor: str = "assembler"
    ) -> DigestSelectionReceipt:
        """Create the digest draft and seal its cohort in one unit of work.

        ``create_draft``'s own ``_write`` scope becomes a savepoint under this transaction,
        so a failure sealing the cohort takes the draft with it and no orphan cohort — or
        orphan draft — survives the crash.
        """
        with self.transaction():
            render_id = self.create_draft(doc, actor=actor)
            cohort = build_exploration_cohort(
                render_ref=str(render_id), plan=plan, sealed_at=datetime.now(tz=UTC)
            )
            with self._write("assembler"):
                self._conn.execute(
                    """INSERT INTO exploration_cohort(cohort_id,render_ref,period_ref,seed,
                           model_version,denominator,exploration_capacity,ordinary_capacity,
                           content_checksum,cohort_json)
                       VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        cohort.cohort_id,
                        cohort.render_ref,
                        plan.period_ref,
                        plan.seed,
                        plan.model_version,
                        plan.denominator,
                        plan.exploration_capacity,
                        plan.ordinary_capacity,
                        cohort.content_checksum,
                        Jsonb(cohort.model_dump(mode="json")),
                    ),
                )
        return DigestSelectionReceipt(render_ref=cohort.render_ref, cohort=cohort)

    def exploration_cohort(self, cohort_id: str) -> ExplorationCohort | None:
        row = self._fetchone(
            "SELECT cohort_json FROM exploration_cohort WHERE cohort_id=%s", (cohort_id,)
        )
        return _model(ExplorationCohort, row["cohort_json"]) if row else None

    def exploration_cohort_for_render(self, render_ref: str) -> ExplorationCohort | None:
        row = self._fetchone(
            "SELECT cohort_json FROM exploration_cohort WHERE render_ref=%s", (render_ref,)
        )
        return _model(ExplorationCohort, row["cohort_json"]) if row else None

    def record_exploration_appearances(
        self, cohort_id: str, links: tuple[ExplorationAppearanceLink, ...]
    ) -> None:
        cohort = self.exploration_cohort(cohort_id)
        if cohort is None:
            raise ValueError("appearance links require a sealed exploration cohort")
        selected = {row.household_ref for row in cohort.plan.selected}
        with self._write("assembler"):
            for link in links:
                if link.cohort_id != cohort_id:
                    raise ValueError("appearance link names another cohort")
                if link.household_ref not in selected:
                    raise ValueError("appearance link names a household outside the cohort")
                self._conn.execute(
                    """INSERT INTO exploration_appearance_link(cohort_id,household_ref,
                           appearance_ref,linked_at)
                       VALUES(%s,%s,%s,%s)
                       ON CONFLICT (cohort_id,household_ref,appearance_ref) DO NOTHING""",
                    (link.cohort_id, link.household_ref, link.appearance_ref, link.linked_at),
                )

    def exploration_appearances(self, cohort_id: str) -> tuple[ExplorationAppearanceLink, ...]:
        rows = self._fetchall(
            """SELECT cohort_id,household_ref,appearance_ref,linked_at
                 FROM exploration_appearance_link WHERE cohort_id=%s
                ORDER BY household_ref,appearance_ref""",
            (cohort_id,),
        )
        return tuple(ExplorationAppearanceLink.model_validate(row) for row in rows)

    # -- outcome batches, training, candidates, shadow ------------------------------------

    def put_outcome_batch_spec(self, spec: OutcomeBatchSpec) -> OutcomeBatchSpec:
        with self._write("learning"):
            self._conn.execute(
                """INSERT INTO outcome_batch_spec(batch_spec_id,evidence_scope,origin_class,
                       window_start,window_end,content_checksum,spec_json)
                   VALUES(%s,%s::evidence_scope,%s::first_party_origin_class,%s,%s,%s,%s)
                   ON CONFLICT (batch_spec_id) DO NOTHING""",
                (
                    spec.batch_spec_id,
                    spec.evidence_scope.value,
                    spec.origin_class.value,
                    spec.window_start,
                    spec.window_end,
                    spec.content_checksum,
                    Jsonb(spec.model_dump(mode="json")),
                ),
            )
        return spec

    def outcome_batch_spec(self, batch_spec_id: str) -> OutcomeBatchSpec | None:
        row = self._fetchone(
            "SELECT spec_json FROM outcome_batch_spec WHERE batch_spec_id=%s", (batch_spec_id,)
        )
        return _model(OutcomeBatchSpec, row["spec_json"]) if row else None

    def claim_training_run(self, lease: TrainingLease) -> TrainingLease | None:
        row = self._fetchone(
            "SELECT learning_claim_training_run(%s) AS document",
            (Jsonb(lease.model_dump(mode="json")),),
        )
        assert row is not None
        return _model(TrainingLease, row["document"]) if row["document"] else None

    def complete_training_batch(self, batch: TrainingBatch, claim_token: str) -> TrainingBatch:
        with self._write("learning"):
            self._conn.execute(
                "SELECT learning_release_training_lease(%s,%s)", (batch.spec_ref, claim_token)
            )
            self._conn.execute(
                """INSERT INTO training_batch(batch_id,spec_ref,sample_size,content_checksum,
                       batch_json)
                   VALUES(%s,%s,%s,%s,%s) ON CONFLICT (batch_id) DO NOTHING""",
                (
                    batch.batch_id,
                    batch.spec_ref,
                    len(batch.examples),
                    batch.content_checksum,
                    Jsonb(batch.model_dump(mode="json")),
                ),
            )
        return batch

    def record_training_refusal(
        self, refusal: TrainingRefusal, claim_token: str
    ) -> TrainingRefusal:
        with self._write("learning"):
            self._conn.execute(
                "SELECT learning_release_training_lease(%s,%s)", (refusal.spec_ref, claim_token)
            )
            self._conn.execute(
                """INSERT INTO training_refusal(refusal_id,spec_ref,failed_guard_count,
                       content_checksum,refusal_json)
                   VALUES(%s,%s,%s,%s,%s) ON CONFLICT (refusal_id) DO NOTHING""",
                (
                    refusal.refusal_id,
                    refusal.spec_ref,
                    len(refusal.failed_guards),
                    refusal.content_checksum,
                    Jsonb(refusal.model_dump(mode="json")),
                ),
            )
        return refusal

    def training_batch(self, batch_id: str) -> TrainingBatch | None:
        row = self._fetchone("SELECT batch_json FROM training_batch WHERE batch_id=%s", (batch_id,))
        return _model(TrainingBatch, row["batch_json"]) if row else None

    def training_batch_by_ref(self, batch_ref: str) -> TrainingBatch | None:
        row = self._fetchone(
            "SELECT batch_json FROM training_batch WHERE content_checksum=%s", (batch_ref,)
        )
        return _model(TrainingBatch, row["batch_json"]) if row else None

    def training_refusals(self, spec_ref: str) -> tuple[TrainingRefusal, ...]:
        rows = self._fetchall(
            "SELECT refusal_json FROM training_refusal WHERE spec_ref=%s ORDER BY refusal_id",
            (spec_ref,),
        )
        return tuple(_model(TrainingRefusal, row["refusal_json"]) for row in rows)

    def _verified_batch_assembly_report(self, document: dict[str, Any]) -> BatchAssemblyReport:
        report = _model(BatchAssemblyReport, document)
        spec_row = self._fetchone(
            "SELECT spec_json FROM outcome_batch_spec WHERE content_checksum=%s",
            (report.spec_ref,),
        )
        terminal_row = (
            self._fetchone(
                "SELECT batch_json AS document FROM training_batch WHERE content_checksum=%s",
                (report.batch_ref,),
            )
            if report.batch_ref is not None
            else self._fetchone(
                "SELECT refusal_json AS document FROM training_refusal WHERE content_checksum=%s",
                (report.refusal_ref,),
            )
        )
        if spec_row is None or terminal_row is None:
            raise ValueError("batch assembly report has missing persisted lineage")
        terminal_model = TrainingBatch if report.batch_ref is not None else TrainingRefusal
        spec = _model(OutcomeBatchSpec, spec_row["spec_json"])
        terminal = _model(terminal_model, terminal_row["document"])
        verified = verify_batch_assembly_report(
            report,
            spec=spec,
            terminal=terminal,
        )
        if verified.qualification is CandidateQualification.qualified:
            examples = terminal.examples if isinstance(terminal, TrainingBatch) else ()
            admitted_households: set[str] = set()
            for index, admitted in enumerate(verified.admitted):
                transition_row = self._fetchone(
                    "SELECT transition_json FROM phase85_behavior_transition WHERE transition_id=%s",
                    (admitted.transition_ref,),
                )
                appearance_row = self._fetchone(
                    "SELECT appearance_json FROM phase85_outcome_appearance WHERE appearance_id=%s",
                    (admitted.appearance_ref,),
                )
                decision_row = self._fetchone(
                    "SELECT decision_json FROM phase85_rate_decision WHERE decision_id=%s",
                    (admitted.rate_decision_ref,),
                )
                if transition_row is None or appearance_row is None or decision_row is None:
                    raise ValueError("qualified assembly report requires persisted outcome lineage")
                transition = _model(BehaviorTransition, transition_row["transition_json"])
                defect = batch_lineage_error(
                    spec=spec,
                    transition=transition,
                    appearance=_model(OutcomeAppearance, appearance_row["appearance_json"]),
                    rate_decision=_model(RateDecision, decision_row["decision_json"]),
                )
                if defect is not None:
                    raise ValueError(f"qualified assembly report lineage invalid: {defect}")
                household = str(transition.product_household_id)
                if household in admitted_households:
                    raise ValueError("qualified assembly report admits a household more than once")
                admitted_households.add(household)
                if index < len(examples):
                    defect = batch_example_lineage_error(
                        example=examples[index], transition=transition
                    )
                    if defect is not None:
                        raise ValueError(
                            f"qualified assembly report example lineage invalid: {defect}"
                        )
        return verified

    def put_batch_assembly_report(self, report: BatchAssemblyReport) -> BatchAssemblyReport:
        verified = self._verified_batch_assembly_report(report.model_dump(mode="json"))
        with self._write("learning"):
            self._conn.execute(
                """INSERT INTO batch_assembly_report(report_id,spec_ref,batch_ref,refusal_ref,
                       qualification,admitted_count,excluded_count,content_checksum,report_json)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (report_id) DO NOTHING""",
                (
                    verified.report_id,
                    verified.spec_ref,
                    verified.batch_ref,
                    verified.refusal_ref,
                    verified.qualification.value,
                    verified.admitted_count,
                    len(verified.excluded),
                    verified.content_checksum,
                    Jsonb(verified.model_dump(mode="json")),
                ),
            )
        stored = self.batch_assembly_report(verified.report_id)
        if stored != verified:
            raise ValueError("batch assembly report checksum collision")
        return verified

    def batch_assembly_report(self, report_id: str) -> BatchAssemblyReport | None:
        row = self._fetchone(
            "SELECT report_json FROM batch_assembly_report WHERE report_id=%s", (report_id,)
        )
        return self._verified_batch_assembly_report(row["report_json"]) if row else None

    def batch_assembly_report_for_batch(self, batch_ref: str) -> BatchAssemblyReport | None:
        rows = self._fetchall(
            "SELECT report_json FROM batch_assembly_report WHERE batch_ref=%s", (batch_ref,)
        )
        if len(rows) > 1:
            raise ValueError("a training batch has ambiguous assembly reports")
        return self._verified_batch_assembly_report(rows[0]["report_json"]) if rows else None

    def put_learning_candidate(
        self, candidate: LearningCandidateVersion
    ) -> LearningCandidateVersion:
        with self._write("learning"):
            self._conn.execute(
                """INSERT INTO learning_candidate_version(candidate_version_id,
                       training_batch_ref,kind,payload_checksum,content_checksum,candidate_json)
                   VALUES(%s,%s,%s::learning_candidate_kind,%s,%s,%s)
                   ON CONFLICT (candidate_version_id) DO NOTHING""",
                (
                    candidate.candidate_version_id,
                    candidate.training_batch_ref,
                    candidate.kind.value,
                    candidate.payload_checksum,
                    candidate.content_checksum,
                    Jsonb(candidate.model_dump(mode="json")),
                ),
            )
        return candidate

    def learning_candidate(self, version_id: str) -> LearningCandidateVersion | None:
        row = self._fetchone(
            """SELECT candidate_json FROM learning_candidate_version
                WHERE candidate_version_id=%s""",
            (version_id,),
        )
        return _model(LearningCandidateVersion, row["candidate_json"]) if row else None

    def learning_candidate_by_ref(self, candidate_ref: str) -> LearningCandidateVersion | None:
        row = self._fetchone(
            "SELECT candidate_json FROM learning_candidate_version WHERE content_checksum=%s",
            (candidate_ref,),
        )
        return _model(LearningCandidateVersion, row["candidate_json"]) if row else None

    def learning_candidates_for_batch(self, batch_id: str) -> tuple[LearningCandidateVersion, ...]:
        rows = self._fetchall(
            """SELECT candidate.candidate_json FROM learning_candidate_version candidate
                 JOIN training_batch batch
                   ON batch.content_checksum=candidate.training_batch_ref
                WHERE batch.batch_id=%s
                ORDER BY candidate.candidate_version_id""",
            (batch_id,),
        )
        return tuple(_model(LearningCandidateVersion, row["candidate_json"]) for row in rows)

    def record_shadow_comparison(self, rows: tuple[ShadowComparisonRow, ...]) -> None:
        with self._write("learning"):
            for row in rows:
                self._conn.execute(
                    """INSERT INTO shadow_comparison(candidate_ref,cohort_ref,household_ref,
                           delta,rank_churn,tier_migrated,row_json)
                       VALUES(%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (candidate_ref,cohort_ref,household_ref) DO NOTHING""",
                    (
                        row.candidate_ref,
                        row.cohort_ref,
                        row.household_ref,
                        row.delta,
                        row.rank_churn,
                        row.tier_migrated,
                        Jsonb(row.model_dump(mode="json")),
                    ),
                )

    def shadow_comparisons(self, candidate_ref: str) -> tuple[ShadowComparisonRow, ...]:
        rows = self._fetchall(
            """SELECT row_json FROM shadow_comparison WHERE candidate_ref=%s
                ORDER BY cohort_ref,household_ref""",
            (candidate_ref,),
        )
        return tuple(_model(ShadowComparisonRow, row["row_json"]) for row in rows)

    # -- the promotion ledger ------------------------------------------------------------

    def append_model_promotion(
        self, event: ModelPromotionEvent, *, expected_current: str
    ) -> ModelPromotionEvent:
        try:
            with self._write("learning"):
                row = self._fetchone(
                    "SELECT learning_append_promotion(%s,%s) AS document",
                    (Jsonb(event.model_dump(mode="json")), expected_current),
                )
        except Exception as exc:  # noqa: BLE001 - the guard speaks in text, by design
            raise ModelPromotionRefused(str(exc)) from exc
        assert row is not None
        return _model(ModelPromotionEvent, row["document"])

    def model_promotion_events(self) -> tuple[ModelPromotionEvent, ...]:
        rows = self._fetchall("SELECT event_json FROM model_promotion_event ORDER BY sequence")
        return tuple(_model(ModelPromotionEvent, row["event_json"]) for row in rows)

    def active_model_version(self) -> ActiveModelVersion:
        return active_model_version(self.model_promotion_events())


__all__ = ["ExplorationLearningRepo"]
