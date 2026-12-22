"""The gate re-derives the coverage panel instead of restating its rules (Issue #71 review).

Review found the gate and the assembler computing *nearly* the same function: the gate had
no applicability predicates and no suppression seam, so it would have rejected legitimate
renders on one and passed a leaked finding on the other. Both now call
``mip_contracts.coverage``, which is why these tests assert acceptance as hard as rejection.
"""

from __future__ import annotations

from datetime import UTC, datetime

from mip_assembler import DossierInputs, build_dossier
from mip_contracts.domain import NewFact
from mip_contracts.enums import ResolvedBy, SlotState, SourceKind
from mip_contracts.slots import (
    DEFAULT_SLOT_INVENTORY,
    ApplicabilityPredicate,
    PredicateKind,
    SlotSpec,
)
from mip_contracts.testing.golden import CONFIRMED_RUN, HH_JORDAN, HH_PRIVATE, NOT_FOUND_RUN
from mip_contracts.testing.memory_store import InMemoryStore
from mip_gates.assertions import RenderContext, assert_render_sentence_values_match
from mip_scoring import ScoringEngine

NOW = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)

#: One slot moved off ALWAYS, gated on an attribute no golden household carries.
PREDICATE_INVENTORY: tuple[SlotSpec, ...] = tuple(
    spec.model_copy(
        update={
            "applicability": ApplicabilityPredicate(
                kind=PredicateKind.attribute_true, attribute="owns_second_home"
            )
        }
    )
    if spec.slot_name == "second_home_owner"
    else spec
    for spec in DEFAULT_SLOT_INVENTORY
)


def _confirmed_store() -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(HH_JORDAN, "Jordan Vale Household")
    fact_id = store.append(
        NewFact(
            household_id=HH_JORDAN,
            category="operator_seed",
            body={"slot": "second_home_owner", "state": "CONFIRMED"},
            source_kind=SourceKind.operator_seed,
            source_date=NOW.date(),
            confidence=0.7,
            created_by="operator",
        )
    )
    store.resolve(
        HH_JORDAN, "second_home_owner", SlotState.CONFIRMED, fact_id, ResolvedBy.deterministic
    )
    store.persist(CONFIRMED_RUN.record)
    store.apply_research_outcome(CONFIRMED_RUN.record)
    return store


def _suppressed_store() -> InMemoryStore:
    """A NOT_FOUND run with a stale slot still resolved from one of its facts."""
    store = InMemoryStore()
    store.create_household(HH_PRIVATE, "Private Family")
    store.persist(NOT_FOUND_RUN.record)
    store.apply_research_outcome(NOT_FOUND_RUN.record)
    fact_id = store.append(
        NewFact(
            household_id=HH_PRIVATE,
            category="career",
            body={"slot": "exec_or_founder_role", "claim": "Chief executive of Vale Holdings"},
            source_kind=SourceKind.person_research,
            source_url="https://example.invalid/vale",
            source_date=NOW.date(),
            confidence=0.8,
            created_by="research",
            research_run_id=NOT_FOUND_RUN.record.run_id,
        )
    )
    store.resolve(
        HH_PRIVATE, "exec_or_founder_role", SlotState.CONFIRMED, fact_id, ResolvedBy.research
    )
    return store


# --------------------------------------------------------------------------------------
# Finding 5 — applicability predicates
# --------------------------------------------------------------------------------------


def test_a_predicate_excluded_slot_is_excluded_by_the_gate_exactly_as_by_the_panel() -> None:
    store = _confirmed_store()
    snapshot = store.snapshot(HH_JORDAN)
    score = ScoringEngine(inventory=PREDICATE_INVENTORY).score_household(snapshot)
    doc = build_dossier(
        DossierInputs(
            snapshot=snapshot, score=score, inventory=PREDICATE_INVENTORY, generated_at=NOW
        )
    )
    panel = next(s.coverage for s in doc.sections if s.coverage is not None)
    assert "second_home_owner" not in {seg.slot for seg in panel.segments}

    context = RenderContext(
        slots=snapshot.slots,
        facts=snapshot.facts,
        score=score,
        snapshot=snapshot,
        inventory=PREDICATE_INVENTORY,
    )
    # The honest render passes. Without the predicate the gate's expected set would carry
    # ``second_home_owner`` and this would reject on inventory drift.
    assert assert_render_sentence_values_match(doc, context=context) is None


def test_a_panel_that_readmits_a_predicate_excluded_slot_is_rejected() -> None:
    store = _confirmed_store()
    snapshot = store.snapshot(HH_JORDAN)
    score = ScoringEngine(inventory=PREDICATE_INVENTORY).score_household(snapshot)
    doc = build_dossier(
        DossierInputs(
            snapshot=snapshot, score=score, inventory=PREDICATE_INVENTORY, generated_at=NOW
        )
    )
    honest = build_dossier(DossierInputs(snapshot=snapshot, score=score, generated_at=NOW))
    leaking_panel = next(s.coverage for s in honest.sections if s.coverage is not None)
    assert "second_home_owner" in {seg.slot for seg in leaking_panel.segments}

    tampered = doc.model_copy(
        update={
            "sections": [
                s.model_copy(update={"coverage": leaking_panel})
                if s.name == "picture_completeness"
                else s
                for s in doc.sections
            ]
        }
    )
    reason = assert_render_sentence_values_match(
        tampered,
        context=RenderContext(
            slots=snapshot.slots,
            facts=snapshot.facts,
            score=score,
            snapshot=snapshot,
            inventory=PREDICATE_INVENTORY,
        ),
    )
    assert reason is not None
    assert reason.code == "sentence_value_mismatch"


