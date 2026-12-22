"""Phase 8.7 — exploration allocation and the conservative learning loop.

The frozen acceptance names from the parent plan and the subphase spec are here verbatim.
Everything they assert is about a *refusal*: what the allocator will not do to the ranked
section, what training will not do with a bad batch, and what nothing but an attended,
evidenced operator act can do to the production model version.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from mip_learning import promotion as promotion_module
from mip_learning.batches import LabelCandidate, assemble, evaluate_guards
from mip_learning.promotion import FORBIDDEN_CALLER_CONTEXTS, promote, rollback
from mip_learning.shadow import ProductionRow, compare, tier_for
from mip_learning.training import (
    _empirical_rank,
    example_score,
    fit_rank_baseline,
    fit_regularized_linear,
    fit_weights,
    research_contributed_features,
    search_archetypes,
    supported_cluster_ks,
    train_candidates,
)
from pydantic import ValidationError

from mip_contracts.adoption import (
    BatchAssemblyReport,
    CandidateQualification,
    RowExclusionReason,
    adoption_checksum,
    build_batch_assembly_report,
)
from mip_contracts.config import AppConfig
from mip_contracts.digest import DigestInputs, ScoredRecordView
from mip_contracts.domain import ReasonCode, ScoreRow
from mip_contracts.enums import Quadrant, RenderKind, Tier
from mip_contracts.first_party import OriginClass
from mip_contracts.ids import HouseholdId
from mip_contracts.ingest import DateRange
from mip_contracts.learning import (
    PRODUCTION_HEURISTIC_CHECKSUM,
    PRODUCTION_HEURISTIC_PAYLOAD,
    DigestRowLabel,
    ExplorationExclusionReason,
    LearningCandidateKind,
    ModelPayload,
    ModelPromotionRefused,
    TrainingGuard,
    build_learning_candidate,
    build_model_promotion_event,
    build_outcome_batch_spec,
    build_training_batch,
    model_payload_checksum,
)
from mip_contracts.outcomes import BehaviorClass
from mip_contracts.render import RenderDoc
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.testing.conformance import (
    check_exploration_learning_store,
    conformance_batch_spec,
)
from mip_contracts.testing.memory_store import InMemoryStore

NOW = datetime(2026, 3, 1, tzinfo=UTC)
WINDOW_START = datetime(2025, 1, 1, tzinfo=UTC)
WINDOW_END = datetime(2025, 12, 31, tzinfo=UTC)
TOKEN = "5" * 64


# ---------------------------------------------------------------------------------------
# Fixtures: a hand-computed digest, and a hand-computed batch
# ---------------------------------------------------------------------------------------


def _score(
    *,
    strength: float,
    completeness: float,
    exploration_eligible: bool,
    tier: Tier = Tier.B,
    quadrant: Quadrant = Quadrant.strong,
    archetype: bool = False,
) -> ScoreRow:
    codes = [ReasonCode(code="archetype_match", phrase="Resembles a seeded member archetype")]
    return ScoreRow(
        household_id=HouseholdId("hh-placeholder"),
        fit=strength,
        evidence_strength=strength,
        completeness=completeness,
        quadrant=quadrant,
        tier=tier,
        model_version="scorecard-v1",
        exploration_eligible=exploration_eligible,
        reason_codes=codes if archetype else [],
    )


def _view(
    household: str,
    *,
    strength: float,
    completeness: float,
    exploration_eligible: bool = False,
    archetype: bool = False,
) -> ScoredRecordView:
    row = _score(
        strength=strength,
        completeness=completeness,
        exploration_eligible=exploration_eligible,
        archetype=archetype,
    )
    return ScoredRecordView(
        household=HouseholdId(household),
        label=household,
        score=row.model_copy(update={"household_id": HouseholdId(household)}),
    )


def _config(**digest: object) -> AppConfig:
    config = AppConfig()
    return config.model_copy(update={"digest": config.digest.model_copy(update=dict(digest))})


def golden_inputs() -> DigestInputs:
    """Four ranked records and four exploration candidates, hand-computed below.

    Ranked by ``strength × completeness``:
      hh-rank-a  90×0.9 = 81.0
      hh-rank-b  80×0.8 = 64.0
      hh-rank-c  70×0.6 = 42.0
      hh-rank-d  60×0.5 = 30.0

    Exploration candidates, all of them ranking below ``hh-rank-d``: ``hh-explore-1``
    (95×0.3 = 28.5) and ``hh-explore-2`` (40×0.4 = 16.0) are eligible;
    ``hh-explore-archetype`` (50×0.3 = 15.0) carries the archetype reason code; and
    ``hh-explore-thin`` (99×0.05) sits below the 0.2 completeness floor.
    """
    ranked = [
        _view("hh-rank-a", strength=90.0, completeness=0.9),
        _view("hh-rank-b", strength=80.0, completeness=0.8),
        _view("hh-rank-c", strength=70.0, completeness=0.6),
        _view("hh-rank-d", strength=60.0, completeness=0.5),
    ]
    explore = [
        _view("hh-explore-1", strength=95.0, completeness=0.3, exploration_eligible=True),
        _view("hh-explore-2", strength=40.0, completeness=0.4, exploration_eligible=True),
        _view(
            "hh-explore-archetype",
            strength=50.0,
            completeness=0.3,
            exploration_eligible=True,
            archetype=True,
        ),
        _view("hh-explore-thin", strength=99.0, completeness=0.05, exploration_eligible=True),
    ]
    return DigestInputs(
        period=DateRange(start=date(2026, 2, 22), end=date(2026, 3, 1)),
        net_new=ranked + explore,
    )


def _training_store() -> tuple[InMemoryStore, object]:
    store = InMemoryStore()
    spec = conformance_batch_spec()
    store.put_outcome_batch_spec(spec)
    return store, spec


def _candidates(
    labels: list[tuple[str, BehaviorClass, float]],
    *,
    scope: EvidenceScope = EvidenceScope.fixture,
    origin: OriginClass = OriginClass.synthetic,
) -> list[LabelCandidate]:
    from mip_contracts.learning import TrainingFeature

    rows: list[LabelCandidate] = []
    for household, label, capacity in labels:
        rows.append(
            LabelCandidate(
                transition=_transition(household, label, scope=scope, origin=origin),
                appearance=_appearance(household, scope=scope, origin=origin),
                rate_decision=_rate_decision(household, scope=scope, origin=origin),
                features=(
                    TrainingFeature(
                        name="capacity_norm", value=capacity, research_contributed=False
                    ),
                    TrainingFeature(
                        name="liquidity_event",
                        value=1.0 if label is BehaviorClass.converted else 0.0,
                        research_contributed=True,
                    ),
                ),
            )
        )
    return rows


def _flat_candidates(labels: list[tuple[str, BehaviorClass]]) -> list[LabelCandidate]:
    """Candidates whose features carry no signal at all — the unstable-clustering case."""
    from mip_contracts.learning import TrainingFeature

    return [
        LabelCandidate(
            transition=_transition(household, label),
            appearance=_appearance(household),
            rate_decision=_rate_decision(household),
            features=(
                TrainingFeature(name="capacity_norm", value=0.5, research_contributed=False),
                TrainingFeature(name="liquidity_event", value=0.5, research_contributed=True),
            ),
        )
        for household, label in labels
    ]


def _transition(
    household: str,
    label: BehaviorClass,
    *,
    scope: EvidenceScope = EvidenceScope.fixture,
    origin: OriginClass = OriginClass.synthetic,
):
    from mip_contracts.outcomes import BehaviorTransition, OutcomeAttributionState

    stamp = datetime(2025, 6, 1, tzinfo=UTC)
    return BehaviorTransition(
        transition_id=f"transition-{household}",
        source_id="synthetic-crm",
        evidence_scope=scope,
        origin_class=origin,
        subject_node_id=f"subject-{household}",
        assignment_id=f"assignment-{household}",
        product_household_id=HouseholdId(household),
        product_person_id=f"person-{household}",
        canonical_event_id=f"event-{household}",
        canonical_revision_id=f"revision-{household}",
        lead_event_id=f"lead-{household}",
        lead_revision_id=f"lead-revision-{household}",
        source_pipeline_class="converted" if label is BehaviorClass.converted else "declined",
        behavior_class=label,
        source_event_at=stamp,
        observed_at=stamp,
        canonical_revision_effective_at=stamp,
        canonical_revision_observed_at=stamp,
        canonical_revision_applied_at=stamp,
        mapping_version="phase85-fixture-v1",
        mapping_checksum="a" * 64,
        provenance_checksum="b" * 64,
        appearance_id=f"appearance-{household}",
        attribution_state=OutcomeAttributionState.attributed,
        interpreted_at=stamp,
        content_checksum="c" * 64,
    )


def _appearance(
    household: str,
    *,
    lineage: bool = True,
    scope: EvidenceScope = EvidenceScope.fixture,
    origin: OriginClass = OriginClass.synthetic,
    attribution_eligible: bool | None = None,
):
    from mip_contracts.ids import RenderId
    from mip_contracts.outcomes import OutcomeAppearance

    return OutcomeAppearance(
        appearance_id=f"appearance-{household}",
        household_id=HouseholdId(household),
        render_id=RenderId("render-000001"),
        render_checksum="d" * 64,
        section="net_new",
        row_ordinal=0,
        row_checksum="e" * 64,
        delivery_key=f"delivery-{household}",
        rate_decision_id=f"rate-{household}" if lineage else None,
        lead_event_id=f"lead-{household}" if lineage else None,
        lead_revision_id=f"lead-revision-{household}" if lineage else None,
        evidence_scope=scope,
        origin_class=origin,
        attribution_eligible=(scope is EvidenceScope.production)
        if attribution_eligible is None
        else attribution_eligible,
        appeared_at=datetime(2025, 5, 1, tzinfo=UTC),
        content_checksum="f" * 64,
    )


def _rate_decision(
    household: str,
    *,
    scope: EvidenceScope = EvidenceScope.fixture,
    origin: OriginClass = OriginClass.synthetic,
):
    from mip_contracts.outcomes import RateDecision, RateDecisionState

    stamp = datetime(2025, 4, 30, tzinfo=UTC)
    return RateDecision(
        decision_id=f"rate-{household}",
        source_id="synthetic-crm",
        evidence_scope=scope,
        origin_class=origin,
        subject_node_id=f"subject-{household}",
        assignment_id=f"assignment-{household}",
        product_household_id=HouseholdId(household),
        product_person_id=f"person-{household}",
        lead_event_id=f"lead-{household}",
        lead_revision_id=f"lead-revision-{household}",
        policy_version="phase85-fixture-v1",
        policy_checksum="a" * 64,
        provenance_checksum="b" * 64,
        source_effective_at=stamp,
        source_observed_at=stamp,
        canonical_applied_at=stamp,
        safety_checksum="c" * 64,
        state=RateDecisionState.surfaced,
        score_id=f"score-{household}",
        model_version="fixture-score-v1",
        reason_input_checksum="d" * 64,
        decided_at=stamp,
        content_checksum="e" * 64,
    )


# ---------------------------------------------------------------------------------------
# Exploration allocation
# ---------------------------------------------------------------------------------------


def test_digest_allocates_bounded_labelled_exploration_without_strength_only_sorting() -> None:
    from mip_assembler.digest import select

    config = _config(ranked_capacity=5, exploration_share=0.4)
    selected = select(golden_inputs(), config=config)
    plan = selected.exploration_plan
    assert plan is not None

    # Hand-computed: 5 slots, 0.4 share -> floor(2.0) = 2 exploration, 3 ordinary.
    assert (plan.total_slots, plan.exploration_capacity, plan.ordinary_capacity) == (5, 2, 3)
    assert [str(row.household) for row in selected.net_new] == [
        "hh-rank-a",
        "hh-rank-b",
        "hh-rank-c",
    ]

    # hh-explore-1 carries the highest evidence strength in the whole input (95) and a thin
    # picture. Under strength-only sorting it would lead the digest. It does not appear in
    # the ranked section at all.
    assert "hh-explore-1" not in {str(row.household) for row in selected.net_new}
    assert {str(row.household) for row in selected.exploration} == {
        "hh-explore-1",
        "hh-explore-2",
    }

    labels = {(row.section, row.household_ref): row.label for row in plan.row_labels}
    assert labels[("net_new", "hh-rank-a")] is DigestRowLabel.ordinary_ranked
    assert labels[("net_new", "hh-explore-1")] is DigestRowLabel.exploration

    # Exploration eligibility is engine-owned; the retired archetype reason must not
    # silently impose a second assembler-side exclusion.
    assert "hh-explore-archetype" in plan.pool
    excluded = {row.household_ref: row.reason for row in plan.excluded}
    assert excluded["hh-explore-thin"] is ExplorationExclusionReason.below_completeness_floor
    assert excluded["hh-rank-a"] is ExplorationExclusionReason.already_ranked


def test_exploration_contract_rejects_retired_suppression_surface() -> None:
    payload = _view(
        "hh-explore",
        strength=75,
        completeness=0.8,
        exploration_eligible=True,
    ).model_dump()
    payload["suppressed"] = True

    with pytest.raises(ValidationError, match="Extra inputs"):
        ScoredRecordView.model_validate(payload)
    assert "suppressed" not in {reason.value for reason in ExplorationExclusionReason}


def test_exploration_rows_are_labeled_and_ordinary_capacity_stays_bounded() -> None:
    from mip_assembler.digest import EXPLORATION_ROW_SUFFIX, assemble_digest

    config = _config(ranked_capacity=5, exploration_share=0.4)
    inputs = golden_inputs()
    doc = assemble_digest(inputs.period, inputs=inputs, config=config)
    section = next(row for row in doc.sections if row.name == "net_new")

    assert len(section.rows) == 5, "the digest is one fixed length regardless of the share"
    ordinary = [row for row in section.rows if EXPLORATION_ROW_SUFFIX not in row.text]
    exploration = [row for row in section.rows if EXPLORATION_ROW_SUFFIX in row.text]
    assert [row.slot for row in ordinary] == ["hh-rank-a", "hh-rank-b", "hh-rank-c"]
    assert len(exploration) == 2
    # Appended, never interleaved: every exploration row sits after every ranked one.
    assert section.rows[3:] == exploration

    # Raising the share trades ranked slots rather than lengthening the digest. At a 0.8
    # share the ordinary section keeps one row instead of three; the exploration section
    # cannot grow past its eligible pool, and the shortfall is *not* handed back to
    # ranking — the digest gets shorter rather than quietly re-ranked.
    wider = assemble_digest(
        inputs.period, inputs=inputs, config=_config(ranked_capacity=5, exploration_share=0.8)
    )
    wider_section = next(row for row in wider.sections if row.name == "net_new")
    assert [row.slot for row in wider_section.rows] == [
        "hh-rank-a",
        "hh-explore-1",
        "hh-explore-2",
        "hh-explore-archetype",
    ]
    assert sum(1 for row in wider_section.rows if EXPLORATION_ROW_SUFFIX in row.text) == 3


def test_exploration_pool_is_deterministic_and_reruns_reproduce_the_cohort() -> None:
    from mip_assembler.digest import select

    config = _config(ranked_capacity=5, exploration_share=0.2)
    inputs = golden_inputs()
    first = select(inputs, config=config)
    second = select(inputs, config=config)
    assert first.exploration_plan == second.exploration_plan

    # The draw is independent of the order the pool arrived in.
    shuffled = inputs.model_copy(update={"net_new": list(reversed(inputs.net_new))})
    assert select(shuffled, config=config).exploration_plan == first.exploration_plan

    plan = first.exploration_plan
    assert plan is not None
    assert plan.exploration_capacity == 1 and plan.denominator == 3
    assert len(plan.selected) == 1
    assert plan.selected[0].household_ref in set(plan.pool)


def test_exploration_denominator_selection_and_outcome_are_exactly_attributable() -> None:
    from mip_assembler.digest import select

    store = InMemoryStore()
    config = _config(ranked_capacity=5, exploration_share=0.4)
    selected = select(golden_inputs(), config=config)
    plan = selected.exploration_plan
    assert plan is not None

    receipt = store.create_digest_draft(RenderDoc(kind=RenderKind.digest, household=None), plan)
    cohort = store.exploration_cohort_for_render(receipt.render_ref)
    assert cohort is not None

    # The denominator is the population the draw was made from, written at selection time.
    assert cohort.plan.denominator == 3
    assert set(cohort.plan.pool) == {"hh-explore-1", "hh-explore-2", "hh-explore-archetype"}
    assert cohort.plan.model_version == "scorecard-v1"

    from mip_contracts.learning import ExplorationAppearanceLink

    links = tuple(
        ExplorationAppearanceLink(
            cohort_id=cohort.cohort_id,
            household_ref=row.household_ref,
            appearance_ref=f"{receipt.render_ref}:{row.household_ref}",
            linked_at=NOW,
        )
        for row in cohort.plan.selected
    )
    store.record_exploration_appearances(cohort.cohort_id, links)
    recorded = store.exploration_appearances(cohort.cohort_id)
    assert {row.household_ref for row in recorded} == {
        row.household_ref for row in cohort.plan.selected
    }

    # An outcome for a household outside the cohort cannot be attributed to it.
    with pytest.raises(ValueError, match="outside the cohort"):
        store.record_exploration_appearances(
            cohort.cohort_id,
            (links[0].model_copy(update={"household_ref": "hh-rank-a"}),),
        )


# ---------------------------------------------------------------------------------------
# Outcome batches and training guards
# ---------------------------------------------------------------------------------------


def test_retrain_refuses_temporally_invalid_batches() -> None:
    spec = conformance_batch_spec(min_sample_size=4)
    inside_window, report = assemble(
        spec=spec,
        candidates=_candidates(
            [(f"hh-c{index}", BehaviorClass.converted, 0.9) for index in range(2)]
            + [(f"hh-d{index}", BehaviorClass.declined, 0.2) for index in range(2)]
        ),
        now=datetime(2025, 6, 15, tzinfo=UTC),
    )
    from mip_contracts.learning import TrainingExample, TrainingRefusal

    assert isinstance(inside_window, TrainingRefusal)
    assert TrainingGuard.temporal_validity in inside_window.failed_guards
    assert report.refusal_ref == inside_window.content_checksum

    # Direct guard regression: filtering outside-window candidate rows must not weaken
    # the temporal guard against a post-window example supplied by another caller.
    post_window = TrainingExample(
        household_ref="hh-post-window",
        label=BehaviorClass.converted,
        label_time=spec.window_end + timedelta(seconds=1),
        transition_ref="transition-post-window",
        appearance_ref="appearance-post-window",
    )
    guards = evaluate_guards(
        spec=spec, examples=(post_window,), label_gaps=0, source_gaps=0, now=NOW
    )
    assert not next(row for row in guards if row.guard is TrainingGuard.temporal_validity).satisfied


def test_retrain_excludes_and_counts_invalid_rows_without_refusing_the_batch() -> None:
    spec = conformance_batch_spec(min_sample_size=9)
    rows = _candidates(
        [(f"hh-c{index}", BehaviorClass.converted, 0.9) for index in range(5)]
        + [(f"hh-d{index}", BehaviorClass.declined, 0.2) for index in range(5)]
    )
    broken = rows[0]
    rows[0] = LabelCandidate(
        transition=broken.transition,
        appearance=_appearance("valid-but-wrong-household"),
        rate_decision=_rate_decision("valid-but-wrong-household"),
        features=broken.features,
    )
    terminal, report = assemble(spec=spec, candidates=rows, now=NOW)
    from mip_contracts.learning import TrainingBatch

    assert isinstance(terminal, TrainingBatch)
    assert len(terminal.examples) == 9
    assert all(row.satisfied for row in terminal.guards)
    assert report.counts_by_reason[RowExclusionReason.appearance_lineage_incomplete] == 1
    assert report.admitted_count + len(report.excluded) == len(rows)
    assert report.batch_ref == terminal.content_checksum


@pytest.mark.parametrize(
    "fault",
    [
        "appearance_id",
        "household",
        "rate_decision",
        "lead_event",
        "lead_revision",
        "owner",
        "scope_origin",
        "chronology",
    ],
)
def test_batch_requires_the_exact_joined_appearance_rate_and_owner_lineage(fault: str) -> None:
    spec = conformance_batch_spec()
    candidate = _candidates([("hh-broken", BehaviorClass.converted, 0.9)])[0]
    appearance = candidate.appearance
    decision = candidate.rate_decision
    assert appearance is not None and decision is not None
    if fault == "appearance_id":
        appearance = appearance.model_copy(update={"appearance_id": "appearance-other"})
    elif fault == "household":
        appearance = appearance.model_copy(update={"household_id": HouseholdId("hh-other")})
    elif fault == "rate_decision":
        appearance = appearance.model_copy(update={"rate_decision_id": "rate-other"})
    elif fault == "lead_event":
        appearance = appearance.model_copy(update={"lead_event_id": "lead-other"})
    elif fault == "lead_revision":
        decision = decision.model_copy(update={"lead_revision_id": "lead-revision-other"})
    elif fault == "owner":
        decision = decision.model_copy(update={"subject_node_id": "subject-other"})
    elif fault == "scope_origin":
        appearance = _appearance(
            "hh-broken",
            scope=EvidenceScope.production,
            origin=OriginClass.live,
        )
    else:
        appearance = appearance.model_copy(
            update={"appeared_at": candidate.transition.source_event_at + timedelta(days=1)}
        )
    broken = LabelCandidate(
        transition=candidate.transition,
        appearance=appearance,
        rate_decision=decision,
        features=candidate.features,
    )
    sound = _candidates(
        [
            ("hh-good-c", BehaviorClass.converted, 0.9),
            ("hh-good-d", BehaviorClass.declined, 0.2),
        ]
    )
    terminal, report = assemble(spec=spec, candidates=[*sound, broken], now=NOW)
    from mip_contracts.learning import TrainingBatch

    assert isinstance(terminal, TrainingBatch)
    assert report.counts_by_reason[RowExclusionReason.appearance_lineage_incomplete] == 1
    assert "hh-broken" not in {row.household_ref for row in terminal.examples}


def test_real_labels_require_attributable_production_appearance() -> None:
    from mip_contracts.learning import TrainingBatch

    spec = build_outcome_batch_spec(
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        label_classes=(BehaviorClass.converted, BehaviorClass.declined),
        min_sample_size=1,
        min_per_class=1,
        class_balance_min=0.0,
        class_balance_max=1.0,
    )

    def live_candidate(household: str, label: BehaviorClass, *, eligible: bool = True):
        return LabelCandidate(
            transition=_transition(
                household, label, scope=EvidenceScope.production, origin=OriginClass.live
            ),
            appearance=_appearance(
                household,
                scope=EvidenceScope.production,
                origin=OriginClass.live,
                attribution_eligible=eligible,
            ),
            rate_decision=_rate_decision(
                household, scope=EvidenceScope.production, origin=OriginClass.live
            ),
        )

    live_rows = [
        live_candidate("hh-live-c", BehaviorClass.converted),
        live_candidate("hh-live-d", BehaviorClass.declined),
        live_candidate("hh-live-ineligible", BehaviorClass.converted, eligible=False),
    ]
    terminal, report = assemble(
        spec=spec,
        candidates=live_rows,
        now=NOW,
    )
    assert isinstance(terminal, TrainingBatch)
    assert report.qualification is CandidateQualification.qualified
    assert report.counts_by_reason[RowExclusionReason.appearance_lineage_incomplete] == 1
    assert report.admitted_count == 2

    # Qualification is checked again at the persistence boundary against actual outcome
    # rows; a production-looking wrapper around nonexistent lineage is refused.
    store = InMemoryStore()
    store.put_outcome_batch_spec(spec)
    assert store.claim_training_run(_lease(spec)) is not None
    store.complete_training_batch(terminal, TOKEN)
    with pytest.raises(ValueError, match="persisted outcome lineage"):
        store.put_batch_assembly_report(report)

    for row in live_rows[:2]:
        assert row.rate_decision is not None and row.appearance is not None
        store.record_rate_decision(row.rate_decision)
        store.record_outcome_appearance(row.appearance)
        store.record_behavior_transition(row.transition)
    assert store.put_batch_assembly_report(report) == report

    drifted_decision = _rate_decision(
        "hh-live-c", scope=EvidenceScope.production, origin=OriginClass.live
    ).model_copy(update={"decision_id": "rate-hh-live-c-drifted"})
    store.record_rate_decision(drifted_decision)
    mismatched_admitted = list(report.admitted)
    mismatched_admitted[0] = mismatched_admitted[0].model_copy(
        update={"rate_decision_ref": drifted_decision.decision_id}
    )
    drifted = build_batch_assembly_report(
        spec=spec,
        terminal=terminal,
        inputs=report.inputs,
        admitted=tuple(mismatched_admitted),
        excluded=report.excluded,
    )
    with pytest.raises(ValueError, match="lineage invalid"):
        store.put_batch_assembly_report(drifted)


@pytest.mark.parametrize(
    "fault", ["swapped_labels", "household", "label_time", "transition_outside_window"]
)
def test_qualified_store_rejects_terminal_examples_that_rewrite_live_labels(fault: str) -> None:
    from mip_contracts.learning import TrainingBatch

    spec = build_outcome_batch_spec(
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        label_classes=(BehaviorClass.converted, BehaviorClass.declined),
        min_sample_size=1,
        min_per_class=1,
        class_balance_min=0.0,
        class_balance_max=1.0,
    )
    candidates = [
        LabelCandidate(
            transition=_transition(
                household,
                label,
                scope=EvidenceScope.production,
                origin=OriginClass.live,
            ),
            appearance=_appearance(
                household,
                scope=EvidenceScope.production,
                origin=OriginClass.live,
            ),
            rate_decision=_rate_decision(
                household,
                scope=EvidenceScope.production,
                origin=OriginClass.live,
            ),
        )
        for household, label in (
            ("hh-lineage-c", BehaviorClass.converted),
            ("hh-lineage-d", BehaviorClass.declined),
        )
    ]
    terminal, report = assemble(spec=spec, candidates=candidates, now=NOW)
    assert isinstance(terminal, TrainingBatch)
    examples = list(terminal.examples)
    if fault == "swapped_labels":
        examples[0] = examples[0].model_copy(update={"label": examples[1].label})
        examples[1] = examples[1].model_copy(update={"label": terminal.examples[0].label})
    elif fault == "household":
        examples[0] = examples[0].model_copy(update={"household_ref": "hh-forged"})
    elif fault == "label_time":
        examples[0] = examples[0].model_copy(update={"label_time": WINDOW_END})
    else:
        examples[0] = examples[0].model_copy(update={"label_time": WINDOW_END})
    forged = build_training_batch(
        spec_ref=terminal.spec_ref,
        engine_version=terminal.engine_version,
        assembled_at=terminal.assembled_at,
        examples=tuple(examples),
        guards=terminal.guards,
    )
    forged_report = build_batch_assembly_report(
        spec=spec,
        terminal=forged,
        inputs=report.inputs,
        admitted=report.admitted,
        excluded=report.excluded,
    )

    store = InMemoryStore()
    store.put_outcome_batch_spec(spec)
    assert store.claim_training_run(_lease(spec)) is not None
    store.complete_training_batch(forged, TOKEN)
    for index, candidate in enumerate(candidates):
        assert candidate.rate_decision is not None and candidate.appearance is not None
        store.record_rate_decision(candidate.rate_decision)
        store.record_outcome_appearance(candidate.appearance)
        transition = (
            candidate.transition.model_copy(update={"source_event_at": WINDOW_END})
            if fault == "transition_outside_window" and index == 0
            else candidate.transition
        )
        store.record_behavior_transition(transition)
    expected = (
        "lineage invalid" if fault == "transition_outside_window" else "example lineage invalid"
    )
    with pytest.raises(ValueError, match=expected):
        store.put_batch_assembly_report(forged_report)


def test_every_input_candidate_is_either_admitted_or_counted() -> None:
    spec = conformance_batch_spec(min_sample_size=2)
    rows = _candidates(
        [
            ("hh-good-c", BehaviorClass.converted, 0.9),
            ("hh-good-d", BehaviorClass.declined, 0.2),
            ("hh-no-appearance", BehaviorClass.converted, 0.8),
            ("hh-no-label-time", BehaviorClass.converted, 0.8),
            ("hh-no-subject", BehaviorClass.converted, 0.8),
            ("hh-outside", BehaviorClass.converted, 0.8),
            ("hh-class", BehaviorClass.contacted, 0.8),
            ("hh-good-c", BehaviorClass.converted, 0.8),
        ]
    )
    rows[2] = LabelCandidate(transition=rows[2].transition, appearance=None)
    rows[3] = LabelCandidate(
        transition=rows[3].transition,
        appearance=rows[3].appearance,
        rate_decision=rows[3].rate_decision,
        label_time_available=False,
    )
    rows[4] = LabelCandidate(
        transition=rows[4].transition,
        appearance=rows[4].appearance,
        rate_decision=rows[4].rate_decision,
        subject_resolved=False,
    )
    rows[5] = LabelCandidate(
        transition=rows[5].transition.model_copy(
            update={"source_event_at": spec.window_end + timedelta(days=1)}
        ),
        appearance=rows[5].appearance,
        rate_decision=rows[5].rate_decision,
    )
    terminal, report = assemble(spec=spec, candidates=rows, now=NOW)
    from mip_contracts.learning import TrainingBatch

    assert isinstance(terminal, TrainingBatch)
    assert len(report.inputs) == len(rows)
    assert report.admitted_count + sum(report.counts_by_reason.values()) == len(rows)
    assert {row.input_ref for row in report.admitted}.isdisjoint(
        row.input_ref for row in report.excluded
    )
    assert set(report.counts_by_reason) == set(RowExclusionReason)
    assert report.counts_by_reason == {
        RowExclusionReason.no_appearance: 1,
        RowExclusionReason.appearance_lineage_incomplete: 0,
        RowExclusionReason.label_outside_window: 1,
        RowExclusionReason.label_class_not_admitted: 1,
        RowExclusionReason.duplicate_household: 1,
        RowExclusionReason.label_time_missing: 1,
        RowExclusionReason.subject_unresolvable: 1,
    }


def test_an_excluded_row_is_never_relabelled_into_an_admitted_class() -> None:
    spec = conformance_batch_spec()
    rows = _candidates(
        [
            ("hh-good-c", BehaviorClass.converted, 0.9),
            ("hh-good-d", BehaviorClass.declined, 0.2),
            ("hh-gap", BehaviorClass.converted, 0.8),
        ]
    )
    rows[2] = LabelCandidate(transition=rows[2].transition, appearance=None)
    terminal, report = assemble(spec=spec, candidates=rows, now=NOW)
    from mip_contracts.learning import TrainingBatch

    assert isinstance(terminal, TrainingBatch)
    assert {row.household_ref for row in terminal.examples} == {"hh-good-c", "hh-good-d"}
    assert terminal.label_counts() == {"converted": 1, "declined": 1}
    assert report.counts_by_reason[RowExclusionReason.no_appearance] == 1


@pytest.mark.parametrize("origin", [OriginClass.synthetic, OriginClass.recorded_fixture])
def test_three_row_fixture_experiment_assembles_without_a_global_sample_gate(
    origin: OriginClass,
) -> None:
    from mip_contracts.learning import TrainingBatch, build_outcome_batch_spec

    spec = build_outcome_batch_spec(
        evidence_scope=EvidenceScope.fixture,
        origin_class=origin,
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        label_classes=(BehaviorClass.converted, BehaviorClass.declined),
        min_sample_size=1,
        min_per_class=1,
        class_balance_min=0.0,
        class_balance_max=1.0,
    )
    terminal, report = assemble(
        spec=spec,
        candidates=_candidates(
            [
                ("hh-tiny-c1", BehaviorClass.converted, 0.9),
                ("hh-tiny-c2", BehaviorClass.converted, 0.8),
                ("hh-tiny-d", BehaviorClass.declined, 0.2),
            ],
            origin=origin,
        ),
        now=NOW,
    )
    assert isinstance(terminal, TrainingBatch)
    assert report.qualification is CandidateQualification.experimental
    assert len(terminal.examples) == 3

    assert not any("force" in name or "skip" in name for name in dir(assemble))


def test_fixture_batch_cannot_be_wrapped_as_a_qualified_native_candidate() -> None:
    spec = conformance_batch_spec()
    terminal, report = assemble(
        spec=spec,
        candidates=_candidates(
            [
                ("hh-wrapper-c", BehaviorClass.converted, 0.9),
                ("hh-wrapper-d", BehaviorClass.declined, 0.2),
            ]
        ),
        now=NOW,
    )
    from mip_contracts.learning import TrainingBatch

    assert isinstance(terminal, TrainingBatch)
    forged = report.model_dump(mode="json")
    forged["qualification"] = CandidateQualification.qualified.value
    for row in forged["admitted"]:
        row.update(
            evidence_scope=EvidenceScope.production.value,
            origin_class=OriginClass.live.value,
            attribution_eligible=True,
        )
    checksummable = {
        key: value for key, value in forged.items() if key not in {"report_id", "content_checksum"}
    }
    forged["content_checksum"] = adoption_checksum(checksummable)
    forged["report_id"] = f"batch-assembly-report-{forged['content_checksum']}"
    forged_report = BatchAssemblyReport.model_validate(forged)

    store = InMemoryStore()
    store.put_outcome_batch_spec(spec)
    assert store.claim_training_run(_lease(spec)) is not None
    store.complete_training_batch(terminal, TOKEN)
    with pytest.raises(ValueError, match="qualification disagrees"):
        store.put_batch_assembly_report(forged_report)


@pytest.mark.parametrize("guard", list(TrainingGuard))
def test_every_training_refusal_names_every_failed_guard_durably(guard: TrainingGuard) -> None:
    """Mutation coverage: break one guard at a time and require it be named.

    The refusal's ``failed_guards`` is derived from its own evaluations by the contract
    validator, so a refusal that under-reported would not construct.
    """
    store, spec = _training_store()
    healthy = _candidates(
        [(f"hh-c{index}", BehaviorClass.converted, 0.9) for index in range(2)]
        + [(f"hh-d{index}", BehaviorClass.declined, 0.2) for index in range(2)]
    )
    now = NOW
    candidates = list(healthy)
    spec_used = spec

    if guard is TrainingGuard.label_completeness:
        guards = evaluate_guards(spec=spec_used, examples=(), label_gaps=1, source_gaps=0, now=now)
        from mip_contracts.learning import build_training_refusal

        result = build_training_refusal(
            spec_ref=spec_used.content_checksum,
            refused_at=now,
            guards=guards,
            sample_size=0,
        )
    elif guard is TrainingGuard.source_completeness:
        guards = evaluate_guards(spec=spec_used, examples=(), label_gaps=0, source_gaps=1, now=now)
        from mip_contracts.learning import build_training_refusal

        result = build_training_refusal(
            spec_ref=spec_used.content_checksum,
            refused_at=now,
            guards=guards,
            sample_size=0,
        )
    elif guard is TrainingGuard.minimum_sample_size:
        spec_used = conformance_batch_spec(min_sample_size=99)
    elif guard is TrainingGuard.minimum_per_class:
        candidates = _candidates([("hh-c0", BehaviorClass.converted, 0.9)])
    elif guard is TrainingGuard.class_balance:
        candidates = _candidates(
            [(f"hh-c{index}", BehaviorClass.converted, 0.9) for index in range(9)]
            + [("hh-d0", BehaviorClass.declined, 0.2)]
        )
    elif guard is TrainingGuard.temporal_validity:
        now = datetime(2025, 3, 1, tzinfo=UTC)
    if guard not in {TrainingGuard.label_completeness, TrainingGuard.source_completeness}:
        result, _ = assemble(spec=spec_used, candidates=candidates, now=now)
    from mip_contracts.learning import TrainingRefusal

    assert isinstance(result, TrainingRefusal)
    assert guard in result.failed_guards
    assert {row.guard for row in result.guards} == set(TrainingGuard)
    assert all(row.detail for row in result.guards if not row.satisfied)

    # Durable, and a normal terminal state rather than an exception to retry.
    store.put_outcome_batch_spec(spec_used)
    lease = _lease(spec_used)
    claimed = store.claim_training_run(lease)
    assert claimed is not None
    store.record_training_refusal(result, TOKEN)
    assert store.training_refusals(spec_used.content_checksum) == (result,)


def _lease(spec):
    from mip_contracts.learning import TrainingLease

    return TrainingLease(
        spec_ref=spec.content_checksum,
        claim_token=TOKEN,
        owner="test",
        claimed_at=NOW,
        expires_at=NOW + timedelta(seconds=900),
    )


# ---------------------------------------------------------------------------------------
# Candidates, stability, and shadow comparison
# ---------------------------------------------------------------------------------------


def _completed_batch(store: InMemoryStore, spec, rows: list[LabelCandidate]):
    store.claim_training_run(_lease(spec))
    batch, report = assemble(spec=spec, candidates=rows, now=NOW)
    from mip_contracts.learning import TrainingBatch

    assert isinstance(batch, TrainingBatch), getattr(batch, "failed_guards", None)
    store.complete_training_batch(batch, TOKEN)
    store.put_batch_assembly_report(report)
    return batch


def test_unstable_clustering_yields_a_blend_candidate_not_a_forced_archetype() -> None:
    store, spec = _training_store()
    # Sixteen records support k through 5, but contain no feature-space structure. Honest
    # validation must return the blend rather than force the least-bad archetype.
    rows = _flat_candidates(
        [(f"hh-c{index}", BehaviorClass.converted) for index in range(8)]
        + [(f"hh-d{index}", BehaviorClass.declined) for index in range(8)]
    )
    batch = _completed_batch(store, spec, rows)

    search = search_archetypes(batch, seed="unstable-seed")
    assert search.best is None, "structureless data must not produce a stable archetype"

    candidates = train_candidates(batch, seed="unstable-seed", now=NOW)
    kinds = {row.kind for row in candidates}
    assert LearningCandidateKind.scorecard_blend in kinds
    assert LearningCandidateKind.archetype not in kinds
    blend = next(row for row in candidates if row.kind is LearningCandidateKind.scorecard_blend)
    assert blend.payload.blend_weight is not None and blend.payload.blend_weight <= 0.5
    assert blend.promoted is False

    # Research-derived features stay separable in every candidate.
    assert research_contributed_features(batch) == frozenset({"liquidity_event"})
    weights = fit_weights(batch)
    assert set(weights) == {"capacity_norm", "liquidity_event"}


def test_family_inventory_is_proportionate_and_every_omission_is_named() -> None:
    store, spec = _training_store()
    tiny = _completed_batch(
        store,
        spec,
        _candidates(
            [
                (f"hh-tiny-c{index}", BehaviorClass.converted, 0.8 + index / 100)
                for index in range(3)
            ]
            + [
                (f"hh-tiny-d{index}", BehaviorClass.declined, 0.2 + index / 100)
                for index in range(3)
            ]
        ),
    )
    tiny_candidates = train_candidates(tiny, seed="proportionate", now=NOW)
    assert {row.kind for row in tiny_candidates} == {
        LearningCandidateKind.rank_baseline,
        LearningCandidateKind.regularized_linear,
    }
    omitted = {metric.name for metric in tiny_candidates[0].metrics if not metric.supportable}
    assert omitted == {
        LearningCandidateKind.archetype.value,
        LearningCandidateKind.discrete_time_hazard.value,
        LearningCandidateKind.heuristic_weights.value,
        LearningCandidateKind.scorecard_blend.value,
    }
    assert all(
        metric.note
        for candidate in tiny_candidates
        for metric in candidate.metrics
        if not metric.supportable
    )

    large_rows = _candidates(
        [
            (f"hh-large-c{index:02d}", BehaviorClass.converted, 0.7 + index / 200)
            for index in range(30)
        ]
        + [
            (f"hh-large-d{index:02d}", BehaviorClass.declined, 0.05 + index / 200)
            for index in range(30)
        ]
    )
    large = _completed_batch(store, spec, large_rows)
    large_candidates = train_candidates(large, seed="proportionate", now=NOW)
    large_kinds = {row.kind for row in large_candidates}
    assert len(large_kinds) >= 3
    assert {metric.name for metric in large_candidates[0].metrics if not metric.supportable} == {
        row.value for row in set(LearningCandidateKind) - large_kinds
    }
    search = search_archetypes(large, seed="proportionate")
    assert tuple(row.k for row in search.considered) == tuple(range(2, 13))
    assert search_archetypes(large, seed="proportionate", k_range=(5, 2)) == search_archetypes(
        large, seed="proportionate", k_range=(2, 5)
    )
    with pytest.raises(ValueError, match="unique values"):
        search_archetypes(large, seed="proportionate", k_range=(True,))
    assert supported_cluster_ks(15) == (2, 3, 4)
    assert supported_cluster_ks(16) == (2, 3, 4, 5)


def test_hazard_unavailability_names_the_missing_target_and_row_facts() -> None:
    from mip_contracts.prediction import build_prediction_target_spec

    store, spec = _training_store()
    batch = _completed_batch(
        store,
        spec,
        _candidates(
            [(f"hh-hazard-c{index}", BehaviorClass.converted, 0.8) for index in range(3)]
            + [(f"hh-hazard-d{index}", BehaviorClass.declined, 0.2) for index in range(3)]
        ),
    )
    no_target = train_candidates(batch, seed="hazard", now=NOW)
    unavailable = {row.name: row.note for row in no_target[0].metrics if not row.supportable}
    assert "PredictionTargetSpec" in unavailable[LearningCandidateKind.discrete_time_hazard.value]

    target = build_prediction_target_spec(
        spec_version="prediction-target-v1",
        population="discovery",
        objective="useful_top_k_yield",
        primary_metric="useful_top_k_yield",
        horizon_days=365,
        censoring="right_censored_at_horizon",
        top_k=9,
        k_basis="configured_not_observed",
        k_inputs={"ranked_capacity": 10, "exploration_share": 0.1},
        admitted_regimes=("post_private",),
        baselines=("current_source_rule", "discrete_time_hazard"),
        materiality=1.0,
        origin_class="synthetic",
    )
    with_target = train_candidates(batch, seed="hazard", now=NOW, target_spec=target)
    unavailable = {row.name: row.note for row in with_target[0].metrics if not row.supportable}
    hazard_note = unavailable[LearningCandidateKind.discrete_time_hazard.value]
    assert "exposure duration" in hazard_note
    assert "censoring indicator" in hazard_note
    assert "horizon outcome" in hazard_note


def test_fitted_families_are_executable_deterministic_and_keep_research_separable() -> None:
    store, spec = _training_store()
    batch = _completed_batch(
        store,
        spec,
        _candidates(
            [
                (f"hh-fit-c{index}", BehaviorClass.converted, 0.85 + index / 100)
                for index in range(3)
            ]
            + [
                (f"hh-fit-d{index}", BehaviorClass.declined, 0.10 + index / 100)
                for index in range(3)
            ]
        ),
    )
    first = train_candidates(batch, seed="replay", now=NOW)
    second = train_candidates(batch, seed="replay", now=NOW)
    assert tuple(row.content_checksum for row in first) == tuple(
        row.content_checksum for row in second
    )

    positive = batch.examples[0]
    negative = batch.examples[-1]
    for candidate in first:
        parameters = candidate.payload.parameters
        assert parameters is not None
        by_name = {row.name: row for row in parameters.features}
        assert by_name["liquidity_event"].research_contributed is True
        assert by_name["capacity_norm"].research_contributed is False
        assert all(math.isfinite(value) for value in candidate.payload.weights.values())
        assert example_score(candidate.payload, positive) > example_score(
            candidate.payload, negative
        )

    regularized_weights, regularized_parameters = fit_regularized_linear(batch)
    rank_weights, rank_parameters = fit_rank_baseline(batch)
    assert (
        set(regularized_weights)
        == set(rank_weights)
        == {
            "capacity_norm",
            "liquidity_event",
        }
    )
    assert regularized_parameters.features != rank_parameters.features

    regularized = next(row for row in first if row.kind is LearningCandidateKind.regularized_linear)
    rank = next(row for row in first if row.kind is LearningCandidateKind.rank_baseline)
    assert regularized.payload.parameters is not None
    assert rank.payload.parameters is not None
    missing = positive.model_copy(
        update={
            "features": tuple(
                feature for feature in positive.features if feature.name != "liquidity_event"
            )
        }
    )
    regularized_parameter = next(
        row for row in regularized.payload.parameters.features if row.name == "liquidity_event"
    )
    projected = positive.model_copy(
        update={
            "features": tuple(
                feature for feature in positive.features if feature.name != "liquidity_event"
            )
            + (positive.features[-1].model_copy(update={"value": regularized_parameter.center}),)
        }
    )
    assert example_score(regularized.payload, missing) == example_score(
        regularized.payload, projected
    )
    assert 0.0 <= example_score(rank.payload, missing) <= 100.0
    for edge in (-100.0, 100.0):
        edge_example = positive.model_copy(
            update={
                "features": tuple(
                    feature.model_copy(update={"value": edge}) for feature in positive.features
                )
            }
        )
        assert 0.0 <= example_score(rank.payload, edge_example) <= 100.0
    assert example_score(rank.payload, missing.model_copy(update={"features": ()})) == round(
        100.0 * rank.payload.parameters.fallback_score,
        6,
    )


def test_typed_parameters_do_not_reserve_or_collide_with_feature_names() -> None:
    from mip_contracts.learning import TrainingFeature, build_training_batch

    store, spec = _training_store()
    original = _completed_batch(
        store,
        spec,
        _candidates(
            [(f"hh-key-c{index}", BehaviorClass.converted, 0.8 + index / 100) for index in range(3)]
            + [
                (f"hh-key-d{index}", BehaviorClass.declined, 0.2 + index / 100)
                for index in range(3)
            ]
        ),
    )
    examples = tuple(
        example.model_copy(
            update={
                "features": (
                    TrainingFeature(
                        name="__intercept__",
                        value=example.features[0].value,
                        research_contributed=False,
                    ),
                    example.features[1],
                )
            }
        )
        for example in original.examples
    )
    batch = build_training_batch(
        spec_ref=original.spec_ref,
        assembled_at=original.assembled_at,
        examples=examples,
        guards=original.guards,
    )
    candidates = train_candidates(batch, seed="reserved-name", now=NOW)
    assert all("__intercept__" in row.payload.weights for row in candidates)
    assert all(math.isfinite(example_score(row.payload, examples[0])) for row in candidates)


def test_featureless_batch_offers_explicit_fallback_models_without_zero_imputation() -> None:
    from mip_contracts.learning import build_training_batch

    store, spec = _training_store()
    original = _completed_batch(
        store,
        spec,
        _candidates(
            [(f"hh-empty-c{index}", BehaviorClass.converted, 0.8) for index in range(3)]
            + [(f"hh-empty-d{index}", BehaviorClass.declined, 0.2) for index in range(3)]
        ),
    )
    examples = tuple(row.model_copy(update={"features": ()}) for row in original.examples)
    batch = build_training_batch(
        spec_ref=original.spec_ref,
        assembled_at=original.assembled_at,
        examples=examples,
        guards=original.guards,
    )
    candidates = train_candidates(batch, seed="featureless", now=NOW)
    assert {row.kind for row in candidates} == {
        LearningCandidateKind.rank_baseline,
        LearningCandidateKind.regularized_linear,
    }
    for candidate in candidates:
        assert candidate.payload.parameters is not None
        assert candidate.payload.parameters.features == ()
        assert candidate.payload.weights == {}
        assert example_score(candidate.payload, examples[0]) == round(
            candidate.payload.parameters.fallback_score * 100.0,
            6,
        )


def test_fitted_candidate_contract_refuses_ambiguous_or_missing_parameters() -> None:
    store, spec = _training_store()
    batch = _completed_batch(
        store,
        spec,
        _candidates(
            [(f"hh-shape-c{index}", BehaviorClass.converted, 0.8) for index in range(3)]
            + [(f"hh-shape-d{index}", BehaviorClass.declined, 0.2) for index in range(3)]
        ),
    )
    weights, parameters = fit_regularized_linear(batch)
    with pytest.raises(ValidationError, match="matching executable parameters"):
        build_learning_candidate(
            training_batch_ref=batch.content_checksum,
            kind=LearningCandidateKind.regularized_linear,
            payload=ModelPayload(label="missing-parameters", weights=weights),
            created_at=NOW,
        )
    with pytest.raises(ValidationError, match="weights must match"):
        build_learning_candidate(
            training_batch_ref=batch.content_checksum,
            kind=LearningCandidateKind.regularized_linear,
            payload=ModelPayload(
                label="extra-weight",
                weights={**weights, "not-a-parameter": 1.0},
                parameters=parameters,
            ),
            created_at=NOW,
        )
    with pytest.raises(ValidationError, match="cannot carry archetype or blend"):
        ModelPayload(
            label="ambiguous",
            weights=weights,
            blend_weight=0.2,
            parameters=parameters,
        )
    with pytest.raises(ValidationError, match="exposure and censoring"):
        build_learning_candidate(
            training_batch_ref=batch.content_checksum,
            kind=LearningCandidateKind.discrete_time_hazard,
            payload=ModelPayload(label="renamed-hazard", weights=weights),
            created_at=NOW,
        )


def test_fitted_families_reject_non_finite_training_inputs() -> None:
    store, spec = _training_store()
    batch = _completed_batch(
        store,
        spec,
        _candidates(
            [(f"hh-finite-c{index}", BehaviorClass.converted, 0.8) for index in range(3)]
            + [(f"hh-finite-d{index}", BehaviorClass.declined, 0.2) for index in range(3)]
        ),
    )
    poisoned = batch.model_copy(
        update={
            "examples": (
                batch.examples[0].model_copy(
                    update={
                        "features": (
                            batch.examples[0]
                            .features[0]
                            .model_copy(update={"value": float("nan")}),
                            *batch.examples[0].features[1:],
                        )
                    }
                ),
                *batch.examples[1:],
            )
        }
    )
    with pytest.raises(ValueError, match="must be finite"):
        train_candidates(poisoned, seed="finite", now=NOW)
    with pytest.raises(ValueError, match="must be finite"):
        example_score(
            ModelPayload(label="legacy", weights={"capacity_norm": 1.0}), poisoned.examples[0]
        )


def test_historical_payload_json_and_checksum_omit_new_parameters() -> None:
    historical = {
        "label": "historical-weighted-scorecard",
        "weights": {"capacity_norm": 0.75, "liquidity_event": 0.25},
        "tier_thresholds": {},
        "archetype": None,
        "blend_weight": None,
    }
    payload = ModelPayload.model_validate(historical)
    assert payload.model_dump(mode="json") == historical
    assert (
        model_payload_checksum(payload)
        == "689af32c3730948a771e57be53e6b49d84d9c745cc1229927b13e37e6fce6ebd"
    )


@given(
    per_class=st.integers(min_value=2, max_value=3),
    negative_value=st.floats(min_value=0.0, max_value=0.4, allow_nan=False),
    positive_value=st.floats(min_value=0.6, max_value=1.0, allow_nan=False),
)
@settings(max_examples=16, deadline=None)
def test_tiny_fitted_interval_is_too_wide_for_sample_adequacy(
    per_class: int, negative_value: float, positive_value: float
) -> None:
    store, spec = _training_store()
    batch = _completed_batch(
        store,
        spec,
        _candidates(
            [
                (f"hh-wide-c{index}", BehaviorClass.converted, positive_value)
                for index in range(per_class)
            ]
            + [
                (f"hh-wide-d{index}", BehaviorClass.declined, negative_value)
                for index in range(per_class)
            ]
        ),
    )
    for candidate in train_candidates(batch, seed="wide", now=NOW):
        metric = next(row for row in candidate.metrics if row.name == "pairwise_rank_separation")
        assert metric.interval is not None
        assert metric.interval.high - metric.interval.low > 2 * 0.05


def test_empirical_rank_is_bounded_for_edges_ties_and_unseen_midpoints() -> None:
    references = (1.0, 2.0, 2.0, 4.0)
    assert _empirical_rank(0.0, references) == 0.0
    assert _empirical_rank(5.0, references) == 1.0
    assert _empirical_rank(2.0, references) == 0.5
    assert _empirical_rank(3.0, references) == 0.75


def test_shadow_scoring_cannot_write_production_score_rows() -> None:
    store, spec = _training_store()
    rows = _candidates(
        [("hh-c0", BehaviorClass.converted, 0.95), ("hh-c1", BehaviorClass.converted, 0.9)]
        + [("hh-d0", BehaviorClass.declined, 0.1), ("hh-d1", BehaviorClass.declined, 0.15)]
    )
    batch = _completed_batch(store, spec, rows)
    candidate = train_candidates(batch, seed="shadow-seed", now=NOW)[0]
    assert store.put_learning_candidate(candidate) == candidate
    assert store.learning_candidate(candidate.candidate_version_id) == candidate

    live = store.active_model_version()
    production = [
        ProductionRow(
            household_ref=example.household_ref,
            score=example_score(live.payload, example),
            tier=tier_for(example_score(live.payload, example), {}),
            model_version=live.payload.label,
        )
        for example in batch.examples
    ]
    scores = {
        example.household_ref: example_score(candidate.payload, example)
        for example in batch.examples
    }
    shadow = compare(
        candidate=candidate,
        cohort_ref="cohort-shadow",
        production=production,
        candidate_scores=scores,
        candidate_tiers={household: "A" for household in scores},
        now=NOW,
    )
    store.record_shadow_comparison(shadow)
    assert store.shadow_comparisons(candidate.content_checksum) == shadow

    # No score row exists for any of these households, and the shadow module has no verb
    # that could make one.
    for example in batch.examples:
        assert store.scores_for(HouseholdId(example.household_ref)) == []
    import mip_learning.shadow as shadow_module

    assert not any(
        name.startswith("record_score") or name == "ScoreRow" for name in dir(shadow_module)
    )
    assert store.active_model_version().version_checksum == PRODUCTION_HEURISTIC_CHECKSUM


# ---------------------------------------------------------------------------------------
# Promotion and rollback
# ---------------------------------------------------------------------------------------


def _promotable(store: InMemoryStore):
    spec = conformance_batch_spec()
    store.put_outcome_batch_spec(spec)
    rows = _candidates(
        [("hh-c0", BehaviorClass.converted, 0.95), ("hh-c1", BehaviorClass.converted, 0.9)]
        + [("hh-d0", BehaviorClass.declined, 0.1), ("hh-d1", BehaviorClass.declined, 0.15)]
    )
    batch = _completed_batch(store, spec, rows)
    candidate = train_candidates(batch, seed="promote-seed", now=NOW)[0]
    store.put_learning_candidate(candidate)
    return candidate


def test_candidate_model_is_shadow_only_until_explicit_audited_promotion() -> None:
    store = InMemoryStore()
    candidate = _promotable(store)

    # Before the operator act: the production version is the shipped heuristic, and the
    # candidate is structurally unpromoted.
    assert candidate.promoted is False
    live = store.active_model_version()
    assert live.version_checksum == PRODUCTION_HEURISTIC_CHECKSUM
    assert live.promoted_by_event_id is None
    assert store.model_promotion_events() == ()

    event = promote(
        store,
        candidate=candidate,
        backtest_before_ref="backtest-run-before",
        backtest_after_ref="backtest-run-after",
        actor="operator",
        confirmation=f"promote {candidate.candidate_version_id}",
        now=NOW,
    )
    assert store.active_model_version().version_checksum == candidate.payload_checksum
    assert store.active_model_version().promoted_by_event_id == event.event_id

    # The candidate row itself never changed: promotion is an event, not a field flip.
    assert store.learning_candidate(candidate.candidate_version_id).promoted is False


def test_promotion_requires_backtest_evidence_rollback_target_and_audit_append() -> None:
    store = InMemoryStore()
    candidate = _promotable(store)
    confirmation = f"promote {candidate.candidate_version_id}"

    for before, after in (("", "after"), ("before", "")):
        with pytest.raises(ModelPromotionRefused, match="backtest"):
            promote(
                store,
                candidate=candidate,
                backtest_before_ref=before,
                backtest_after_ref=after,
                actor="operator",
                confirmation=confirmation,
                now=NOW,
            )

    with pytest.raises(ModelPromotionRefused, match="confirmation"):
        promote(
            store,
            candidate=candidate,
            backtest_before_ref="before",
            backtest_after_ref="after",
            actor="operator",
            confirmation="yes please",
            now=NOW,
        )

    # The contract refuses the same event shape one layer down, so a caller that bypassed
    # the service could not construct one either.
    with pytest.raises(ValueError, match="both backtest references"):
        build_model_promotion_event(
            sequence=1,
            kind="promotion",
            actor="operator",
            confirmation=confirmation,
            prior_version_checksum=PRODUCTION_HEURISTIC_CHECKSUM,
            new_payload=candidate.payload,
            candidate_ref=candidate.content_checksum,
            caller_context="cli.model.promote",
            recorded_at=NOW,
        )

    assert store.model_promotion_events() == ()

    event = promote(
        store,
        candidate=candidate,
        backtest_before_ref="backtest-run-before",
        backtest_after_ref="backtest-run-after",
        actor="operator",
        confirmation=confirmation,
        now=NOW,
    )
    # The audit append names the actor, both checksums, and the rollback target.
    assert event.actor == "operator"
    assert event.prior_version_checksum == PRODUCTION_HEURISTIC_CHECKSUM
    assert event.new_version_checksum == candidate.payload_checksum
    assert event.backtest_before_ref and event.backtest_after_ref

    # A second promotion against a stale expected-current loses the compare-and-set.
    with pytest.raises(ModelPromotionRefused):
        store.append_model_promotion(event, expected_current=PRODUCTION_HEURISTIC_CHECKSUM)


def test_model_rollback_restores_the_exact_prior_version_and_scores() -> None:
    store = InMemoryStore()
    candidate = _promotable(store)
    before = store.active_model_version()
    before_payload = before.payload

    promote(
        store,
        candidate=candidate,
        backtest_before_ref="backtest-run-before",
        backtest_after_ref="backtest-run-after",
        actor="operator",
        confirmation=f"promote {candidate.candidate_version_id}",
        now=NOW,
    )
    promoted = store.active_model_version()
    assert promoted.version_checksum != before.version_checksum

    latest = store.model_promotion_events()[-1]
    restored_event = rollback(
        store,
        actor="operator",
        confirmation=f"rollback {latest.event_id}",
        now=NOW + timedelta(minutes=5),
    )
    restored = store.active_model_version()

    # Bit-for-bit: the same document, therefore the same checksum, therefore the same
    # scores for the same inputs.
    assert restored.version_checksum == before.version_checksum
    assert restored.payload == before_payload
    assert restored.payload == PRODUCTION_HEURISTIC_PAYLOAD
    assert model_payload_checksum(restored.payload) == PRODUCTION_HEURISTIC_CHECKSUM
    assert restored_event.reverts_event_id == latest.event_id

    example = _completed_example()
    assert example_score(restored.payload, example) == example_score(before_payload, example)
    assert store.model_promotion_events()[-1].kind.value == "rollback"


def _completed_example():
    from mip_contracts.learning import TrainingExample, TrainingFeature

    return TrainingExample(
        household_ref="hh-c0",
        label=BehaviorClass.converted,
        label_time=datetime(2025, 6, 1, tzinfo=UTC),
        transition_ref="transition-hh-c0",
        appearance_ref="appearance-hh-c0",
        features=(TrainingFeature(name="capacity_norm", value=0.9, research_contributed=False),),
    )


def test_no_cadence_path_can_reach_the_promotion_function() -> None:
    store = InMemoryStore()
    candidate = _promotable(store)
    confirmation = f"promote {candidate.candidate_version_id}"

    for context in sorted(FORBIDDEN_CALLER_CONTEXTS):
        with pytest.raises(ModelPromotionRefused, match="attended"):
            promote(
                store,
                candidate=candidate,
                backtest_before_ref="before",
                backtest_after_ref="after",
                actor="cron",
                confirmation=confirmation,
                now=NOW,
                caller_context=context,
            )
    assert store.model_promotion_events() == ()

    # The cadence modules do not import the promotion surface at all.
    from pathlib import Path

    import mip_orchestrator.cadence as cadence
    from mip_orchestrator.cli import cadence as cli_cadence

    for module in (cadence, cli_cadence):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "mip_learning" not in source
        assert "promote" not in source

    # And the contract's own literal refuses a foreign context.
    with pytest.raises(ValueError):
        build_model_promotion_event(
            sequence=1,
            kind="promotion",
            actor="cron",
            confirmation=confirmation,
            prior_version_checksum=PRODUCTION_HEURISTIC_CHECKSUM,
            new_payload=candidate.payload,
            candidate_ref=candidate.content_checksum,
            backtest_before_ref="before",
            backtest_after_ref="after",
            caller_context="cli.nightly",
            recorded_at=NOW,
        )


def test_route_cost_experiments_cannot_alter_model_version_or_promotion_state() -> None:
    """#170 separation, asserted structurally rather than by convention."""
    import ast
    from pathlib import Path

    import mip_learning

    package = Path(mip_learning.__file__).parent
    imported: set[str] = set()
    for path in sorted(package.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module)
                imported.update(f"{node.module}.{alias.name}" for alias in node.names)
            elif isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
    # The only in-repository package the learning loop imports is contracts, and the three
    # contracts modules that carry routing, pricing and call-site configuration are not
    # among them. A route-cost experiment therefore has nothing here to reach.
    mip_imports = {name for name in imported if name.startswith("mip")}
    assert all(name.startswith("mip_contracts") for name in mip_imports), sorted(mip_imports)
    for forbidden in ("mip_contracts.llm", "mip_contracts.research", "mip_contracts.config"):
        assert forbidden not in mip_imports, f"{forbidden} carries route and cost configuration"

    # And nothing in the promotion event can carry a cost result: the model has no field
    # for one, and it forbids extras.
    assert "cost" not in set(promotion_module.__dict__)
    from mip_contracts.learning import ModelPromotionEvent

    assert not any("cost" in name or "price" in name for name in ModelPromotionEvent.model_fields)
    with pytest.raises(ValueError):
        ModelPromotionEvent.model_validate({"measured_cost_usd": 1.0})


# ---------------------------------------------------------------------------------------
# Both stores, one suite
# ---------------------------------------------------------------------------------------


def test_memory_and_postgres_learning_stores_pass_the_same_conformance_suite() -> None:
    """The memory half. ``packages/store`` runs the identical suite against PostgreSQL 16."""
    store = InMemoryStore()
    household = HouseholdId("hh-conformance-explore")
    other = HouseholdId("hh-conformance-ranked")
    for row in (household, other):
        store.create_household(row, label=str(row))
    check_exploration_learning_store(store, household=str(household), other=str(other))


def test_promoted_is_a_literal_not_a_default_an_operator_can_flip() -> None:
    payload = ModelPayload(label="candidate", weights={"capacity_norm": 1.0})
    candidate = build_learning_candidate(
        training_batch_ref="a" * 64,
        kind=LearningCandidateKind.heuristic_weights,
        payload=payload,
        created_at=NOW,
    )
    from mip_contracts.learning import LearningCandidateVersion

    with pytest.raises(ValueError):
        LearningCandidateVersion.model_validate(
            candidate.model_dump(mode="json") | {"promoted": True}
        )
