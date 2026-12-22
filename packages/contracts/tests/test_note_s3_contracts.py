"""Owner-generation and exact measurement-receipt contracts for #598 S3."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from mip_contracts.assessment import (
    AssessmentDimension,
    Attribution,
    AvailabilityState,
    DimensionMeasurement,
    MeasurementKind,
)
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.notes import (
    AttributedNote,
    NoteContext,
    NoteLifecycle,
    NoteMeasurementCandidate,
    NoteMeasurementReceipt,
    build_note_measurement_receipt,
    effective_note_subject,
)
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileRepairKind,
    ProfileSupersession,
)

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
NOTE_FIXTURE = Path(__file__).parent / "fixtures" / "attributed_notes_v1.json"


def _note() -> AttributedNote:
    payload = json.loads(NOTE_FIXTURE.read_text(encoding="utf-8"))
    return AttributedNote.model_validate(payload["history"]["revisions"][0])


def _profile(name: str, household: str, person: str) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(name),
        household_id=HouseholdId(household),
        person_id=PersonId(person),
        display_name=name,
        instantiation_basis=ProfileInstantiationBasis.operator,
        instantiation_source_ref=f"disposition:{name}",
        instantiated_by_human="operator",
        instantiated_at=NOW,
    )


class OwnerRows:
    def __init__(
        self,
        profiles: tuple[PersonProfile, ...],
        edges: tuple[ProfileSupersession, ...] = (),
    ) -> None:
        self.profiles = {row.profile_id: row for row in profiles}
        self.edges = {row.superseded_profile_id: row for row in edges}

    def effective_household_for_person(self, person_id: PersonId):
        current = [
            row
            for row in self.profiles.values()
            if row.person_id == person_id and row.profile_id not in self.edges
        ]
        return current[0].household_id if len(current) == 1 else None

    def profile(self, profile_id: ProfileId):
        return self.profiles.get(profile_id)

    def profile_for_person(self, household: HouseholdId, person: PersonId):
        current = [
            row
            for row in self.profiles.values()
            if row.household_id == household
            and row.person_id == person
            and row.profile_id not in self.edges
        ]
        return current[0] if len(current) == 1 else None

    def supersession_for(self, profile_id: ProfileId):
        return self.edges.get(profile_id)

    def profile_lineage(self, profile_id: ProfileId):
        related = {profile_id}
        changed = True
        while changed:
            changed = False
            for source, edge in self.edges.items():
                if source in related or edge.successor_profile_id in related:
                    before = len(related)
                    related.update((source, edge.successor_profile_id))
                    changed |= len(related) != before
        return tuple(sorted(related, key=str))


class ForcedLineageRows(OwnerRows):
    def __init__(self, *args, lineage: tuple[ProfileId, ...], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.lineage = lineage

    def profile_lineage(self, profile_id: ProfileId):
        return self.lineage


def _edge(source: PersonProfile, target: PersonProfile) -> ProfileSupersession:
    return ProfileSupersession(
        superseded_profile_id=source.profile_id,
        successor_profile_id=target.profile_id,
        repair_kind=ProfileRepairKind.MERGE,
        operator="operator",
        reason="identity repair",
        disposition_ref=f"repair:{source.profile_id}:{target.profile_id}",
        repaired_at=NOW,
    )


def test_effective_note_owner_generation_uses_maximum_repair_depth() -> None:
    first = _profile("profile-first", "household-old", "person-old")
    unrelated = _profile("profile-unrelated", "household-old", "person-other")
    merged = _profile("profile-merged", "household-live", "person-live")
    final = _profile("profile-final", "household-final", "person-final")
    store = OwnerRows(
        (first, unrelated, merged, final),
        (_edge(first, merged), _edge(unrelated, merged), _edge(merged, final)),
    )

    subject = effective_note_subject(
        store,
        household_id=final.household_id,
        person_id=final.person_id,
        profile_id=final.profile_id,
    )

    assert subject.effective_owner_version == 3
    with pytest.raises(ValueError, match="does not currently belong|superseded profile"):
        effective_note_subject(
            store,
            household_id=first.household_id,
            person_id=first.person_id,
            profile_id=first.profile_id,
        )


def test_effective_note_owner_generation_fails_closed_on_cycle_or_incomplete_lineage() -> None:
    first = _profile("profile-first", "household-old", "person-old")
    second = _profile("profile-second", "household-old", "person-second")
    current = _profile("profile-current", "household-current", "person-current")
    cycle = ForcedLineageRows(
        (first, second, current),
        (_edge(first, second), _edge(second, first)),
        lineage=(first.profile_id, second.profile_id, current.profile_id),
    )
    with pytest.raises(ValueError, match="cycle"):
        effective_note_subject(
            cycle,
            household_id=current.household_id,
            person_id=current.person_id,
            profile_id=current.profile_id,
        )

    missing_successor = _profile("profile-missing", "household-missing", "person-missing")
    incomplete = ForcedLineageRows(
        (first, current, missing_successor),
        (_edge(first, missing_successor),),
        lineage=(first.profile_id, current.profile_id),
    )
    with pytest.raises(ValueError, match="incomplete"):
        effective_note_subject(
            incomplete,
            household_id=current.household_id,
            person_id=current.person_id,
            profile_id=current.profile_id,
        )


def test_note_measurement_receipt_binds_candidate_source_owner_and_event() -> None:
    note = _note()
    context = NoteContext(
        note=note,
        effective_lifecycle=NoteLifecycle.active,
        projected_at=NOW,
    )
    candidate = NoteMeasurementCandidate(
        note_id=note.note_id,
        subject=note.subject,
        proposition="The directly attributed quiet-table preference is current.",
        target_dimension=AssessmentDimension.use_case_fit,
        evidence_ids=note.evidence_ids,
        underlying_event_key=note.underlying_event_key,
        feature_key="staff_note.preference.quiet_table",
    )
    measurement = DimensionMeasurement(
        dimension=AssessmentDimension.use_case_fit,
        person_id=note.subject.person_id,
        household_id=note.subject.household_id,
        state=AvailabilityState.observed,
        value=0.7,
        units="normalized preference support",
        denominator="one directly attributed proposition",
        confidence=0.7,
        attribution=Attribution.personal,
        kind=MeasurementKind.descriptive,
        producer="fixture-note-qualifier",
        producer_version="fixture-v1",
        contributing_event_keys=(note.underlying_event_key,),
    )

    receipt = build_note_measurement_receipt(
        context,
        candidate,
        measurement,
        feature_artifact_ref="9" * 64,
        recorded_at=NOW,
    )

    assert NoteMeasurementReceipt.model_validate_json(receipt.model_dump_json()) == receipt
    assert receipt.candidate.evidence_ids == note.evidence_ids
    assert receipt.note_source_ref == note.source.raw_statement_ref
    assert receipt.feature_artifact_ref == "9" * 64
    with pytest.raises(ValidationError, match="content checksum"):
        NoteMeasurementReceipt.model_validate(
            {**receipt.model_dump(mode="python"), "note_source_checksum": "f" * 64}
        )
    with pytest.raises(ValidationError, match="descriptive"):
        build_note_measurement_receipt(
            context,
            candidate,
            measurement.model_copy(update={"kind": MeasurementKind.fitted}),
            feature_artifact_ref="9" * 64,
            recorded_at=NOW,
        )
