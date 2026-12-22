"""Adversarial packet selection, note qualification and projection boundaries."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_render_review import context, dossier, evidence_line, resolved_slot

from mip_contracts.assessment import (
    AssessmentDimension,
    Attribution,
    AvailabilityState,
    DimensionMeasurement,
    MeasurementKind,
)
from mip_contracts.enums import IdentityStatus, SentenceKind, SlotState
from mip_contracts.factual_projection import project_fallback
from mip_contracts.ids import RenderId
from mip_contracts.notes import (
    AttributedNote,
    NoteContext,
    NoteLifecycle,
    NoteMeasurementCandidate,
    build_note_measurement_receipt,
)
from mip_contracts.render import GroundedSentence, RenderSection, SlotRef
from mip_gates.fallback import build_factual_fallback


def stamped(**kwargs):
    return dossier(**kwargs).model_copy(update={"render_id": RenderId("render-fixture")})


def test_the_projection_carries_no_generated_sentence():
    doc = stamped(
        sentences=[
            GroundedSentence(
                kind=SentenceKind.claim,
                text="Likely to join soon",
                slot_refs=[SlotRef(household=dossier().household, slot="capacity_band")],
            )
        ]
    )
    doc.sections.append(
        RenderSection(
            name="short_version",
            rows=[evidence_line()],
            sentences=[GroundedSentence(kind=SentenceKind.gap, text="Narrative gap")],
        )
    )
    packet = build_factual_fallback(doc, context())
    assert len(packet.facts) == 1 and len(packet.excluded) == 3
    projected = project_fallback(doc, packet)
    assert len(projected.sections) == 1
    assert not projected.sections[0].sentences
    assert projected.assessment is None
    assert "Likely" not in projected.model_dump_json()
    assert "short_version" not in projected.model_dump_json()


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"source_date": None}, "render_missing_source_or_date"),
        ({"source_url": None}, "render_missing_source_or_date"),
        ({"text": "You should call them tomorrow."}, "render_contains_recommended_action"),
        ({"slot": "nonexistent"}, "sentence_ungrounded"),
        ({"non_scoring_evidence": True, "source_url": None}, "render_missing_source_or_date"),
        ({"connection_evidence": True}, "sentence_ungrounded"),
    ],
)
def test_unsafe_line_is_excluded_with_assertion_code(changes, code):
    packet = build_factual_fallback(stamped(rows=[evidence_line(**changes)]), context())
    assert packet.facts == ()
    assert packet.excluded[0].reason_code == code


def test_duplicate_underlying_event_gets_one_fact():
    line = evidence_line(source_event_id="event-1")
    packet = build_factual_fallback(stamped(rows=[line, line]), context())
    assert len(packet.facts) == 1
    assert packet.excluded[0].reason_code == "duplicate_event"


def test_contradiction_keeps_both_source_sides():
    ctx = context()
    ctx.slots["capacity_band"] = resolved_slot(state=SlotState.CONTRADICTED)
    packet = build_factual_fallback(
        stamped(
            rows=[
                evidence_line(text="Source A says 180M"),
                evidence_line(text="Source B says 120M", source_url="https://example.org/b"),
            ]
        ),
        ctx,
    )
    assert len(packet.facts) == 2
    assert {fact.uncertainty for fact in packet.facts} == {"contradicted"}


def test_unknown_adult_never_borrows_the_other_adults_slot():
    doc = stamped()
    doc.sections[0].name = "profile:quiet-adult:Capacity"
    ctx = context()
    ctx.profile_slots = {"quiet-adult": {"capacity_band": resolved_slot(state=SlotState.UNKNOWN)}}
    packet = build_factual_fallback(doc, ctx)
    assert not packet.facts
    projected = project_fallback(doc, packet)
    assert projected.sections[0].rows[0].text == "Unknown"
    assert projected.sections[0].rows[0].state_glyph == "?"
    # The section's research provenance also governs citation requirements; a
    # household operator slot must not waive the quiet adult's public source URL.
    ctx.slots["capacity_band"] = resolved_slot(research=False)
    ctx.profile_slots["quiet-adult"]["capacity_band"] = resolved_slot()
    doc.sections[0].rows[0] = evidence_line(source_url=None, provenance="operator")
    assert (
        build_factual_fallback(doc, ctx).excluded[0].reason_code == "render_missing_source_or_date"
    )


def test_one_sided_contradiction_cannot_survive_a_missing_source():
    ctx = context()
    ctx.slots["capacity_band"] = resolved_slot(state=SlotState.CONTRADICTED)
    packet = build_factual_fallback(
        stamped(rows=[evidence_line(), evidence_line(text="Other side", source_url=None)]), ctx
    )
    assert not packet.facts
    assert "contradiction_incomplete" in {line.reason_code for line in packet.excluded}


def test_family_context_requires_visible_relative_attribution():
    doc = stamped(rows=[evidence_line(text="Has a substantial income")])
    doc.sections[0].name = "family_context"
    assert (
        build_factual_fallback(doc, context()).excluded[0].reason_code == "sentence_value_mismatch"
    )
    doc.sections[0].rows[0].text = "Parent has a substantial income"
    assert build_factual_fallback(doc, context()).facts[0].text == "Parent has a substantial income"


@pytest.mark.parametrize("owner,body", [("other-person", {}), ("subject", {"amount_kind": "firm"})])
def test_wrong_owner_and_company_assets_do_not_fill_subject_fact(owner, body):
    from mip_contracts.domain import Fact
    from mip_contracts.enums import SourceKind

    now = datetime.now(UTC)
    fact = Fact(
        fact_id="fact-owner",
        person_id=owner,
        household_id=dossier().household,
        category="capacity_band",
        body=body,
        source_kind=SourceKind.club_export,
        source_date=now.date(),
        source_url="https://example.org/fact",
        created_by="fixture",
        valid_from=now,
        retrieved_at=now,
    )
    ctx = context()
    ctx.slots["capacity_band"] = ctx.slots["capacity_band"].model_copy(
        update={"fact_ref": fact.fact_id}
    )
    ctx.facts[fact.fact_id] = fact
    doc = stamped().model_copy(update={"person_id": "subject"})
    packet = build_factual_fallback(doc, ctx)
    assert not packet.facts
    assert packet.excluded[0].reason_code == "sentence_value_mismatch"


def test_staff_note_history_marker_never_becomes_qualified_fact():
    doc = stamped(
        rows=[
            evidence_line(
                source_url="vault://note-history/abc",
                provenance="staff_note:context_only",
                non_scoring_evidence=True,
            )
        ]
    )
    assert build_factual_fallback(doc, context()).excluded[0].reason_code == "note_unqualified"


def note_fixture():
    path = Path(__file__).parents[2] / "contracts/tests/fixtures/attributed_notes_v1.json"
    note = AttributedNote.model_validate(json.loads(path.read_text())["history"]["revisions"][0])
    candidate = NoteMeasurementCandidate(
        note_id=note.note_id,
        subject=note.subject,
        proposition=note.statement,
        target_dimension=AssessmentDimension.use_case_fit,
        evidence_ids=note.evidence_ids,
        underlying_event_key=note.underlying_event_key,
        feature_key="staff_note.preference.quiet_table",
    )
    now = datetime.now(UTC)
    measurement = DimensionMeasurement(
        dimension=candidate.target_dimension,
        person_id=note.subject.person_id,
        household_id=note.subject.household_id,
        state=AvailabilityState.observed,
        value=0.7,
        units="support",
        denominator="one assertion",
        confidence=0.7,
        attribution=Attribution.personal,
        kind=MeasurementKind.descriptive,
        producer="fixture",
        producer_version="1",
        contributing_event_keys=(note.underlying_event_key,),
    )
    receipt = build_note_measurement_receipt(
        NoteContext(note=note, effective_lifecycle=NoteLifecycle.active, projected_at=now),
        candidate,
        measurement,
        feature_artifact_ref="9" * 64,
        recorded_at=now,
    )
    line = evidence_line(
        text="verified: [checked] confirmed: Quiet table preference",
        source_url=f"vault://note-source/{receipt.note_source_checksum}",
        provenance="research",
        non_scoring_evidence=True,
        source_event_id=note.underlying_event_key,
    )
    doc = stamped(rows=[line]).model_copy(
        update={"household": note.subject.household_id, "person_id": note.subject.person_id}
    )
    return doc, receipt


def test_note_marker_unqualified_is_not_evidence():
    doc, _receipt = note_fixture()
    packet = build_factual_fallback(doc, context())
    assert not packet.facts
    assert packet.excluded[0].reason_code == "note_unqualified"


def test_current_note_qualification_survives_with_markers_stripped():
    doc, receipt = note_fixture()
    ctx = context()
    ctx.note_qualifications = {receipt.note_source_checksum: receipt}
    packet = build_factual_fallback(doc, ctx)
    assert packet.facts[0].text == "Quiet table preference"
    assert packet.facts[0].note_qualification_ref == receipt.receipt_id


def test_note_receipt_cannot_be_reused_for_other_owner():
    doc, receipt = note_fixture()
    doc.person_id = "other-person"
    ctx = context()
    ctx.note_qualifications = {receipt.note_source_checksum: receipt}
    assert build_factual_fallback(doc, ctx).excluded[0].reason_code == "note_unqualified"


def test_unconfirmed_identity_yields_zero_facts_even_on_direct_filter_call():
    ctx = context()
    ctx.identity_status = IdentityStatus.AMBIGUOUS
    assert not build_factual_fallback(stamped(), ctx).facts
