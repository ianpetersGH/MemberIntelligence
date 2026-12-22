"""Parallel dossier sections for the profiled-adult household model (ADR-0023)."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mip_assembler.dossier import DossierInputs, build_dossier
from mip_assembler.gaps import label_for_slot_name
from mip_assembler.supporting_evidence import (
    build_note_briefing_sections,
    project_note_briefing,
)
from mip_contracts.birth_date import VerifiedBirthDate
from mip_contracts.connection_projection import HouseholdConnections
from mip_contracts.domain import HouseholdSnapshot, ResearchFlags, ScoreRow
from mip_contracts.enums import IdentityStatus, RunOutcome
from mip_contracts.evidence import EvidenceRecord
from mip_contracts.notes import NoteContextSet, NoteSubject
from mip_contracts.person_profile import AwareDatetime, HouseholdProjection, PersonProfile
from mip_contracts.render import GroundedSentence, RenderContact, RenderDoc, RenderSection
from mip_contracts.research import ResearchRunRecord


class ProfileDossierInput(BaseModel):
    """One person's isolated dossier input; its slots/facts may not be another's."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: PersonProfile
    snapshot: HouseholdSnapshot
    score: ScoreRow | None = None
    runs: tuple[ResearchRunRecord, ...] = ()
    evidence_records: tuple[EvidenceRecord, ...] = ()
    note_contexts: tuple[NoteContextSet, ...] = ()
    current_note_subjects: tuple[NoteSubject, ...] = ()


class ProfiledDossierInputs(BaseModel):
    """All first-class person sections plus the auditable household projection block."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profiles: tuple[ProfileDossierInput, ...] = Field(min_length=1)
    projection: HouseholdProjection
    connector_sentences: dict[str, dict[str, str]] = Field(default_factory=dict)
    household_note_contexts: tuple[NoteContextSet, ...] = ()
    current_household_note_subjects: tuple[NoteSubject, ...] = ()
    connections: HouseholdConnections | None = None
    generated_at: AwareDatetime = Field(default_factory=lambda: datetime.now(tz=UTC))

    @model_validator(mode="after")
    def _profiles_exactly_cover_projection(self) -> ProfiledDossierInputs:
        people = {item.profile.person_id for item in self.profiles}
        projected_people = {item.person_id for item in self.projection.profiles}
        if people != projected_people:
            raise ValueError(
                "profiled dossier sections must cover exactly the household projection"
            )
        if any(item.profile.household_id != self.projection.household_id for item in self.profiles):
            raise ValueError("every profile dossier input must use the projection household")
        return self


def _profile_snapshot(
    item: ProfileDossierInput, raw_runs: list[ResearchRunRecord]
) -> HouseholdSnapshot:
    """Make the existing dossier builder see only one profile's own evidence surface.

    A shared household snapshot is convenient for callers, but handing it directly to the
    legacy builder would let one adult's slots or facts render inside another adult's
    section.  Joint instruments belong in the household projection block, not in either
    individual surface.
    """

    profile = item.profile
    snapshot = item.snapshot
    if snapshot.household_id != profile.household_id:
        raise ValueError("profile and snapshot must use the same household")
    return snapshot.model_copy(
        update={
            "label": profile.display_name,
            "people": [
                person for person in snapshot.people if person.person_id == profile.person_id
            ],
            "slots": [slot for slot in snapshot.slots if slot.person_id == profile.person_id],
            "facts": [fact for fact in snapshot.facts if fact.person_id == profile.person_id],
            "research": _profile_research_flags(raw_runs),
        }
    )


def _profile_runs(item: ProfileDossierInput) -> list[ResearchRunRecord]:
    """Keep profile sections from quoting another adult's research narrative."""

    profile = item.profile
    return [
        run
        for run in item.runs
        if run.profile_id == profile.profile_id and run.person_id == profile.person_id
    ]


