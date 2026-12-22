"""Conflict-guarded identity resolution for ingest-owned source records.

The source link is immutable; a changed payload is deliberately visible as an exact-source
decision.  Name+municipality is only a proposal.  When it cannot be distinguished safely,
the incoming source receives its own person and household plus an operator-visible hold.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from mip_contracts.domain import Person
from mip_contracts.enums import IdentitySourceKind, MergeDecisionMethod, PersonKind
from mip_contracts.identity import (
    ComparedFields,
    IdentityHold,
    MergeDecision,
    SourceRecordRef,
)
from mip_contracts.ids import HouseholdId, PersonId

from .canonical import (
    candidate_name_key,
    household_id_for_source,
    normalize_municipality,
    person_id_for_source,
)


class IdentityResolutionStore(Protocol):
    inventory: Sequence[object]

    def identity_transaction(self) -> AbstractContextManager[object]: ...

    def create_household(
        self,
        household: HouseholdId,
        label: str,
        *,
        people: list[Person] | None = None,
        applicable: set[str] | None = None,
        municipality: str | None = None,
        geo_anchors: dict[str, object] | None = None,
    ) -> HouseholdId: ...

    def add_person(self, person: Person) -> PersonId: ...

    def person_by_id(self, person_id: PersonId) -> Person | None: ...

    def people_for_name_municipality(self, name: str, municipality: str) -> list[Person]: ...

    def update_person_from_source(self, person: Person) -> None: ...

    def fill_person_identity_blanks(self, person: Person) -> None: ...

    def update_household_geo(
        self, household: HouseholdId, *, municipality: str, geo_anchors: dict[str, object]
    ) -> None: ...

    def record_source_ref(self, person_id: PersonId, ref: SourceRecordRef) -> None: ...

    def source_refs_for(self, person_id: PersonId) -> list[SourceRecordRef]: ...

    def person_for_source(
        self, source_kind: IdentitySourceKind, upstream_id: str
    ) -> PersonId | None: ...

    def record_identity_hold(self, hold: IdentityHold) -> None: ...

    def record_merge_decision(self, decision: MergeDecision) -> None: ...

    def merge_decisions_for(self, person_id: PersonId) -> list[MergeDecision]: ...


@dataclass(frozen=True)
class IdentityResolution:
    person_id: PersonId
    household_id: HouseholdId
    created: bool
    attached: bool
    held_against: tuple[PersonId, ...] = ()


def source_fingerprint(
    *, name: str, municipality: str, age_band: str | None, spouse_name: str | None
) -> str:
    """SHA-256 over the canonical identifying fields only; no raw DOB or address travels."""
    payload = {
        "age_band": _known(age_band),
        "municipality": normalize_municipality(municipality),
        "name": _identity_name(name),
        "spouse_name": _identity_name(spouse_name) if spouse_name else None,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def manual_seed_source_ref(
    *,
    source_locator: str,
    name: str,
    municipality: str,
    age_band: str | None,
    spouse_name: str | None,
    observed_at: datetime,
) -> SourceRecordRef:
    """A resolved seed-file locator hashes to the durable upstream identity.

    A filename is insufficient: two unrelated operator files are commonly both named
    ``person.yaml``.  The locator therefore distinguishes actual source files while its
    raw value remains transient and is never persisted — only this digest is recorded.
    Moving a file intentionally loses exact-source authority and returns to guarded
    candidate matching.  Person fields belong only in ``payload_fingerprint`` so edits
    within the same source file use the exact-source refresh path.
    """
    identity = json.dumps(
        {
            "locator": str(Path(source_locator).resolve(strict=False)),
            "source": "manual_seed",
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id=hashlib.sha256(identity).hexdigest(),
        observed_at=observed_at,
        payload_fingerprint=source_fingerprint(
            name=name, municipality=municipality, age_band=age_band, spouse_name=spouse_name
        ),
    )


def territorial_deed_source_ref(
    *, instrument_id: str, name: str, municipality: str, observed_at: datetime
) -> SourceRecordRef:
    return SourceRecordRef(
        source_kind=IdentitySourceKind.territorial_deed,
        upstream_id=instrument_id,
        observed_at=observed_at,
        payload_fingerprint=source_fingerprint(
            name=name, municipality=municipality, age_band=None, spouse_name=None
        ),
    )


def resolve_person(
    store: IdentityResolutionStore,
    *,
    ref: SourceRecordRef,
    full_name: str,
    municipality: str,
    age_band: str | None,
    spouse_name: str | None,
    kind: PersonKind,
    label: str,
    applicable: set[str],
    new_household: HouseholdId | None = None,
    name_variants: Sequence[str] = (),
) -> IdentityResolution:
    """Resolve one source record without ever granting a derived key merge authority."""
    incoming = _incoming_person(
        ref=ref,
        full_name=full_name,
        age_band=age_band,
        spouse_name=spouse_name,
        kind=kind,
        household_id=new_household,
        name_variants=name_variants,
    )
    with store.identity_transaction():
        source_person_id = store.person_for_source(ref.source_kind, ref.upstream_id)
        if source_person_id is not None:
            return _resolve_exact_source(store, source_person_id, incoming, ref, municipality)

        candidates = [
            person
            for person in store.people_for_name_municipality(full_name, municipality)
            if candidate_name_key(person.full_name) == candidate_name_key(full_name)
        ]
        if len(candidates) == 1:
            compared = compared_identity_fields(candidates[0], incoming)
            conflicts = conflicting_identity_fields(compared)
            if new_household is not None and candidates[0].household_id != new_household:
                conflicts["household_context"] = (
                    str(candidates[0].household_id),
                    str(new_household),
                )
            if not conflicts:
                attached = incoming.model_copy(
                    update={
                        "person_id": candidates[0].person_id,
                        "household_id": candidates[0].household_id,
                    }
                )
                store.fill_person_identity_blanks(attached)
                store.record_source_ref(candidates[0].person_id, ref)
                store.record_merge_decision(
                    MergeDecision(
                        person_id=candidates[0].person_id,
                        attached_source=ref,
                        method=MergeDecisionMethod.name_municipality,
                        compared_fields=compared,
                        decided_at=ref.observed_at,
                        decided_by="system",
                    )
                )
                return IdentityResolution(
                    person_id=candidates[0].person_id,
                    household_id=candidates[0].household_id,
                    created=False,
                    attached=True,
                )
            return _create_held_person(
                store,
                incoming=incoming,
                ref=ref,
                label=label,
                municipality=municipality,
                applicable=applicable,
                candidates=candidates,
                conflicts_by_person={candidates[0].person_id: conflicts},
            )

        if len(candidates) > 1:
            return _create_held_person(
                store,
                incoming=incoming,
                ref=ref,
                label=label,
                municipality=municipality,
                applicable=applicable,
                candidates=candidates,
                conflicts_by_person={
                    person.person_id: {
                        "multiple_candidate_people": (str(len(candidates)), str(len(candidates)))
                    }
                    for person in candidates
                },
            )

        return _create_unlinked_person(
            store,
            incoming=incoming,
            ref=ref,
            label=label,
            municipality=municipality,
            applicable=applicable,
        )


def compared_identity_fields(existing: Person, incoming: Person) -> ComparedFields:
    """The fixed distinguishing set, retained even where no field conflicts."""
    existing_middle, existing_suffix = _middle_and_suffix(existing.full_name)
    incoming_middle, incoming_suffix = _middle_and_suffix(incoming.full_name)
    return {
        "middle_name_or_initial": (existing_middle, incoming_middle),
        "suffix": (existing_suffix, incoming_suffix),
        "age_band": (_known(existing.age_band), _known(incoming.age_band)),
        "spouse_name": (
            _identity_name(existing.spouse_name) if existing.spouse_name else None,
            _identity_name(incoming.spouse_name) if incoming.spouse_name else None,
        ),
    }


def conflicting_identity_fields(compared: ComparedFields) -> ComparedFields:
    return {
        field: values
        for field, values in compared.items()
        if values[0] is not None and values[1] is not None and values[0] != values[1]
    }


def _resolve_exact_source(
    store: IdentityResolutionStore,
    person_id: PersonId,
    incoming: Person,
    ref: SourceRecordRef,
    municipality: str,
) -> IdentityResolution:
    existing = store.person_by_id(person_id)
    if existing is None:
        raise ValueError(
            f"source record {ref.source_kind}:{ref.upstream_id} links to missing person"
        )
    refs = [
        item
        for item in store.source_refs_for(person_id)
        if item.source_kind is ref.source_kind and item.upstream_id == ref.upstream_id
    ]
    if len(refs) != 1:
        raise ValueError("source linkage lookup returned an invalid immutable record set")
    if _current_source_fingerprint(store, person_id, refs[0]) == ref.payload_fingerprint:
        return IdentityResolution(
            person_id=person_id,
            household_id=existing.household_id,
            created=False,
            attached=True,
        )
    refreshed = incoming.model_copy(
        update={
            "person_id": person_id,
            "household_id": existing.household_id,
            "name_variants": list(
                dict.fromkeys([*existing.name_variants, *incoming.name_variants])
            ),
        }
    )
    compared = compared_identity_fields(existing, refreshed)
    store.update_person_from_source(refreshed)
    store.update_household_geo(existing.household_id, municipality=municipality, geo_anchors={})
    store.record_merge_decision(
        MergeDecision(
            person_id=person_id,
            attached_source=ref,
            method=MergeDecisionMethod.exact_source_id,
            compared_fields=compared,
            decided_at=ref.observed_at,
            decided_by="system",
        )
    )
    return IdentityResolution(
        person_id=person_id,
        household_id=existing.household_id,
        created=False,
        attached=True,
    )


def _current_source_fingerprint(
    store: IdentityResolutionStore, person_id: PersonId, original: SourceRecordRef
) -> str:
    """Return the latest append-only observation for one immutable source link.

    ``source_record`` deliberately preserves its first fingerprint.  Subsequent exact-source
    refreshes are recorded as immutable ``MergeDecision`` evidence instead, so the latest
    exact-source decision is the current upstream payload for idempotence purposes.
    """
    current = original.payload_fingerprint
    for decision in store.merge_decisions_for(person_id):
        attached = decision.attached_source
        if (
            decision.method is MergeDecisionMethod.exact_source_id
            and attached.source_kind is original.source_kind
            and attached.upstream_id == original.upstream_id
        ):
            current = attached.payload_fingerprint
    return current


def _create_unlinked_person(
    store: IdentityResolutionStore,
    *,
    incoming: Person,
    ref: SourceRecordRef,
    label: str,
    municipality: str,
    applicable: set[str],
) -> IdentityResolution:
    store.create_household(
        incoming.household_id,
        label,
        applicable=applicable,
        municipality=municipality,
    )
    store.add_person(incoming)
    store.record_source_ref(incoming.person_id, ref)
    return IdentityResolution(
        person_id=incoming.person_id,
        household_id=incoming.household_id,
        created=True,
        attached=False,
    )


def _create_held_person(
    store: IdentityResolutionStore,
    *,
    incoming: Person,
    ref: SourceRecordRef,
    label: str,
    municipality: str,
    applicable: set[str],
    candidates: list[Person],
    conflicts_by_person: dict[PersonId, ComparedFields],
) -> IdentityResolution:
    result = _create_unlinked_person(
        store,
        incoming=incoming,
        ref=ref,
        label=label,
        municipality=municipality,
        applicable=applicable,
    )
    for candidate in candidates:
        hold_id = hashlib.sha256(
            f"{candidate.person_id}|{incoming.person_id}|{ref.source_kind.value}|{ref.upstream_id}".encode()
        ).hexdigest()
        store.record_identity_hold(
            IdentityHold(
                hold_id=f"hold-{hold_id[:24]}",
                existing_person_id=candidate.person_id,
                incoming_person_id=incoming.person_id,
                conflicting_fields=conflicts_by_person[candidate.person_id],
                created_at=ref.observed_at,
            )
        )
    return IdentityResolution(
        person_id=result.person_id,
        household_id=result.household_id,
        created=True,
        attached=False,
        held_against=tuple(candidate.person_id for candidate in candidates),
    )


def _incoming_person(
    *,
    ref: SourceRecordRef,
    full_name: str,
    age_band: str | None,
    spouse_name: str | None,
    kind: PersonKind,
    household_id: HouseholdId | None,
    name_variants: Sequence[str] = (),
) -> Person:
    return Person(
        person_id=person_id_for_source(ref),
        household_id=household_id or household_id_for_source(ref),
        full_name=full_name,
        name_variants=list(name_variants),
        spouse_name=spouse_name,
        kind=kind,
        age_band=age_band,
        created_at=ref.observed_at,
        updated_at=ref.observed_at,
    )


def _identity_name(name: str | None) -> str:
    decomposed = unicodedata.normalize("NFKD", name or "")
    without_marks = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(re.findall(r"[\w]+", without_marks.casefold()))


def _middle_and_suffix(name: str) -> tuple[str | None, str | None]:
    tokens = _identity_name(name).split()
    suffixes = {"jr", "sr", "ii", "iii", "iv", "md", "phd", "esq"}
    suffix = tokens.pop() if tokens and tokens[-1] in suffixes else None
    middle = " ".join(tokens[1:-1]) if len(tokens) > 2 else None
    return middle or None, suffix


def _known(value: str | None) -> str | None:
    return None if not value or value == "unknown" else value


__all__ = [
    "IdentityResolution",
    "IdentityResolutionStore",
    "compared_identity_fields",
    "conflicting_identity_fields",
    "manual_seed_source_ref",
    "resolve_person",
    "source_fingerprint",
    "territorial_deed_source_ref",
]
