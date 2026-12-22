"""Shared conformance checks for Phase 8.7 exploration and learning stores.

One suite, two stores. Cohort sealing, lease single-holdership, both durable training
terminal states, shadow isolation and the compare-and-set promotion ledger have to behave
identically in ``InMemoryStore`` and ``PostgresStore``, so this module is the only place
those expectations are written down.

Every value below is fixture-scoped ``synthetic`` origin, which the Phase 8.3 class matrix
pins to non-production use.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from mip_contracts.adoption import (
    AdmittedBatchRow,
    BatchAssemblyReport,
    BatchInput,
    CandidateQualification,
    RowExclusion,
    RowExclusionReason,
    build_batch_assembly_report,
)
from mip_contracts.enums import RenderKind
from mip_contracts.first_party import OriginClass
from mip_contracts.ids import HouseholdId, RenderId
from mip_contracts.learning import (
    PRODUCTION_HEURISTIC_CHECKSUM,
    PRODUCTION_HEURISTIC_PAYLOAD,
    DigestRowLabel,
    DigestRowLabelRow,
    ExplorationAppearanceLink,
    ExplorationExclusion,
    ExplorationExclusionReason,
    ExplorationPlan,
    ExplorationSelection,
    ExplorationSelectionReason,
    GuardEvaluation,
    LearningCandidateKind,
    LearningCandidateVersion,
    LearningStore,
    ModelPayload,
    ModelPromotionKind,
    ModelPromotionRefused,
    OutcomeBatchSpec,
    ShadowComparisonRow,
    TrainingBatch,
    TrainingExample,
    TrainingFeature,
    TrainingGuard,
    TrainingLease,
    build_learning_candidate,
    build_model_promotion_event,
    build_outcome_batch_spec,
    build_training_batch,
    build_training_refusal,
    model_payload_checksum,
)
from mip_contracts.outcomes import (
    BehaviorClass,
    BehaviorTransition,
    OutcomeAppearance,
    OutcomeAttributionState,
    RateDecision,
    RateDecisionState,
)
from mip_contracts.render import RenderDoc
from mip_contracts.source_chassis import EvidenceScope

_WINDOW_START = datetime(2025, 1, 1, tzinfo=UTC)
_WINDOW_END = datetime(2025, 12, 31, tzinfo=UTC)
_TOKEN = "3" * 64
_OTHER_TOKEN = "4" * 64


class ExplorationLearningAssemblyStore(LearningStore, Protocol):
    def put_batch_assembly_report(self, report: BatchAssemblyReport) -> BatchAssemblyReport: ...
    def batch_assembly_report(self, report_id: str) -> BatchAssemblyReport | None: ...
    def batch_assembly_report_for_batch(self, batch_ref: str) -> BatchAssemblyReport | None: ...


def conformance_plan(*, household: str, other: str) -> ExplorationPlan:
    """One selected household out of a two-record pool, on a four-slot digest."""
    return ExplorationPlan(
        period_ref="2025-12-31",
        seed="conformance-seed|2025-12-31",
        model_version="conformance-model-v1",
        exploration_share=0.25,
        total_slots=4,
        ordinary_capacity=3,
        exploration_capacity=1,
        pool=tuple(sorted((household, other))),
        denominator=2,
        excluded=(
            ExplorationExclusion(
                household_ref="hh-conformance-archetype",
                reason=ExplorationExclusionReason.archetype_match,
            ),
        ),
        selected=(
            ExplorationSelection(
                household_ref=household,
                ordinal=0,
                reason=ExplorationSelectionReason.seeded_lottery,
            ),
        ),
        row_labels=(
            DigestRowLabelRow(
                section="net_new",
                ordinal=0,
                household_ref=other,
                label=DigestRowLabel.ordinary_ranked,
            ),
            DigestRowLabelRow(
                section="net_new",
                ordinal=1,
                household_ref=household,
                label=DigestRowLabel.exploration,
            ),
        ),
    )


def conformance_batch_spec(min_sample_size: int = 2):
    return build_outcome_batch_spec(
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        window_start=_WINDOW_START,
        window_end=_WINDOW_END,
        label_classes=(BehaviorClass.converted, BehaviorClass.declined),
        min_sample_size=min_sample_size,
        min_per_class=1,
        class_balance_min=0.2,
        class_balance_max=0.8,
    )


@dataclass(frozen=True)
class LiveBatchFixture:
    spec: OutcomeBatchSpec
    batch: TrainingBatch
    report: BatchAssemblyReport
    lineage: tuple[tuple[BehaviorTransition, OutcomeAppearance, RateDecision], ...]


def live_batch_fixture(*, prefix: str, assembled_at: datetime) -> LiveBatchFixture:
    """Build the smallest exact production/live batch eligible for S7 evaluation."""
    spec = build_outcome_batch_spec(
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        window_start=assembled_at - timedelta(days=30),
        window_end=assembled_at + timedelta(days=1),
        label_classes=(BehaviorClass.converted, BehaviorClass.declined),
        min_sample_size=1,
        min_per_class=1,
        class_balance_min=0.0,
        class_balance_max=1.0,
    )
    lineage: list[tuple[BehaviorTransition, OutcomeAppearance, RateDecision]] = []
    examples: list[TrainingExample] = []
    for ordinal, label in enumerate((BehaviorClass.converted, BehaviorClass.declined)):
        household = f"{prefix}-{ordinal}"
        label_time = assembled_at - timedelta(days=2 - ordinal)
        decision = RateDecision(
            decision_id=f"rate-{household}",
            source_id=f"source-{prefix}",
            evidence_scope=EvidenceScope.production,
            origin_class=OriginClass.live,
            subject_node_id=f"subject-{household}",
            assignment_id=f"assignment-{household}",
            product_household_id=HouseholdId(household),
            product_person_id=f"person-{household}",
            lead_event_id=f"lead-{household}",
            lead_revision_id=f"lead-revision-{household}",
            policy_version=f"mapping-{prefix}",
            policy_checksum="a" * 64,
            provenance_checksum="b" * 64,
            source_effective_at=assembled_at - timedelta(days=5),
            source_observed_at=assembled_at - timedelta(days=5),
            canonical_applied_at=assembled_at - timedelta(days=5),
            safety_checksum="c" * 64,
            state=RateDecisionState.surfaced,
            score_id=f"score-{household}",
            model_version="live-score-v1",
            reason_input_checksum="d" * 64,
            decided_at=assembled_at - timedelta(days=4),
            content_checksum="e" * 64,
        )
        appearance = OutcomeAppearance(
            appearance_id=f"appearance-{household}",
            household_id=HouseholdId(household),
            render_id=RenderId(f"render-{prefix}"),
            render_checksum="f" * 64,
            section="net_new",
            row_ordinal=ordinal,
            row_checksum="1" * 64,
            delivery_key=f"delivery-{household}",
            rate_decision_id=decision.decision_id,
            lead_event_id=decision.lead_event_id,
            lead_revision_id=decision.lead_revision_id,
            evidence_scope=EvidenceScope.production,
            origin_class=OriginClass.live,
            attribution_eligible=True,
            appeared_at=assembled_at - timedelta(days=3),
            content_checksum="2" * 64,
        )
        transition = BehaviorTransition(
            transition_id=f"transition-{household}",
            source_id=decision.source_id,
            evidence_scope=EvidenceScope.production,
            origin_class=OriginClass.live,
            subject_node_id=decision.subject_node_id,
            assignment_id=decision.assignment_id,
            product_household_id=decision.product_household_id,
            product_person_id=decision.product_person_id,
            canonical_event_id=f"event-{household}",
            canonical_revision_id=f"revision-{household}",
            lead_event_id=decision.lead_event_id,
            lead_revision_id=decision.lead_revision_id,
            source_pipeline_class=label.value,
            behavior_class=label,
            source_event_at=label_time,
            observed_at=label_time,
            canonical_revision_effective_at=label_time,
            canonical_revision_observed_at=label_time,
            canonical_revision_applied_at=label_time,
            mapping_version=decision.policy_version,
            mapping_checksum="3" * 64,
            provenance_checksum="4" * 64,
            appearance_id=appearance.appearance_id,
            attribution_state=OutcomeAttributionState.attributed,
            interpreted_at=label_time,
            content_checksum="5" * 64,
        )
        lineage.append((transition, appearance, decision))
        examples.append(
            TrainingExample(
                household_ref=household,
                label=label,
                label_time=label_time,
                transition_ref=transition.transition_id,
                appearance_ref=appearance.appearance_id,
                features=(
                    TrainingFeature(
                        name="intent", value=float(1 - ordinal), research_contributed=False
                    ),
                ),
            )
        )
    batch = build_training_batch(
        spec_ref=spec.content_checksum,
        assembled_at=assembled_at,
        examples=tuple(examples),
        guards=_guards(),
    )
    inputs = tuple(
        BatchInput(input_ref=str(index + 1) * 64, transition_ref=row[0].transition_id)
        for index, row in enumerate(lineage)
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
                rate_decision_ref=decision.decision_id,
                evidence_scope=EvidenceScope.production,
                origin_class=OriginClass.live,
                attribution_eligible=True,
            )
            for index, (transition, appearance, decision) in enumerate(lineage)
        ),
        excluded=(),
    )
    return LiveBatchFixture(spec=spec, batch=batch, report=report, lineage=tuple(lineage))


def _guards(*, satisfied: bool = True) -> tuple[GuardEvaluation, ...]:
    return tuple(
        GuardEvaluation(
            guard=guard,
            satisfied=satisfied,
            observed="2" if satisfied else "0",
            required="2",
            detail="" if satisfied else "the conformance batch was deliberately starved",
        )
        for guard in TrainingGuard
    )


def check_exploration_learning_store(
    store: ExplorationLearningAssemblyStore, *, household: str, other: str
) -> LearningCandidateVersion:
    """Assert one store implements the whole Phase 8.7 seam identically.

    ``household`` and ``other`` must already exist in the store, because a digest draft is
    a real render row.
    """

    # -- exploration: the digest receipt and its cohort commit together -------------------
    plan = conformance_plan(household=household, other=other)
    receipt = store.create_digest_draft(RenderDoc(kind=RenderKind.digest, household=None), plan)
    cohort = receipt.cohort
    assert cohort.plan == plan
    assert cohort.plan.denominator == 2, "the denominator is recorded, not recomputed later"
    assert store.exploration_cohort(cohort.cohort_id) == cohort
    assert store.exploration_cohort_for_render(receipt.render_ref) == cohort
    assert store.exploration_cohort("exploration-cohort-" + "0" * 64) is None

    link = ExplorationAppearanceLink(
        cohort_id=cohort.cohort_id,
        household_ref=household,
        appearance_ref="appearance-conformance-1",
        linked_at=datetime.now(tz=UTC),
    )
    store.record_exploration_appearances(cohort.cohort_id, (link,))
    store.record_exploration_appearances(cohort.cohort_id, (link,))  # idempotent replay
    assert store.exploration_appearances(cohort.cohort_id) == (link,)
    try:
        store.record_exploration_appearances(
            cohort.cohort_id,
            (link.model_copy(update={"household_ref": "hh-conformance-outsider"}),),
        )
    except Exception as exc:  # noqa: BLE001 - both stores refuse, types differ
        assert exc is not None
    else:
        raise AssertionError("an appearance link outside the cohort must be refused")

    # -- outcome batch spec and the training lease ---------------------------------------
    spec = conformance_batch_spec()
    assert store.put_outcome_batch_spec(spec) == spec
    assert store.put_outcome_batch_spec(spec) == spec  # idempotent
    assert store.outcome_batch_spec(spec.batch_spec_id) == spec
    assert store.outcome_batch_spec("outcome-batch-spec-" + "0" * 64) is None

    claimed_at = datetime.now(tz=UTC)
    lease = TrainingLease(
        spec_ref=spec.content_checksum,
        claim_token=_TOKEN,
        owner="conformance",
        claimed_at=claimed_at,
        expires_at=claimed_at + timedelta(seconds=900),
    )
    held = store.claim_training_run(lease)
    assert held is not None and held.attempt == 1
    # A second live claimant on the same spec is refused, not queued.
    assert store.claim_training_run(lease.model_copy(update={"claim_token": _OTHER_TOKEN})) is None

    # -- a refusal is a durable terminal state, and it releases the lease ------------------
    refusal = build_training_refusal(
        spec_ref=spec.content_checksum,
        refused_at=datetime.now(tz=UTC),
        guards=_guards(satisfied=False),
        sample_size=0,
    )
    assert refusal.failed_guards == tuple(sorted(TrainingGuard, key=lambda row: row.value))
    assert store.record_training_refusal(refusal, _TOKEN) == refusal
    assert store.training_refusals(spec.content_checksum) == (refusal,)
    refusal_report = build_batch_assembly_report(
        spec=spec,
        terminal=refusal,
        inputs=(),
        admitted=(),
        excluded=(),
    )
    assert store.put_batch_assembly_report(refusal_report) == refusal_report
    assert store.batch_assembly_report(refusal_report.report_id) == refusal_report

    # -- and so is a completed batch ------------------------------------------------------
    # A terminal state releases the lease outright, so the next attempt starts clean. The
    # attempt counter exists for crash recovery — re-claiming a lease whose holder died —
    # not for counting how many times a spec has been trained.
    reclaimed = store.claim_training_run(lease)
    assert reclaimed is not None and reclaimed.attempt == 1
    batch = build_training_batch(
        spec_ref=spec.content_checksum,
        assembled_at=datetime.now(tz=UTC),
        examples=(
            TrainingExample(
                household_ref=household,
                label=BehaviorClass.converted,
                label_time=datetime(2025, 6, 1, tzinfo=UTC),
                transition_ref="transition-conformance-1",
                appearance_ref="appearance-conformance-1",
                features=(
                    TrainingFeature(name="capacity_norm", value=0.9, research_contributed=False),
                    TrainingFeature(name="liquidity_event", value=1.0, research_contributed=True),
                ),
            ),
            TrainingExample(
                household_ref=other,
                label=BehaviorClass.declined,
                label_time=datetime(2025, 7, 1, tzinfo=UTC),
                transition_ref="transition-conformance-2",
                appearance_ref="appearance-conformance-2",
                features=(
                    TrainingFeature(name="capacity_norm", value=0.2, research_contributed=False),
                ),
            ),
        ),
        guards=_guards(),
    )
    assert store.complete_training_batch(batch, _TOKEN) == batch
    assert store.training_batch(batch.batch_id) == batch
    batch_report = build_batch_assembly_report(
        spec=spec,
        terminal=batch,
        inputs=(
            BatchInput(input_ref="1" * 64, transition_ref="transition-conformance-1"),
            BatchInput(input_ref="2" * 64, transition_ref="transition-conformance-2"),
        ),
        admitted=(
            AdmittedBatchRow(
                input_ref="1" * 64,
                transition_ref="transition-conformance-1",
                appearance_ref="appearance-conformance-1",
                rate_decision_ref="rate-conformance-1",
                evidence_scope=EvidenceScope.fixture,
                origin_class=OriginClass.synthetic,
                attribution_eligible=False,
            ),
            AdmittedBatchRow(
                input_ref="2" * 64,
                transition_ref="transition-conformance-2",
                appearance_ref="appearance-conformance-2",
                rate_decision_ref="rate-conformance-2",
                evidence_scope=EvidenceScope.fixture,
                origin_class=OriginClass.synthetic,
                attribution_eligible=False,
            ),
        ),
        excluded=(),
    )
    assert batch_report.qualification is CandidateQualification.experimental
    assert store.put_batch_assembly_report(batch_report) == batch_report
    assert store.put_batch_assembly_report(batch_report) == batch_report
    assert store.batch_assembly_report(batch_report.report_id) == batch_report
    assert store.batch_assembly_report_for_batch(batch.content_checksum) == batch_report
    assert store.batch_assembly_report("batch-assembly-report-" + "0" * 64) is None
    assert store.batch_assembly_report_for_batch("0" * 64) is None

    conflicting_report = build_batch_assembly_report(
        spec=spec,
        terminal=batch,
        inputs=(
            BatchInput(input_ref="1" * 64, transition_ref="transition-conformance-1"),
            BatchInput(input_ref="2" * 64, transition_ref="transition-conformance-2"),
            BatchInput(input_ref="3" * 64, transition_ref="transition-conformance-excluded"),
        ),
        admitted=batch_report.admitted,
        excluded=(
            RowExclusion(
                input_ref="3" * 64,
                transition_ref="transition-conformance-excluded",
                reason=RowExclusionReason.no_appearance,
                detail="the conformance conflict changes the claimed input population",
            ),
        ),
    )
    try:
        store.put_batch_assembly_report(conflicting_report)
    except Exception as exc:  # noqa: BLE001 - both stores refuse, types differ
        assert exc is not None
    else:
        raise AssertionError("one terminal cannot acquire a different assembly report")
    # Completing without a live claim is a typed failure, not a silent no-op.
    try:
        store.complete_training_batch(batch, _TOKEN)
    except Exception as exc:  # noqa: BLE001 - both stores refuse, types differ
        assert exc is not None
    else:
        raise AssertionError("completing a training run without a live claim must fail")

    # -- candidates are shadow-only -------------------------------------------------------
    payload = ModelPayload(
        label="conformance-candidate",
        weights={"capacity_norm": 0.6, "liquidity_event": 0.4},
        tier_thresholds={"A": 40.0, "B": 30.0, "C": 20.0},
    )
    candidate = build_learning_candidate(
        training_batch_ref=batch.content_checksum,
        kind=LearningCandidateKind.heuristic_weights,
        payload=payload,
        created_at=datetime.now(tz=UTC),
    )
    assert candidate.promoted is False
    assert store.put_learning_candidate(candidate) == candidate
    assert store.put_learning_candidate(candidate) == candidate
    assert store.learning_candidate(candidate.candidate_version_id) == candidate
    assert store.learning_candidates_for_batch(batch.batch_id) == (candidate,)

    shadow = ShadowComparisonRow(
        candidate_ref=candidate.content_checksum,
        cohort_ref=cohort.cohort_id,
        household_ref=household,
        production_version="production-heuristic-v1",
        candidate_version=candidate.candidate_version_id,
        production_score=40.0,
        candidate_score=52.0,
        delta=12.0,
        production_rank=3,
        candidate_rank=1,
        rank_churn=2,
        production_tier="B",
        candidate_tier="A",
        tier_migrated=True,
        computed_at=datetime.now(tz=UTC),
    )
    store.record_shadow_comparison((shadow,))
    store.record_shadow_comparison((shadow,))  # idempotent replay
    assert store.shadow_comparisons(candidate.content_checksum) == (shadow,)
    # The shadow row changed no production score: the household's score history is
    # untouched by anything above.
    assert all(
        row.model_version != candidate.candidate_version_id for row in store.scores_for(household)
    )  # type: ignore[attr-defined]

    # -- promotion, compare-and-set, and rollback -----------------------------------------
    live = store.active_model_version()
    assert live.version_checksum == PRODUCTION_HEURISTIC_CHECKSUM
    assert live.payload == PRODUCTION_HEURISTIC_PAYLOAD
    assert live.promoted_by_event_id is None

    promotion = build_model_promotion_event(
        sequence=1,
        kind=ModelPromotionKind.promotion,
        actor="conformance-operator",
        confirmation="promote conformance-candidate",
        prior_version_checksum=PRODUCTION_HEURISTIC_CHECKSUM,
        new_payload=payload,
        candidate_ref=candidate.content_checksum,
        backtest_before_ref="backtest-run-before",
        backtest_after_ref="backtest-run-after",
        shadow_ref=cohort.cohort_id,
        caller_context="cli.model.promote",
        recorded_at=datetime.now(tz=UTC),
    )
    appended = store.append_model_promotion(
        promotion, expected_current=PRODUCTION_HEURISTIC_CHECKSUM
    )
    assert appended == promotion
    assert store.active_model_version().version_checksum == model_payload_checksum(payload)

    # The loser of a concurrent promotion is refused with the actual current version named.
    try:
        store.append_model_promotion(promotion, expected_current=PRODUCTION_HEURISTIC_CHECKSUM)
    except (ModelPromotionRefused, Exception) as exc:  # noqa: BLE001 - types differ
        assert exc is not None
    else:
        raise AssertionError("a stale expected-current must lose the compare-and-set")

    rollback = build_model_promotion_event(
        sequence=2,
        kind=ModelPromotionKind.rollback,
        actor="conformance-operator",
        confirmation="rollback to production-heuristic-v1",
        prior_version_checksum=model_payload_checksum(payload),
        new_payload=PRODUCTION_HEURISTIC_PAYLOAD,
        reverts_event_id=promotion.event_id,
        caller_context="cli.model.rollback",
        recorded_at=datetime.now(tz=UTC),
    )
    store.append_model_promotion(rollback, expected_current=model_payload_checksum(payload))
    restored = store.active_model_version()
    assert restored.version_checksum == PRODUCTION_HEURISTIC_CHECKSUM
    assert restored.payload == PRODUCTION_HEURISTIC_PAYLOAD, "rollback restores the exact document"
    assert store.model_promotion_events() == (promotion, rollback)
    return candidate


__all__ = [
    "check_exploration_learning_store",
    "conformance_batch_spec",
    "conformance_plan",
    "live_batch_fixture",
]