def _profile_research_flags(runs: list[ResearchRunRecord]) -> ResearchFlags:
    """Project legacy flags from one profile only, never a household neighbour.

    The existing dossier builder uses flags solely to make an honest gap statement.  An
    ambiguous profile may say that it could not be safely disambiguated, but none of its
    quoted model output is allowed into the section.  That keeps the old render identity
    rail intact while letting the other profile's confirmed evidence remain visible.
    """

    if not runs:
        return ResearchFlags()
    latest = max(
        runs,
        key=lambda run: run.completed_at or run.started_at or datetime.min.replace(tzinfo=UTC),
    )
    if latest.identity_status is IdentityStatus.AMBIGUOUS:
        return ResearchFlags(research_blocked_ambiguous=True, last_run_id=latest.run_id)
    if latest.outcome in {RunOutcome.refused, RunOutcome.exhausted, RunOutcome.error}:
        return ResearchFlags(research_exhausted=True, last_run_id=latest.run_id)
    return ResearchFlags(last_run_id=latest.run_id)


def _renderable_profile_runs(runs: list[ResearchRunRecord]) -> list[ResearchRunRecord]:
    """Keep unconfirmed profile output to generated gaps, never research prose.

    The generic dossier can quote a run's ``unknowns``.  That is appropriate only where
    the run's identity is confirmed; an ambiguous profile gets the explicit generic gap
    from :func:`_profile_research_flags` instead.  It cannot therefore surface a stranger's
    model text merely because another adult in the household was confirmed.
    """

    return [run for run in runs if run.identity_status is not IdentityStatus.AMBIGUOUS]


def _profile_evidence(
    item: ProfileDossierInput, runs: list[ResearchRunRecord]
) -> list[EvidenceRecord]:
    """One profile's own records — by attachment where there is one, else by producing run.

    Issue #252 gave a record an explicit ``person_id``, so a record that names a profile
    needs no inference: it belongs to that profile and to no other, and a record attached
    to the *household* — a joint act both adults are named on — belongs to neither person
    section (#252 §2.2; ADR-0023 §5).

    Records written before that field existed carry no attachment, and the producing run
    remains the only thing that scopes them. Both rules are conservative in the same
    direction: neither can pull another adult's role into this section.
    """

    profile_run_ids = {run.run_id for run in runs}
    return [
        record
        for record in item.evidence_records
        if record.person_id == item.profile.person_id
        or (record.person_id is None and record.run_id in profile_run_ids)
    ]


