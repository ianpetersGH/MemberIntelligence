"""In-memory Phase 8.7 exploration and learning repository.

Every rule the PostgreSQL migration enforces with a constraint, trigger, or guarded
function exists here as a typed pre-check, so both stores answer to one conformance suite:
the digest draft and its cohort commit together or not at all, training leases are
single-holder, refusals and batches are both durable terminal states, shadow rows cannot
reach ``score``, and the promotion ledger is append-only compare-and-set.
"""

from __future__ import annotations

from datetime import UTC, datetime
from threading import RLock
from typing import TYPE_CHECKING

from mip_contracts.adoption import (
    AcceptanceOutcome,
    BatchAssemblyReport,
    CandidateQualification,
    CandidateSubjectKind,
    batch_example_lineage_error,
    batch_lineage_error,
    verify_batch_assembly_report,
    verify_scoring_candidate_qualification,
)
from mip_contracts.learning import (
    ActiveModelVersion,
    DigestSelectionReceipt,
    ExplorationAppearanceLink,
    ExplorationCohort,
    ExplorationPlan,
    LearningCandidateVersion,
    ModelPromotionEvent,
    ModelPromotionKind,
    ModelPromotionRefused,
    OutcomeBatchSpec,
    ShadowComparisonRow,
    TrainingBatch,
    TrainingLease,
    TrainingRefusal,
    active_model_version,
    build_exploration_cohort,
)
from mip_contracts.render import RenderDoc

if TYPE_CHECKING:
    from ._base import _InMemoryBase
else:
    _InMemoryBase = object


