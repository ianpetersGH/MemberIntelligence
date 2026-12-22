"""Effective sourced-note selection for research (#598 S3).

This module reads only immutable ``NoteContextSet`` projections.  It never opens the raw
vault object, interprets note text as instructions, or turns a note into a research claim.
Every omission keeps a history reference so a bounded prompt is not mistaken for deletion.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from mip_contracts.ids import HouseholdId
from mip_contracts.notes import (
    ContextOmissionReason,
    NoteContext,
    NoteContextSet,
    NoteLifecycle,
    NoteOwnerStore,
    NoteStore,
    NoteSubject,
    effective_note_subject,
    note_subject_lineage,
    research_context_item,
)
from mip_contracts.person_profile import PersonProfile
from mip_contracts.research import AttributedContextItem, ResearchSeed

DEFAULT_NOTE_CONTEXT_ITEMS = 8


class NoteSelectionOmissionReason(StrEnum):
    inactive_revision = "inactive_revision"
    disputed_lineage = "disputed_lineage"
    unsafe_to_compress = "unsafe_to_compress"
    material_qualifier_would_be_lost = "material_qualifier_would_be_lost"
    selection_bound = "selection_bound"
    old_owner = "old_owner"


class NoteSelectionOmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    note_id: str
    reason: NoteSelectionOmissionReason
    history_ref: str = Field(min_length=1, max_length=400)


def _canonical_checksum(payload: object) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def note_history_ref(subject: NoteSubject) -> str:
    person = str(subject.person_id) if subject.person_id is not None else "household"
    profile = (
        str(subject.effective_profile_id)
        if subject.effective_profile_id is not None
        else "household"
    )
    return (
        f"note-history:{subject.household_id}:{subject.kind.value}:{person}:"
        f"{profile}:owner-v{subject.effective_owner_version}"
    )


def research_context_cache_binding(seed: ResearchSeed) -> str | None:
    """Bind a cache key to the exact typed context that reaches the provider payload."""

    if not seed.attributed_context:
        return None
    payload = tuple(item.model_dump(mode="json") for item in seed.attributed_context)
    return _canonical_checksum(payload)[:12]


class NoteContextSelectionReceipt(BaseModel):
    """Bounded selection plus explicit links to every omitted current row."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["note-context-selection.v1"] = "note-context-selection.v1"
    requested_subject: NoteSubject
    source_subject: NoteSubject
    as_of: AwareDatetime
    selected_note_ids: tuple[str, ...] = ()
    omissions: tuple[NoteSelectionOmission, ...] = ()
    source_context_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _checksum_and_rows_are_exact(self) -> NoteContextSelectionReceipt:
        note_ids = (*self.selected_note_ids, *(row.note_id for row in self.omissions))
        if len(note_ids) != len(set(note_ids)):
            raise ValueError("a note selection receipt must account for each row once")
        payload = self.model_dump(mode="json", exclude={"content_checksum"})
        if self.content_checksum != _canonical_checksum(payload):
            raise ValueError("note context selection checksum does not match")
        return self


@dataclass(frozen=True)
class NoteResearchContextProjection:
    seed: ResearchSeed
    selected_context: tuple[NoteContext, ...]
    receipt: NoteContextSelectionReceipt
    cache_binding: str | None


def _omission_reason(context: NoteContext) -> NoteSelectionOmissionReason:
    if context.effective_lifecycle is NoteLifecycle.disputed:
        return NoteSelectionOmissionReason.disputed_lineage
    if context.effective_lifecycle is not NoteLifecycle.active:
        return NoteSelectionOmissionReason.inactive_revision
    reason = context.note.context_omission_reason
    if reason is ContextOmissionReason.material_qualifier_would_be_lost:
        return NoteSelectionOmissionReason.material_qualifier_would_be_lost
    return NoteSelectionOmissionReason.unsafe_to_compress


