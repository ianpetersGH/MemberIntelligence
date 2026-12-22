"""Coverage panel — contract, pure projection, ordering, and math (Issue #71 Slice 1)."""

from __future__ import annotations

import math
from datetime import UTC, datetime

from mip_assembler import (
    FAMILY_ORDER,
    DossierInputs,
    build_coverage_panel,
    build_dossier,
)
from mip_contracts.domain import ScoreRow
from mip_contracts.enums import (
    Quadrant,
    SlotState,
    Tier,
)
from mip_contracts.render import RenderDoc
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing.golden import HH_JORDAN
from mip_contracts.testing.memory_store import InMemoryStore
from mip_scoring import ScoringEngine

NOW = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)


def test_coverage_panel_contains_each_active_applicable_slot_once_in_inventory_order(
    confirmed_store: InMemoryStore,
) -> None:
    """Frozen test #1: Every active applicable slot appears exactly once in canonical family & inventory order."""
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    inputs = DossierInputs(
        snapshot=snapshot,
        generated_at=NOW,
    )
    panel = build_coverage_panel(inputs)

    # Applicable slots on snapshot
    applicable_slots = [s for s in snapshot.slots if s.applicable]
    assert len(panel.segments) == len(applicable_slots)

    # Every slot appears exactly once
    segment_slots = [seg.slot for seg in panel.segments]
    assert len(segment_slots) == len(set(segment_slots))
    assert set(segment_slots) == {s.slot_name for s in applicable_slots}

    # Verify family ordering conforms strictly to FAMILY_ORDER
    inventory_order = {spec.slot_name: idx for idx, spec in enumerate(DEFAULT_SLOT_INVENTORY)}
    current_family_idx = 0
    prev_inventory_idx = -1

    for seg in panel.segments:
        family_idx = FAMILY_ORDER.index(seg.family)
        assert family_idx >= current_family_idx
        if family_idx > current_family_idx:
            current_family_idx = family_idx
            prev_inventory_idx = -1

        slot_inv_idx = inventory_order[seg.slot]
        assert slot_inv_idx > prev_inventory_idx
        prev_inventory_idx = slot_inv_idx

    # Verify doc carries picture_completeness section immediately after header
    doc = build_dossier(inputs)
    assert doc.sections[0].name == "header"
    assert doc.sections[1].name == "picture_completeness"
    assert doc.sections[1].coverage is not None
    assert doc.sections[1].coverage == panel


def test_coverage_panel_weighted_total_matches_attached_score_completeness(
    confirmed_store: InMemoryStore,
) -> None:
    """Frozen test #2: Value-weighted completeness calculated from the panel matches ScoreRow.completeness."""
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    scoring = ScoringEngine()
    score = scoring.score_household(snapshot)

    inputs = DossierInputs(
        snapshot=snapshot,
        score=score,
        generated_at=NOW,
    )
    panel = build_coverage_panel(inputs)

    resolved_states = {SlotState.CONFIRMED, SlotState.CONTRADICTED, SlotState.ABSENT}
    denom = sum(seg.value_weight for seg in panel.segments)
    num = sum(seg.value_weight for seg in panel.segments if seg.state in resolved_states)
    panel_completeness = num / denom if denom > 0 else 0.0

    assert math.isclose(panel_completeness, score.completeness, abs_tol=1e-5)


def test_non_applicable_and_research_excluded_slots_do_not_enter_the_denominator(
    confirmed_store: InMemoryStore,
) -> None:
    """Frozen test #4: slot.applicable=False and include_research=False excluded slots are absent from panel."""
    snapshot = confirmed_store.snapshot(HH_JORDAN)

    # Mark one slot non-applicable
    modified_slots = []
    for s in snapshot.slots:
        if s.slot_name == "pass_or_ticket_tier":
            modified_slots.append(
                s.model_copy(update={"applicable": False, "state": SlotState.UNKNOWN})
            )
        else:
            modified_slots.append(s)

    snapshot_with_na = snapshot.model_copy(update={"slots": modified_slots})

    # Test full research score
    score_full = ScoreRow(
        household_id=HH_JORDAN,
        fit=50.0,
        evidence_strength=50.0,
        completeness=0.4,
        quadrant=Quadrant.strong,
        tier=Tier.A,
        model_version="test",
        include_research=True,
    )
    inputs_full = DossierInputs(
        snapshot=snapshot_with_na,
        score=score_full,
        generated_at=NOW,
    )
    panel_full = build_coverage_panel(inputs_full)
    assert "pass_or_ticket_tier" not in [s.slot for s in panel_full.segments]

    # Test research-excluded variant score (include_research=False)
    score_no_res = ScoreRow(
        household_id=HH_JORDAN,
        fit=50.0,
        evidence_strength=50.0,
        completeness=0.3,
        quadrant=Quadrant.strong,
        tier=Tier.B,
        model_version="test",
        include_research=False,
    )
    inputs_no_res = DossierInputs(
        snapshot=snapshot_with_na,
        score=score_no_res,
        generated_at=NOW,
    )
    panel_no_res = build_coverage_panel(inputs_no_res)
    assert panel_no_res.include_research is False

    # Check that research-contributed slots do not enter panel_no_res
    research_slots = {s.slot_name for s in snapshot.slots if s.research_contributed}
    panel_slots = {s.slot for s in panel_no_res.segments}
    assert not (panel_slots & research_slots)
    assert "pass_or_ticket_tier" not in panel_slots


def test_legacy_render_docs_without_coverage_remain_readable() -> None:
    """Frozen test #9: Historical RenderDoc JSON without coverage field deserializes cleanly."""
    legacy_json = {
        "kind": "dossier",
        "household": "hh-jordan-vale",
        "title": "Jordan Vale Household — B · E 42/100 · C 27% · promising_thin",
        "sections": [
            {
                "name": "header",
                "rows": [],
                "sentences": [
                    {
                        "text": "Surfaced by: Manually seeded by operator",
                        "kind": "boilerplate",
                        "slot_refs": [],
                    }
                ],
                "sources": [],
            },
            {
                "name": "evidence:capacity",
                "rows": [
                    {
                        "slot": "capacity_band",
                        "state_glyph": "✓",
                        "text": "CONFIRMED · Public capacity band",
                        "source_url": "https://example.com/sec",
                        "source_date": "2026-03-01",
                        "provenance": "research",
                    }
                ],
                "sentences": [],
                "sources": ["https://example.com/sec"],
            },
        ],
    }

    doc = RenderDoc.model_validate(legacy_json)
    assert doc.sections[0].coverage is None
    assert doc.sections[1].coverage is None
    assert doc.sections[0].name == "header"
    assert doc.sections[1].name == "evidence:capacity"