class ExplorationLearningRepo(_InMemoryBase):
    def _learning_state(self) -> None:
        if hasattr(self, "_exploration_cohorts"):
            return
        self._exploration_cohorts: dict[str, ExplorationCohort] = {}
        self._exploration_by_render: dict[str, str] = {}
        self._exploration_links: dict[str, list[ExplorationAppearanceLink]] = {}
        self._outcome_batch_specs: dict[str, OutcomeBatchSpec] = {}
        self._training_leases: dict[str, TrainingLease] = {}
        self._training_batches: dict[str, TrainingBatch] = {}
        self._training_refusals: dict[str, list[TrainingRefusal]] = {}
        self._batch_assembly_reports: dict[str, BatchAssemblyReport] = {}
        self._learning_candidates: dict[str, LearningCandidateVersion] = {}
        self._shadow_rows: dict[str, list[ShadowComparisonRow]] = {}
        self._promotion_events: list[ModelPromotionEvent] = []
        self._learning_lock = RLock()

    # -- exploration --------------------------------------------------------------------

    def create_digest_draft(
        self, doc: RenderDoc, plan: ExplorationPlan, *, actor: str = "assembler"
    ) -> DigestSelectionReceipt:
        self._learning_state()
        with self._learning_lock:
            # One unit of work: if sealing the cohort fails, the draft goes with it.
            with self.transaction():
                render_id = self.create_draft(doc, actor=actor)
                cohort = build_exploration_cohort(
                    render_ref=str(render_id),
                    plan=plan,
                    sealed_at=datetime.now(tz=UTC),
                )
                if str(render_id) in self._exploration_by_render:
                    raise ValueError("a digest render already carries an exploration cohort")
                self._exploration_cohorts[cohort.cohort_id] = cohort
                self._exploration_by_render[str(render_id)] = cohort.cohort_id
            return DigestSelectionReceipt(render_ref=str(render_id), cohort=cohort)

    def exploration_cohort(self, cohort_id: str) -> ExplorationCohort | None:
        self._learning_state()
        return self._exploration_cohorts.get(cohort_id)

    def exploration_cohort_for_render(self, render_ref: str) -> ExplorationCohort | None:
        self._learning_state()
        cohort_id = self._exploration_by_render.get(render_ref)
        return self._exploration_cohorts.get(cohort_id) if cohort_id else None

    def record_exploration_appearances(
        self, cohort_id: str, links: tuple[ExplorationAppearanceLink, ...]
    ) -> None:
        self._learning_state()
        with self._learning_lock:
            cohort = self._exploration_cohorts.get(cohort_id)
            if cohort is None:
                raise ValueError("appearance links require a sealed exploration cohort")
            selected = {row.household_ref for row in cohort.plan.selected}
            stored = self._exploration_links.setdefault(cohort_id, [])
            known = {(row.household_ref, row.appearance_ref) for row in stored}
            for link in links:
                if link.cohort_id != cohort_id:
                    raise ValueError("appearance link names another cohort")
                if link.household_ref not in selected:
                    raise ValueError("appearance link names a household outside the cohort")
                if (link.household_ref, link.appearance_ref) in known:
                    continue
                stored.append(link)
                known.add((link.household_ref, link.appearance_ref))

    def exploration_appearances(self, cohort_id: str) -> tuple[ExplorationAppearanceLink, ...]:
        self._learning_state()
        return tuple(
            sorted(
                self._exploration_links.get(cohort_id, []),
                key=lambda row: (row.household_ref, row.appearance_ref),
            )
        )

    # -- outcome batches, training, candidates, shadow -----------------------------------

    def put_outcome_batch_spec(self, spec: OutcomeBatchSpec) -> OutcomeBatchSpec:
        self._learning_state()
        with self._learning_lock:
            old = self._outcome_batch_specs.get(spec.batch_spec_id)
            if old is not None and old != spec:
                raise ValueError("outcome batch specifications are immutable")
            self._outcome_batch_specs[spec.batch_spec_id] = spec
            return spec

    def outcome_batch_spec(self, batch_spec_id: str) -> OutcomeBatchSpec | None:
        self._learning_state()
        return self._outcome_batch_specs.get(batch_spec_id)

    def claim_training_run(self, lease: TrainingLease) -> TrainingLease | None:
        self._learning_state()
        with self._learning_lock:
            if not any(
                spec.content_checksum == lease.spec_ref
                for spec in self._outcome_batch_specs.values()
            ):
                raise ValueError("a training run requires a persisted outcome batch spec")
            held = self._training_leases.get(lease.spec_ref)
            now = datetime.now(tz=UTC)
            if held is not None and held.expires_at > now and held.claim_token != lease.claim_token:
                return None
            claimed = lease.model_copy(
                update={"attempt": (held.attempt + 1) if held is not None else 1}
            )
            self._training_leases[lease.spec_ref] = claimed
            return claimed

    def _release_lease(self, spec_ref: str, claim_token: str) -> None:
        held = self._training_leases.get(spec_ref)
        if held is None or held.claim_token != claim_token:
            raise ValueError("training completion has no live matching claim")
        del self._training_leases[spec_ref]

    def complete_training_batch(self, batch: TrainingBatch, claim_token: str) -> TrainingBatch:
        self._learning_state()
        with self._learning_lock:
            self._release_lease(batch.spec_ref, claim_token)
            old = self._training_batches.get(batch.batch_id)
            if old is not None and old != batch:
                raise ValueError("training batch checksum collision")
            self._training_batches[batch.batch_id] = batch
            return batch

    def record_training_refusal(
        self, refusal: TrainingRefusal, claim_token: str
    ) -> TrainingRefusal:
        self._learning_state()
        with self._learning_lock:
            self._release_lease(refusal.spec_ref, claim_token)
            stored = self._training_refusals.setdefault(refusal.spec_ref, [])
            if all(row.refusal_id != refusal.refusal_id for row in stored):
                stored.append(refusal)
            return refusal

    def training_batch(self, batch_id: str) -> TrainingBatch | None:
        self._learning_state()
        return self._training_batches.get(batch_id)

    def training_batch_by_ref(self, batch_ref: str) -> TrainingBatch | None:
        self._learning_state()
        return next(
            (row for row in self._training_batches.values() if row.content_checksum == batch_ref),
            None,
        )

    def training_refusals(self, spec_ref: str) -> tuple[TrainingRefusal, ...]:
        self._learning_state()
        return tuple(
            sorted(self._training_refusals.get(spec_ref, []), key=lambda row: row.refusal_id)
        )

    def put_batch_assembly_report(self, report: BatchAssemblyReport) -> BatchAssemblyReport:
        self._learning_state()
        with self._learning_lock:
            spec = next(
                (
                    row
                    for row in self._outcome_batch_specs.values()
                    if row.content_checksum == report.spec_ref
                ),
                None,
            )
            terminal: TrainingBatch | TrainingRefusal | None = None
            if report.batch_ref is not None:
                terminal = next(
                    (
                        row
                        for row in self._training_batches.values()
                        if row.content_checksum == report.batch_ref
                    ),
                    None,
                )
            elif report.refusal_ref is not None:
                terminal = next(
                    (
                        row
                        for rows in self._training_refusals.values()
                        for row in rows
                        if row.content_checksum == report.refusal_ref
                    ),
                    None,
                )
            if spec is None or terminal is None:
                raise ValueError("batch assembly report requires its persisted spec and terminal")
            verified = verify_batch_assembly_report(report, spec=spec, terminal=terminal)
            if verified.qualification is CandidateQualification.qualified:
                self._phase85_state()
                transitions = self._behavior_transition_rows
                appearances = self._outcome_appearances
                decisions = self._rate_decisions
                examples = terminal.examples if isinstance(terminal, TrainingBatch) else ()
                admitted_households: set[str] = set()
                for index, admitted in enumerate(verified.admitted):
                    transition = transitions.get(admitted.transition_ref)
                    appearance = appearances.get(admitted.appearance_ref)
                    decision = decisions.get(admitted.rate_decision_ref)
                    if transition is None or appearance is None or decision is None:
                        raise ValueError(
                            "qualified assembly report requires persisted outcome lineage"
                        )
                    defect = batch_lineage_error(
                        spec=spec,
                        transition=transition,
                        appearance=appearance,
                        rate_decision=decision,
                    )
                    if defect is not None:
                        raise ValueError(f"qualified assembly report lineage invalid: {defect}")
                    household = str(transition.product_household_id)
                    if household in admitted_households:
                        raise ValueError(
                            "qualified assembly report admits a household more than once"
                        )
                    admitted_households.add(household)
                    if index < len(examples):
                        defect = batch_example_lineage_error(
                            example=examples[index], transition=transition
                        )
                        if defect is not None:
                            raise ValueError(
                                f"qualified assembly report example lineage invalid: {defect}"
                            )
            existing_for_terminal = next(
                (
                    row
                    for row in self._batch_assembly_reports.values()
                    if row.batch_ref == report.batch_ref and row.refusal_ref == report.refusal_ref
                ),
                None,
            )
            if existing_for_terminal is not None and existing_for_terminal != verified:
                raise ValueError("a training terminal has one immutable assembly report")
            old = self._batch_assembly_reports.get(report.report_id)
            if old is not None and old != verified:
                raise ValueError("batch assembly report checksum collision")
            self._batch_assembly_reports[report.report_id] = verified
            return verified

    def batch_assembly_report(self, report_id: str) -> BatchAssemblyReport | None:
        self._learning_state()
        return self._batch_assembly_reports.get(report_id)

    def batch_assembly_report_for_batch(self, batch_ref: str) -> BatchAssemblyReport | None:
        self._learning_state()
        rows = [row for row in self._batch_assembly_reports.values() if row.batch_ref == batch_ref]
        if len(rows) > 1:
            raise ValueError("a training batch has ambiguous assembly reports")
        return rows[0] if rows else None

    def put_learning_candidate(
        self, candidate: LearningCandidateVersion
    ) -> LearningCandidateVersion:
        self._learning_state()
        with self._learning_lock:
            if not any(
                batch.content_checksum == candidate.training_batch_ref
                for batch in self._training_batches.values()
            ):
                raise ValueError("a candidate requires a completed training batch")
            old = self._learning_candidates.get(candidate.candidate_version_id)
            if old is not None and old != candidate:
                raise ValueError("learning candidate checksum collision")
            self._learning_candidates[candidate.candidate_version_id] = candidate
            return candidate

    def learning_candidate(self, version_id: str) -> LearningCandidateVersion | None:
        self._learning_state()
        return self._learning_candidates.get(version_id)

    def learning_candidate_by_ref(self, candidate_ref: str) -> LearningCandidateVersion | None:
        self._learning_state()
        return next(
            (
                row
                for row in self._learning_candidates.values()
                if row.content_checksum == candidate_ref
            ),
            None,
        )

    def learning_candidates_for_batch(self, batch_id: str) -> tuple[LearningCandidateVersion, ...]:
        self._learning_state()
        batch = self._training_batches.get(batch_id)
        if batch is None:
            return ()
        return tuple(
            sorted(
                (
                    row
                    for row in self._learning_candidates.values()
                    if row.training_batch_ref == batch.content_checksum
                ),
                key=lambda row: row.candidate_version_id,
            )
        )

    def record_shadow_comparison(self, rows: tuple[ShadowComparisonRow, ...]) -> None:
        self._learning_state()
        with self._learning_lock:
            for row in rows:
                if not any(
                    candidate.content_checksum == row.candidate_ref
                    for candidate in self._learning_candidates.values()
                ):
                    raise ValueError("a shadow comparison requires a persisted candidate")
                stored = self._shadow_rows.setdefault(row.candidate_ref, [])
                if all(
                    (old.cohort_ref, old.household_ref) != (row.cohort_ref, row.household_ref)
                    for old in stored
                ):
                    stored.append(row)

    def shadow_comparisons(self, candidate_ref: str) -> tuple[ShadowComparisonRow, ...]:
        self._learning_state()
        return tuple(
            sorted(
                self._shadow_rows.get(candidate_ref, []),
                key=lambda row: (row.cohort_ref, row.household_ref),
            )
        )

    # -- the promotion ledger ------------------------------------------------------------

    def append_model_promotion(
        self, event: ModelPromotionEvent, *, expected_current: str
    ) -> ModelPromotionEvent:
        self._learning_state()
        self._adoption_state()
        with self._learning_lock:
            current = active_model_version(tuple(self._promotion_events))
            if current.version_checksum != expected_current:
                raise ModelPromotionRefused(
                    "the production model version moved: current is "
                    f"{current.version_checksum}, not {expected_current}"
                )
            if event.prior_version_checksum != current.version_checksum:
                raise ModelPromotionRefused(
                    "a promotion event's rollback target must be the live version"
                )
            if event.sequence != len(self._promotion_events) + 1:
                raise ModelPromotionRefused("promotion sequence numbers are dense and ordered")
            automatic = event.caller_context.startswith("service.adoption.")
            if automatic:
                decision_ref = event.confirmation.removeprefix("decision:")
                if event.confirmation != f"decision:{decision_ref}" or len(decision_ref) != 64:
                    raise ModelPromotionRefused("automatic promotion requires a decision reference")
                decision = next(
                    (
                        row
                        for row in self._adoption_decisions.values()
                        if row.content_checksum == decision_ref
                    ),
                    None,
                )
                if decision is None or decision.outcome is not AcceptanceOutcome.promote:
                    raise ModelPromotionRefused(
                        "automatic promotion requires a persisted promote decision"
                    )
            if event.kind is ModelPromotionKind.promotion:
                native = next(
                    (
                        row
                        for row in self._learning_candidates.values()
                        if row.content_checksum == event.candidate_ref
                    ),
                    None,
                )
                if native is None:
                    raise ModelPromotionRefused("promotion requires a persisted candidate")
                if automatic:
                    candidate = next(
                        (
                            row
                            for row in self._adoption_candidates.values()
                            if row.content_checksum == decision.candidate_ref
                        ),
                        None,
                    )
                    if (
                        candidate is None
                        or candidate.subject_kind is not CandidateSubjectKind.scoring_model
                        or candidate.payload_ref != native.content_checksum
                        or native.payload_checksum != event.new_version_checksum
                        or native.payload != event.new_payload
                    ):
                        raise ModelPromotionRefused(
                            "automatic promotion candidate does not match its decision"
                        )
                    report = self.batch_assembly_report_for_batch(native.training_batch_ref)
                    try:
                        verify_scoring_candidate_qualification(
                            candidate, native=native, report=report
                        )
                    except ValueError as exc:
                        raise ModelPromotionRefused(str(exc)) from exc
            else:
                reverted = next(
                    (
                        row
                        for row in self._promotion_events
                        if row.event_id == event.reverts_event_id
                    ),
                    None,
                )
                if reverted is None:
                    raise ModelPromotionRefused("a rollback names a recorded promotion event")
                if automatic and (
                    not self._promotion_events
                    or self._promotion_events[-1].event_id != event.reverts_event_id
                    or self._promotion_events[-1].confirmation != event.confirmation
                    or self._promotion_events[-1].new_version_checksum
                    != event.prior_version_checksum
                    or self._promotion_events[-1].prior_version_checksum
                    != event.new_version_checksum
                ):
                    raise ModelPromotionRefused(
                        "automatic rollback must revert the exact live affected decision"
                    )
            self._promotion_events.append(event)
            return event

    def model_promotion_events(self) -> tuple[ModelPromotionEvent, ...]:
        self._learning_state()
        return tuple(sorted(self._promotion_events, key=lambda row: row.sequence))

    def active_model_version(self) -> ActiveModelVersion:
        self._learning_state()
        return active_model_version(self.model_promotion_events())


__all__ = ["ExplorationLearningRepo"]