def project_note_context(
    seed: ResearchSeed,
    context: NoteContextSet,
    *,
    expected_subject: NoteSubject | None = None,
    max_items: int = DEFAULT_NOTE_CONTEXT_ITEMS,
) -> NoteResearchContextProjection:
    """Attach selected current note rows without losing omission or owner provenance."""

    if max_items < 0:
        raise ValueError("note context max_items must be non-negative")
    requested = expected_subject or context.subject
    source_payload = context.model_dump(mode="json")
    source_checksum = _canonical_checksum(source_payload)
    history_ref = note_history_ref(context.subject)
    selected: list[NoteContext] = []
    items: list[AttributedContextItem] = []
    omissions: list[NoteSelectionOmission] = []

    if context.subject != requested:
        omissions.extend(
            NoteSelectionOmission(
                note_id=row.note.note_id,
                reason=NoteSelectionOmissionReason.old_owner,
                history_ref=history_ref,
            )
            for row in context.notes
        )
    else:
        eligible: list[tuple[NoteContext, AttributedContextItem]] = []
        for row in context.notes:
            item = research_context_item(row)
            if item is None:
                omissions.append(
                    NoteSelectionOmission(
                        note_id=row.note.note_id,
                        reason=_omission_reason(row),
                        history_ref=history_ref,
                    )
                )
            else:
                eligible.append((row, item))
        eligible.sort(
            key=lambda pair: (pair[0].note.recorded_at, pair[0].note.note_id), reverse=True
        )
        for index, (row, item) in enumerate(eligible):
            if index < max_items:
                selected.append(row)
                items.append(item)
            else:
                omissions.append(
                    NoteSelectionOmission(
                        note_id=row.note.note_id,
                        reason=NoteSelectionOmissionReason.selection_bound,
                        history_ref=history_ref,
                    )
                )

    receipt_values = {
        "requested_subject": requested,
        "source_subject": context.subject,
        "as_of": context.as_of,
        "selected_note_ids": tuple(row.note.note_id for row in selected),
        "omissions": tuple(omissions),
        "source_context_checksum": source_checksum,
    }
    unchecked = NoteContextSelectionReceipt.model_construct(
        **receipt_values,
        content_checksum="0" * 64,
    )
    checksum = _canonical_checksum(unchecked.model_dump(mode="json", exclude={"content_checksum"}))
    receipt = NoteContextSelectionReceipt(**receipt_values, content_checksum=checksum)
    projected_seed = replace(seed, attributed_context=(*seed.attributed_context, *items))
    cache_binding = receipt.content_checksum[:12] if items else None
    return NoteResearchContextProjection(
        seed=projected_seed,
        selected_context=tuple(selected),
        receipt=receipt,
        cache_binding=cache_binding,
    )


@runtime_checkable
class EffectiveNoteContextStore(NoteOwnerStore, NoteStore, Protocol):
    pass


def effective_context_for_profile(
    store: EffectiveNoteContextStore,
    profile: PersonProfile,
    *,
    as_of: datetime,
) -> NoteContextSet:
    subject = effective_note_subject(
        store,
        household_id=profile.household_id,
        person_id=profile.person_id,
        profile_id=profile.profile_id,
    )
    return store.effective_note_context(subject, as_of=as_of)


def effective_contexts_for_profile(
    store: EffectiveNoteContextStore,
    profile: PersonProfile,
    *,
    as_of: datetime,
) -> tuple[NoteContextSet, ...]:
    """Read predecessor history plus current context without reassigning old notes.

    Historical subjects remain exact. ``project_note_context`` receives the current
    subject separately and records each predecessor row as ``old_owner`` with a durable
    history reference.
    """

    subjects = note_subject_lineage(store, current_profile=profile)
    return tuple(store.effective_note_context(subject, as_of=as_of) for subject in subjects)


def effective_context_for_household(
    store: EffectiveNoteContextStore,
    household_id: HouseholdId,
    *,
    as_of: datetime,
) -> NoteContextSet:
    subject = effective_note_subject(store, household_id=household_id)
    return store.effective_note_context(subject, as_of=as_of)


__all__ = [
    "DEFAULT_NOTE_CONTEXT_ITEMS",
    "EffectiveNoteContextStore",
    "NoteContextSelectionReceipt",
    "NoteResearchContextProjection",
    "NoteSelectionOmission",
    "NoteSelectionOmissionReason",
    "effective_context_for_household",
    "effective_context_for_profile",
    "effective_contexts_for_profile",
    "note_history_ref",
    "project_note_context",
    "research_context_cache_binding",
]
