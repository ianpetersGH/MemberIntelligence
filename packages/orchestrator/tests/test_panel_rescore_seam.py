"""Issue #398 seam test: post-panel re-scoring eliminates coverage-panel completeness drift."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from mip_contracts.coverage import coverage_slots, weighted_completeness
from mip_contracts.domain import NewFact
from mip_contracts.enums import (
    FootprintVerdict,
    IdentityStatus,
    Quadrant,
    ResolvedBy,
    SlotState,
    SourceKind,
)
from mip_contracts.ids import HouseholdId, PersonId, RunId
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import GOLDEN_RESEARCH_RUNS, GOLDEN_SNAPSHOTS, InMemoryStore
from mip_gates.assertions import RenderContext, check_render
from mip_orchestrator.bridges import latest_score, make_result_sink, render_dossier
from mip_scoring.stages import score as score_stage

HH = HouseholdId("hh-panel-seam-test")
PERSON = PersonId("person-alex")
NOW = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)


def _seed_household(store: InMemoryStore) -> None:
    base = GOLDEN_SNAPSHOTS["fresh_seed"]
    snapshot = base.model_copy(
        update={
            "household_id": HH,
            "label": "Nikos Papadakis Household",
            "people": [
                base.people[0].model_copy(
                    update={
                        "household_id": HH,
                        "person_id": PERSON,
                        "full_name": "Nikos Papadakis",
                    }
                )
            ],
            "slots": [row.model_copy(update={"household_id": HH}) for row in base.slots],
            "facts": [],
            "entry": None,
        }
    )
    store.seed_from_snapshot(snapshot)

    # Initial deterministic facts across families giving promising_thin (high evidence, low completeness)
    for slot in [
        "capacity_band",
        "exec_or_founder_role",
        "pass_or_ticket_tier",
        "member_social_tie",
    ]:
        fid = store.append(
            NewFact(
                household_id=HH,
                person_id=PERSON,
                category=slot,
                body={"value": "tier_1"},
                source_kind=SourceKind.club_export,
                source_url="https://club.example.com/export",
                source_date=NOW.date(),
                confidence=1.0,
                created_by="test:seed",
            )
        )
        store.resolve(HH, slot, SlotState.CONFIRMED, fid, ResolvedBy.deterministic)


def _simulate_research_panel_resolution(store: InMemoryStore) -> None:
    """Simulate what research_panel does: records a passed run and resolves additional slots."""
    run_record = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={
            "run_id": RunId("run-panel-1"),
            "household_id": HH,
            "person_id": None,
            "profile_id": None,
            "identity_status": IdentityStatus.CONFIRMED,
            "footprint_verdict": FootprintVerdict.substantial,
        }
    )
    store.persist(run_record)
    store.apply_research_outcome(run_record)

    # Panel resolves additional slots: second_home_owner, regional_property_tie, philanthropic_capacity
    new_slots = ["second_home_owner", "regional_property_tie", "philanthropic_capacity"]
    for slot_name in new_slots:
        fid = store.append(
            NewFact(
                household_id=HH,
                person_id=PERSON,
                category=slot_name,
                body={"value": "panel resolved value"},
                source_kind=SourceKind.llm_research,
                source_url=f"https://research.example.com/{slot_name}",
                source_date=NOW.date(),
                research_run_id=run_record.run_id,
                confidence=0.95,
                created_by="test:panel",
            )
        )
        store.resolve(HH, slot_name, SlotState.CONFIRMED, fid, ResolvedBy.research)


def test_panel_fired_household_delivers_with_score_final(tmp_path: Path) -> None:
    """Seam test: ladder with score -> research_panel -> score_final -> dossier delivers."""
    store = InMemoryStore()
    _seed_household(store)

    # 1. First score rung (pre-panel)
    ctx1 = StageContext(
        record=store.snapshot(HH),
        stage="score",
        config=StageConfig(name="score"),
    )
    res1 = score_stage(ctx1)
    make_result_sink(store)(HH, "score", res1)

    initial_score = latest_score(store, HH)
    assert initial_score is not None
    assert initial_score.quadrant is Quadrant.promising_thin

    # 2. Research panel runs and resolves new slots
    _simulate_research_panel_resolution(store)

    # 3. score_final rung recomputes score from post-panel snapshot
    ctx_final = StageContext(
        record=store.snapshot(HH),
        stage="score_final",
        config=StageConfig(name="score_final"),
    )
    res_final = score_stage(ctx_final)
    make_result_sink(store)(HH, "score_final", res_final)

    final_score = latest_score(store, HH)
    assert final_score is not None
    assert final_score.completeness > initial_score.completeness

    # 4. Dossier renders and delivers
    snapshot = store.snapshot(HH)
    outcome = render_dossier(
        HH,
        snapshot,
        store=store,
        out_dir=tmp_path / "out",
    )

    assert outcome.passed is True, f"Render rejected: {outcome.reasons}"
    assert outcome.states == ("draft", "review_pending", "review_passed", "delivered")
    assert outcome.path is not None
    assert Path(outcome.path).is_file()

    # Assert rendered title completeness matches coverage panel weighted completeness
    unsuppressed = coverage_slots(snapshot.slots, include_research=True)
    expected_completeness = weighted_completeness(unsuppressed)
    assert pytest.approx(final_score.completeness, abs=1e-4) == expected_completeness


def test_panel_fired_household_rejected_without_score_final(tmp_path: Path) -> None:
    """Reachability counter-test: without score_final, sentence_value_mismatch rejects the render."""
    store = InMemoryStore()
    _seed_household(store)

    # 1. First score rung (pre-panel)
    ctx1 = StageContext(
        record=store.snapshot(HH),
        stage="score",
        config=StageConfig(name="score"),
    )
    res1 = score_stage(ctx1)
    make_result_sink(store)(HH, "score", res1)

    initial_score = latest_score(store, HH)
    assert initial_score is not None

    # 2. Research panel runs and resolves new slots (score_final is NOT run)
    _simulate_research_panel_resolution(store)

    snapshot = store.snapshot(HH)
    # The store still has the pre-panel score as its latest_score
    stale_score = latest_score(store, HH)
    assert stale_score.completeness == initial_score.completeness

    # 3. Dossier render fails the gate check
    outcome = render_dossier(
        HH,
        snapshot,
        store=store,
        out_dir=tmp_path / "out",
    )

    assert outcome.passed is False
    assert outcome.states == ("draft", "review_pending", "draft")
    assert "sentence_value_mismatch" in outcome.reasons

    # Check direct gate assertion reason string prefix
    render_doc = store.renders[outcome.render_id][0]
    gate_context = RenderContext(
        slots=snapshot.slots,
        facts=snapshot.facts,
        identity_status=IdentityStatus.CONFIRMED,
        score=stale_score,
        snapshot=snapshot,
    )
    reasons = check_render(render_doc, context=gate_context)
    mismatch_reasons = [r for r in reasons if r.code == "sentence_value_mismatch"]
    assert len(mismatch_reasons) > 0
    assert any(
        r.detail.startswith("coverage panel weighted completeness") for r in mismatch_reasons
    ), (
        f"Expected prefix 'coverage panel weighted completeness', got: {[r.detail for r in mismatch_reasons]}"
    )