def build_profiled_dossier(inputs: ProfiledDossierInputs) -> RenderDoc:
    """Build parallel profile sections followed by the household-only projection.

    Existing ``build_dossier`` remains the one-profile implementation.  Reusing it here
    preserves its coverage, temporal, and ``what we don't know`` rails while the section
    namespace prevents a second adult from becoming an appendix to the first.
    """

    household_id = inputs.projection.household_id
    sections: list[RenderSection] = []
    contacts: list[RenderContact] = []
    verified_birth_dates: list[VerifiedBirthDate] = []
    seen_people: set[str] = set()
    for item in sorted(inputs.profiles, key=lambda input_: str(input_.profile.person_id)):
        profile = item.profile
        if str(profile.person_id) in seen_people:
            raise ValueError("a profiled dossier may not duplicate a person section")
        seen_people.add(str(profile.person_id))
        raw_profile_runs = _profile_runs(item)
        profile_snapshot = _profile_snapshot(item, raw_profile_runs)
        profile_runs = _renderable_profile_runs(raw_profile_runs)
        profile_doc = build_dossier(
            DossierInputs(
                snapshot=profile_snapshot,
                score=item.score,
                runs=profile_runs,
                evidence_records=_profile_evidence(item, profile_runs),
                note_contexts=item.note_contexts,
                current_note_subjects=item.current_note_subjects,
                connector_sentences=inputs.connector_sentences,
                generated_at=inputs.generated_at,
            )
        )
        contacts.extend(profile_doc.contacts)
        verified_birth_dates.extend(profile_doc.verified_birth_dates)
        prefix = f"profile:{profile.person_id}"
        sections.append(
            RenderSection(
                name=f"{prefix}:identity",
                sentences=[
                    GroundedSentence(text=f"Profile: {profile.display_name}", kind="boilerplate")
                ],
            )
        )
        sections.extend(
            section.model_copy(update={"name": f"{prefix}:{section.name}"})
            for section in profile_doc.sections
        )

    if inputs.household_note_contexts:
        household_note_sections = build_note_briefing_sections(
            project_note_briefing(
                inputs.household_note_contexts,
                current_subjects=inputs.current_household_note_subjects,
            )
        )
        sections.extend(household_note_sections)
        note_sources = list(
            dict.fromkeys(
                row.source_url
                for section in household_note_sections
                for row in section.rows
                if row.source_url
            )
        )
        if note_sources:
            sections.append(RenderSection(name="sources", sources=note_sources))

    # Connections join households and members, not individual adults.  Render the block
    # once outside the profile namespaces so co-primary dossiers cannot duplicate it.
    if inputs.connections is not None:
        from mip_assembler.dossier import _connections_section

        section = _connections_section(
            DossierInputs(snapshot=inputs.profiles[0].snapshot, connections=inputs.connections)
        )
        if section is not None:
            sections.append(section)
            if section.sources:
                sections.append(RenderSection(name="sources", sources=section.sources))

    contributions = {entry.person_id: entry for entry in inputs.projection.profiles}
    projection_lines: list[GroundedSentence] = []
    for projected in inputs.projection.projected_slots:
        contribution = contributions.get(projected.contributing_person_id)
        label = (
            contribution.display_name
            if contribution is not None
            else str(projected.contributing_person_id)
        )
        projection_lines.append(
            GroundedSentence(
                text=(
                    f"{'✓' if projected.state.value == 'CONFIRMED' else '?'} {label} — "
                    f"{label_for_slot_name(projected.slot_name)}: {projected.state.value}"
                ),
                kind="boilerplate",
            )
        )
    # Slots are named for a reader here too: this block is part of the dossier a person
    # reads, and an internal feature key in it is a #597 S8 §7.2 readability failure.
    contribution_lines = [
        GroundedSentence(
            text=(
                f"· {entry.display_name}: "
                + ", ".join(label_for_slot_name(slot).lower() for slot in entry.driving_slots)
                if entry.driving_slots
                else f"· {entry.display_name}: quiet"
            ),
            kind="boilerplate",
        )
        for entry in inputs.projection.profiles
    ]
    joint_evidence_lines = [
        GroundedSentence(
            text=(
                f"Joint evidence — {event_key} "
                "(household contribution; not attributed to one profile)"
            ),
            kind="boilerplate",
        )
        for event_key in inputs.projection.deduplicated_event_keys
    ]
    sections.append(
        RenderSection(
            name="household_projection",
            sentences=[
                GroundedSentence(
                    text=(
                        "Household projection uses max/OR over named profile surfaces; "
                        "no both-strong bonus is applied."
                    ),
                    kind="boilerplate",
                ),
                GroundedSentence(
                    text=(
                        "Joint evidence is deduplicated across profiles: "
                        f"{len(inputs.projection.deduplicated_event_keys)} underlying event(s)."
                    ),
                    kind="boilerplate",
                ),
                *joint_evidence_lines,
                *projection_lines,
                *contribution_lines,
            ],
        )
    )
    surnames = [item.profile.display_name.strip().split()[-1] for item in inputs.profiles]
    household_label = "–".join(dict.fromkeys(surnames)) + " Household"
    return RenderDoc(
        kind="dossier",
        household=household_id,
        title=household_label,
        sections=sections,
        contacts=tuple(contacts),
        verified_birth_dates=tuple(verified_birth_dates),
        generated_at=inputs.generated_at,
    )


__all__ = ["ProfileDossierInput", "ProfiledDossierInputs", "build_profiled_dossier"]
