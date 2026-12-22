"""Coverage panel gate assertions (Issue #71 Slice 3)."""

from __future__ import annotations

from datetime import UTC, datetime

from mip_assembler import DossierInputs, build_dossier, check_grounding
from mip_contracts.domain import NewFact
from mip_contracts.enums import (
    IdentityStatus,
    ResolvedBy,
    SentenceKind,
    SignalFamily,
    SlotState,
    SourceKind,
)
from mip_contracts.render import (
    CoveragePanel,
    GroundedSentence,
    RenderDoc,
    RenderSection,
    SlotRef,
)
from mip_contracts.testing.golden import CONFIRMED_RUN, HH_JORDAN, HH_PRIVATE, NOT_FOUND_RUN
from mip_contracts.testing.memory_store import InMemoryStore
from mip_gates.assertions import RenderContext, assert_render_sentence_values_match
from mip_scoring import ScoringEngine

NOW = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)


def _make_confirmed_store() -> InMemoryStore:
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
        HH_JORDAN,
        "second_home_owner",
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )
    store.persist(CONFIRMED_RUN.record)
    store.apply_research_outcome(CONFIRMED_RUN.record)
    return store


def _make_not_found_store() -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(HH_PRIVATE, "Private Family")
    store.persist(NOT_FOUND_RUN.record)
    store.apply_research_outcome(NOT_FOUND_RUN.record)
    return store


def test_unknown_segments_remain_gaps_and_never_become_evidence() -> None:
    """Frozen test #5: UNKNOWN coverage segments remain gaps and never count as evidence or ground prose."""
    store = _make_not_found_store()
    snapshot = store.snapshot(HH_PRIVATE)
    inputs = DossierInputs(snapshot=snapshot, generated_at=NOW)
    doc = build_dossier(inputs)

    # 1. Check that coverage panel contains UNKNOWN segments
    coverage_section = next(s for s in doc.sections if s.name == "picture_completeness")
    assert coverage_section.coverage is not None
    assert any(seg.state is SlotState.UNKNOWN for seg in coverage_section.coverage.segments)

    # 2. check_grounding passes for the legitimate unresearched/not-found document
    reasons = check_grounding(doc, snapshot)
    assert reasons == []

    # 3. Fabricate a prose claim that attempts to cite an UNKNOWN slot
    bad_sentence = GroundedSentence(
        text="Private family has confirmed executive roles in town.",
        kind=SentenceKind.claim,
        slot_refs=[SlotRef(household=HH_PRIVATE, slot="exec_or_founder_role")],
    )
    bad_doc = doc.model_copy(
        update={
            "sections": [
                *doc.sections,
                RenderSection(name="short_version", sentences=[bad_sentence]),
            ]
        }
    )
    # Grounding check must catch that the cited slot is UNKNOWN
    bad_reasons = check_grounding(bad_doc, snapshot)
    assert any(r.code == "sentence_ungrounded" for r in bad_reasons)


def test_render_gate_rejects_coverage_state_family_or_weight_drift() -> None:
    """Frozen test #6: Gate rejects state, family, weight, or slot inventory drift with sentence_value_mismatch."""
    store = _make_confirmed_store()
    snapshot = store.snapshot(HH_JORDAN)
    score = ScoringEngine().score_household(snapshot)
    inputs = DossierInputs(snapshot=snapshot, score=score, generated_at=NOW)
    doc = build_dossier(inputs)

    context = RenderContext(
        slots=snapshot.slots,
        facts=snapshot.facts,
        identity_status=IdentityStatus.CONFIRMED,
        score=score,
    )

    # 0. Clean doc passes
    assert assert_render_sentence_values_match(doc, context=context) is None

    # Helper to create doc with modified coverage panel
    def doc_with_panel(panel: CoveragePanel) -> RenderDoc:
        new_sections = []
        for s in doc.sections:
            if s.name == "picture_completeness":
                new_sections.append(s.model_copy(update={"coverage": panel}))
            else:
                new_sections.append(s)
        return doc.model_copy(update={"sections": new_sections})

    clean_panel = next(
        s.coverage for s in doc.sections if s.name == "picture_completeness" and s.coverage
    )

    # 1. State drift: change a CONFIRMED segment to UNKNOWN
    tampered_segs_state = [
        seg.model_copy(update={"state": SlotState.UNKNOWN})
        if seg.slot == "second_home_owner"
        else seg
        for seg in clean_panel.segments
    ]
    tampered_doc_state = doc_with_panel(
        clean_panel.model_copy(update={"segments": tampered_segs_state})
    )
    reason = assert_render_sentence_values_match(tampered_doc_state, context=context)
    assert reason is not None
    assert reason.code == "sentence_value_mismatch"

    # 2. Family drift: change family to life_stage
    tampered_segs_family = [
        seg.model_copy(update={"family": SignalFamily.life_stage})
        if seg.slot == "second_home_owner"
        else seg
        for seg in clean_panel.segments
    ]
    tampered_doc_family = doc_with_panel(
        clean_panel.model_copy(update={"segments": tampered_segs_family})
    )
    reason = assert_render_sentence_values_match(tampered_doc_family, context=context)
    assert reason is not None
    assert reason.code == "sentence_value_mismatch"

    # 3. Weight drift: change weight
    tampered_segs_weight = [
        seg.model_copy(update={"value_weight": 99.0}) if seg.slot == "second_home_owner" else seg
        for seg in clean_panel.segments
    ]
    tampered_doc_weight = doc_with_panel(
        clean_panel.model_copy(update={"segments": tampered_segs_weight})
    )
    reason = assert_render_sentence_values_match(tampered_doc_weight, context=context)
    assert reason is not None
    assert reason.code == "sentence_value_mismatch"

    # 4. Inventory drift: missing a slot
    tampered_segs_missing = [seg for seg in clean_panel.segments if seg.slot != "second_home_owner"]
    tampered_doc_missing = doc_with_panel(
        clean_panel.model_copy(update={"segments": tampered_segs_missing})
    )
    reason = assert_render_sentence_values_match(tampered_doc_missing, context=context)
    assert reason is not None
    assert reason.code == "sentence_value_mismatch"

    # 5. Variant drift: include_research flag mismatched
    tampered_doc_variant = doc_with_panel(
        clean_panel.model_copy(update={"include_research": False})
    )
    reason = assert_render_sentence_values_match(tampered_doc_variant, context=context)
    assert reason is not None
    assert reason.code == "sentence_value_mismatch"