# --------------------------------------------------------------------------------------
# Finding 4 — the suppression seam
# --------------------------------------------------------------------------------------


def test_the_gate_accepts_a_panel_that_withholds_the_suppressed_runs_slot() -> None:
    store = _suppressed_store()
    snapshot = store.snapshot(HH_PRIVATE)
    inputs = DossierInputs(snapshot=snapshot, runs=[NOT_FOUND_RUN.record], generated_at=NOW)
    doc = build_dossier(inputs)
    panel = next(s.coverage for s in doc.sections if s.coverage is not None)
    assert "exec_or_founder_role" not in {seg.slot for seg in panel.segments}

    context = RenderContext(
        slots=snapshot.slots,
        facts=snapshot.facts,
        snapshot=snapshot,
        suppressed_research_run_id=NOT_FOUND_RUN.record.run_id,
    )
    assert assert_render_sentence_values_match(doc, context=context) is None


def test_the_gate_rejects_a_panel_that_reinstates_the_suppressed_runs_slot() -> None:
    store = _suppressed_store()
    snapshot = store.snapshot(HH_PRIVATE)
    doc = build_dossier(
        DossierInputs(snapshot=snapshot, runs=[NOT_FOUND_RUN.record], generated_at=NOW)
    )
    # A document assembled as if nothing were suppressed: the leak this seam exists to stop.
    leaking = build_dossier(DossierInputs(snapshot=snapshot, generated_at=NOW))
    leaking_panel = next(s.coverage for s in leaking.sections if s.coverage is not None)
    assert "exec_or_founder_role" in {seg.slot for seg in leaking_panel.segments}

    tampered = doc.model_copy(
        update={
            "sections": [
                s.model_copy(update={"coverage": leaking_panel})
                if s.name == "picture_completeness"
                else s
                for s in doc.sections
            ]
        }
    )
    reason = assert_render_sentence_values_match(
        tampered,
        context=RenderContext(
            slots=snapshot.slots,
            facts=snapshot.facts,
            snapshot=snapshot,
            suppressed_research_run_id=NOT_FOUND_RUN.record.run_id,
        ),
    )
    assert reason is not None
    assert reason.code == "sentence_value_mismatch"
    assert "exec_or_founder_role" in reason.detail


def test_the_completeness_invariant_is_asserted_on_the_unsuppressed_set() -> None:
    """Suppression is a render-time withholding ``scoring`` knows nothing about. Comparing
    the withheld panel's own percentage to ``ScoreRow.completeness`` would reject a correct
    document for doing the right thing, so the invariant is computed on the set the score
    was computed from — at full strength, and still rejecting a drifted score."""
    store = _suppressed_store()
    snapshot = store.snapshot(HH_PRIVATE)
    score = ScoringEngine().score_household(snapshot)
    doc = build_dossier(
        DossierInputs(snapshot=snapshot, score=score, runs=[NOT_FOUND_RUN.record], generated_at=NOW)
    )
    panel = next(s.coverage for s in doc.sections if s.coverage is not None)
    panel_own_fraction = sum(
        seg.value_weight for seg in panel.segments if seg.state is not SlotState.UNKNOWN
    ) / sum(seg.value_weight for seg in panel.segments)
    assert panel_own_fraction != score.completeness  # the two genuinely differ here

    context = RenderContext(
        slots=snapshot.slots,
        facts=snapshot.facts,
        score=score,
        snapshot=snapshot,
        suppressed_research_run_id=NOT_FOUND_RUN.record.run_id,
    )
    assert assert_render_sentence_values_match(doc, context=context) is None

    drifted = score.model_copy(update={"completeness": score.completeness + 0.25})
    reason = assert_render_sentence_values_match(
        doc,
        context=RenderContext(
            slots=snapshot.slots,
            facts=snapshot.facts,
            score=drifted,
            snapshot=snapshot,
            suppressed_research_run_id=NOT_FOUND_RUN.record.run_id,
        ),
    )
    assert reason is not None
    assert reason.code == "sentence_value_mismatch"
    assert "completeness" in reason.detail


# --------------------------------------------------------------------------------------
# Finding 7 — panel.scored must match whether the context got a score
# --------------------------------------------------------------------------------------


def test_the_gate_rejects_a_panel_claiming_a_score_variant_it_does_not_have() -> None:
    store = _confirmed_store()
    snapshot = store.snapshot(HH_JORDAN)
    doc = build_dossier(DossierInputs(snapshot=snapshot, generated_at=NOW))
    panel = next(s.coverage for s in doc.sections if s.coverage is not None)
    assert panel.scored is False

    context = RenderContext(slots=snapshot.slots, facts=snapshot.facts, snapshot=snapshot)
    assert assert_render_sentence_values_match(doc, context=context) is None

    tampered = doc.model_copy(
        update={
            "sections": [
                s.model_copy(update={"coverage": panel.model_copy(update={"scored": True})})
                if s.name == "picture_completeness"
                else s
                for s in doc.sections
            ]
        }
    )
    reason = assert_render_sentence_values_match(tampered, context=context)
    assert reason is not None
    assert reason.code == "sentence_value_mismatch"
    assert "scored" in reason.detail
