"""The seed builder — typed, subject-owned narrowing (MVP §3 rail 6, F9.10).

The manual inlet (MVP §5.1) deliberately collects **more** than a
:class:`~mip_contracts.research.ResearchSeed` carries: operator facts, raw free-text note
objects, and the seed kind. This module narrows raw notes to immutable, bounded attributed
context; unrestricted source text still has no route out of the box.

The narrowing is not achieved by care. It is achieved by the target type: ``ResearchSeed``
has no field for a note, a fact, spend, visits, scans or a folio, so there is nowhere for
any of them to travel even if this module wanted to send them. What
the code here adds is the second half of the rail — building the seed from a *canonical
record* as well as from a seed file, without either path acquiring a bag.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any

from mip_contracts.birth_date import (
    BirthDatePrecision,
    parse_birth_date,
    verified_birth_date_for,
)
from mip_contracts.config import ManualSeedFile
from mip_contracts.contact import ContactAnchor, ContactKind, normalize_contact
from mip_contracts.domain import CanonicalRecord, Fact, HouseholdSnapshot, Person
from mip_contracts.enums import Disambiguator, SeedIdentityAttribute, SourceKind
from mip_contracts.first_party import FirstPartySubjectNode
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.notes import NoteContextSet, NoteSubject, NoteSubjectKind
from mip_contracts.person_profile import PersonProfile
from mip_contracts.research import ResearchSeed
from mip_contracts.research_anchor import AnchorClass, ResearchAnchor
from mip_contracts.seed_identity import select_research_person

from .note_context import project_note_context

#: Attribute names a canonical record may contribute to a seed. A closed list, mirroring
#: the closed field list of the seed itself — an open ``attributes`` dict is exactly the
#: untyped bag Tech §3 refuses.
_ATTRIBUTE_KEYS: dict[str, str] = {
    "spouse_name": "spouse_name",
    "municipality": "municipality",
    "age_band": "age_band",
    "occupation_hint": "occupation_hint",
    "disambiguators": "disambiguators",
    "street_address": "street_address",
    "birth_date": "birth_date",
    "birth_date_precision": "birth_date_precision",
    "phone": "phone",
    "email": "email",
    "aliases": "aliases",
}

_SEED_SOURCE_KINDS = {
    SourceKind.operator_seed,
    SourceKind.club_export,
}

#: Keep every caller synchronized with the shared persisted anchor vocabulary.
ANCHOR_CLASSES: tuple[str, ...] = tuple(anchor_class.value for anchor_class in AnchorClass)
NoteContextInput = NoteContextSet | tuple[NoteContextSet, ...]


def _contact_anchors(attributes: Mapping[str, Any]) -> tuple[ContactAnchor, ...]:
    anchors: list[ContactAnchor] = []
    for kind in ContactKind:
        value = attributes.get(_ATTRIBUTE_KEYS[kind.value])
        if isinstance(value, str) and value.strip():
            anchors.append(ContactAnchor(kind=kind, value=value))
    return tuple(anchors)


def _birth_date(attributes: Mapping[str, Any]) -> tuple[date | None, BirthDatePrecision | None]:
    value = attributes.get(_ATTRIBUTE_KEYS["birth_date"])
    if not isinstance(value, (date, str)):
        return None, None
    recorded_precision = attributes.get(_ATTRIBUTE_KEYS["birth_date_precision"])
    # Persisted facts carry a concrete lower-bound date plus explicit precision. Convert
    # the serialized date back to ``date`` first so its recorded precision remains the
    # authority rather than the string's storage shape.
    if recorded_precision is not None and isinstance(value, str):
        parsed_value = date.fromisoformat(value)
        parsed, precision = parse_birth_date(parsed_value, precision=recorded_precision)
    else:
        parsed, precision = parse_birth_date(value, precision=recorded_precision)
    return parsed, precision


def _aliases(*groups: Iterable[str]) -> tuple[str, ...]:
    values: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for raw in group:
            value = " ".join(raw.split())
            key = value.casefold()
            if value and key not in seen:
                values.append(value)
                seen.add(key)
    return tuple(values)


def _attribute_aliases(attributes: Mapping[str, Any]) -> tuple[str, ...]:
    value = attributes.get(_ATTRIBUTE_KEYS["aliases"], ())
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
        return ()
    return _aliases(value)


def _effective_identity_attributes(
    facts: Iterable[Fact],
    person: Person,
    *,
    as_of: datetime | None,
) -> dict[str, Any]:
    """Select only this person's newest effective typed identity facts.

    ``snapshot.facts`` is normally pre-filtered, but the explicit interval check keeps this
    helper safe for hand-built and historical snapshots.  A relative's fact has no route to
    the subject's seed.
    """
    selected: dict[str, Fact] = {}
    for fact in facts:
        if fact.person_id != person.person_id or fact.household_id not in {
            None,
            person.household_id,
        }:
            continue
        if not fact.category.startswith("identity."):
            continue
        if as_of is None:
            if fact.valid_to is not None:
                continue
        elif fact.valid_from > as_of or (fact.valid_to is not None and fact.valid_to <= as_of):
            continue
        attribute = fact.category.removeprefix("identity.")
        if attribute not in _ATTRIBUTE_KEYS:
            continue
        if not fact.source_ref or fact.source_kind not in _SEED_SOURCE_KINDS:
            continue
        if attribute == "birth_date":
            # The outer interval check establishes historical effectiveness. Present this
            # one row as current to the shared provenance/precision verifier without
            # altering its persisted dates.
            effective_fact = fact.model_copy(update={"valid_to": None})
            if verified_birth_date_for(person, (effective_fact,)) is None:
                continue
        elif attribute in {ContactKind.phone.value, ContactKind.email.value}:
            value = fact.body.get("value")
            if not isinstance(value, str):
                continue
            try:
                normalize_contact(ContactKind(attribute), value)
            except ValueError:
                continue
        elif attribute == "aliases":
            aliases = fact.body.get("value")
            if not isinstance(aliases, list) or not all(isinstance(item, str) for item in aliases):
                continue
        current = selected.get(attribute)
        if current is None or (fact.retrieved_at, str(fact.fact_id)) > (
            current.retrieved_at,
            str(current.fact_id),
        ):
            selected[attribute] = fact
    attributes = {attribute: fact.body.get("value") for attribute, fact in selected.items()}
    birth_date_fact = selected.get("birth_date")
    if birth_date_fact is not None:
        attributes["birth_date_precision"] = birth_date_fact.body.get("precision", "exact")
    return attributes


def _seed_extensions(
    person: Person | None,
    attributes: Mapping[str, Any],
) -> dict[str, Any]:
    birth_date, birth_date_precision = _birth_date(attributes)
    return {
        "birth_date": birth_date,
        "birth_date_precision": birth_date_precision,
        "contact_anchors": _contact_anchors(attributes),
        "aliases": _aliases(
            person.name_variants if person is not None else (),
            _attribute_aliases(attributes),
        ),
    }


def _with_note_context(
    seed: ResearchSeed,
    note_context: NoteContextInput | None,
    *,
    household_id: HouseholdId | None = None,
    person_id: PersonId | None = None,
    profile_id: ProfileId | None = None,
    expected_subject: NoteSubject | None = None,
) -> ResearchSeed:
    if note_context is None:
        return seed
    contexts = note_context if isinstance(note_context, tuple) else (note_context,)
    projected = seed
    for context in contexts:
        subject = context.subject
        requested_subject = (
            expected_subject
            if subject.kind is NoteSubjectKind.person and expected_subject is not None
            else subject
        )
        is_historical_owner = subject != requested_subject
        if (
            household_id is not None
            and subject.household_id != household_id
            and not is_historical_owner
        ):
            raise ValueError("note context belongs to another research household")
        if subject.kind is NoteSubjectKind.person:
            if (person_id is None or subject.person_id != person_id) and not is_historical_owner:
                raise ValueError("person note context belongs to another research subject")
            if (
                profile_id is not None
                and subject.effective_profile_id != profile_id
                and not is_historical_owner
            ):
                raise ValueError("person note context belongs to another research profile")
        projected = project_note_context(
            projected,
            context,
            expected_subject=requested_subject,
        ).seed
    return projected


def build_seed(
    seed_file: ManualSeedFile,
    *,
    note_context: NoteContextInput | None = None,
) -> ResearchSeed:
    """Narrow a manual seed file to the only structure that leaves the box.

    Facts and raw note objects stay behind.  A caller may supply an already effective,
    typed ``NoteContextSet``; only its bounded attributed projections can travel.
    """
    person = seed_file.person
    seed = ResearchSeed(
        name=person.name,
        spouse_name=person.spouse_name,
        municipality=person.municipality,
        age_band=person.age_band,
        occupation_hint=person.occupation_hint,
        disambiguators=tuple(person.disambiguators),
        street_address=person.street_address,
        birth_date=person.birth_date,
        birth_date_precision=person.birth_date_precision,
        contact_anchors=tuple(
            ContactAnchor(kind=kind, value=value)
            for kind, value in (
                (ContactKind.phone, person.phone),
                (ContactKind.email, person.email),
            )
            if value is not None
        ),
        aliases=tuple(person.aliases),
    )
    return _with_note_context(seed, note_context)


def seed_from_record(
    record: CanonicalRecord,
    *,
    age_band: str | None = None,
    disambiguators: tuple[Disambiguator, ...] = (),
    note_context: NoteContextInput | None = None,
    expected_note_subject: NoteSubject | None = None,
) -> ResearchSeed:
    """Build a seed from a canonical record (the orchestrator's path).

    Only the whitelisted attribute keys are read. A record carrying spend, visit or folio
    attributes contributes none of them, because nothing looks for them.
    """
    attributes = record.attributes or {}
    primary = select_research_person(record.people)
    name = primary.full_name if primary else record.label
    municipality = record.municipality or str(attributes.get(_ATTRIBUTE_KEYS["municipality"], ""))
    band = age_band or (primary.age_band if primary else None)
    band = band or str(attributes.get(_ATTRIBUTE_KEYS["age_band"], "") or "unknown")
    spouse = attributes.get(_ATTRIBUTE_KEYS["spouse_name"]) or (
        primary.spouse_name if primary else None
    )
    occupation = attributes.get(_ATTRIBUTE_KEYS["occupation_hint"]) or None
    street_address = attributes.get(_ATTRIBUTE_KEYS["street_address"]) or None
    persisted_disambiguators = tuple(
        Disambiguator(value) for value in attributes.get(_ATTRIBUTE_KEYS["disambiguators"], ())
    )
    merged_disambiguators = tuple(dict.fromkeys((*persisted_disambiguators, *disambiguators)))
    seed = ResearchSeed(
        name=name,
        spouse_name=str(spouse) if spouse else None,
        municipality=municipality,
        age_band=band,
        occupation_hint=str(occupation) if occupation else None,
        disambiguators=merged_disambiguators,
        street_address=str(street_address) if street_address else None,
        **_seed_extensions(primary, attributes),
    )
    return _with_note_context(
        seed,
        note_context,
        household_id=record.household_id,
        person_id=primary.person_id if primary is not None else None,
        expected_subject=expected_note_subject,
    )


def seed_from_snapshot(
    snapshot: HouseholdSnapshot,
    *,
    disambiguators: tuple[Disambiguator, ...] = (),
    note_context: NoteContextInput | None = None,
    expected_note_subject: NoteSubject | None = None,
) -> ResearchSeed:
    """Project legacy attributes and explicitly owned, effective identity facts."""
    primary = select_research_person(snapshot.people)
    projected = seed_from_record(
        CanonicalRecord(
            household_id=snapshot.household_id,
            label=snapshot.label,
            people=list(snapshot.people),
            municipality=str(
                snapshot.attributes.get(SeedIdentityAttribute.municipality.value) or ""
            )
            or None,
            attributes={
                key: value
                for key, value in snapshot.attributes.items()
                if key not in {"birth_date", "birth_date_precision", "phone", "email", "aliases"}
            },
        ),
        disambiguators=disambiguators,
    )
    if primary is None:
        return _with_note_context(
            projected,
            note_context,
            household_id=snapshot.household_id,
            expected_subject=expected_note_subject,
        )
    fact_attributes = _effective_identity_attributes(
        snapshot.facts,
        primary,
        as_of=snapshot.as_of,
    )
    # Flattened household attributes do not establish a person owner. The extensions
    # come only from this person's effective facts and attested name variants.
    seed = dataclasses.replace(
        projected,
        **_seed_extensions(primary, fact_attributes),
    )
    return _with_note_context(
        seed,
        note_context,
        household_id=snapshot.household_id,
        person_id=primary.person_id,
        expected_subject=expected_note_subject,
    )


def seed_from_profile(
    snapshot: HouseholdSnapshot,
    profile: PersonProfile,
    *,
    disambiguators: tuple[Disambiguator, ...] = (),
    anchors: Mapping[AnchorClass, ResearchAnchor] | None = None,
    note_context: NoteContextInput | None = None,
    expected_note_subject: NoteSubject | None = None,
) -> ResearchSeed:
    """Build a profiled adult's own narrow research seed.

    The profile holder is the sole subject name. In particular, another profiled adult is
    never supplied as a spouse/relative anchor merely because they share a household: that
    would make the #280 attribution rail a prompt convention instead of a data boundary.
    A spouse value reaches the seed only through an anchor row, whose origin is recorded;
    the function still never reads a co-profiled adult's name from the snapshot.
    Municipality and the holder's already-bucketed age band remain legitimate existing
    anchors. A street address reaches the seed only through its own anchor row (ADR-0029);
    the snapshot's attributes are never read for one here.
    """

    if snapshot.household_id != profile.household_id:
        raise ValueError("profile and snapshot must belong to the same household")
    person = next((item for item in snapshot.people if item.person_id == profile.person_id), None)
    municipality = str(snapshot.attributes.get(SeedIdentityAttribute.municipality.value) or "")
    occupation_hint: str | None = None
    spouse_name: str | None = None
    street_address: str | None = None
    identity_attributes = (
        _effective_identity_attributes(snapshot.facts, person, as_of=snapshot.as_of)
        if person is not None
        else {}
    )
    extensions = _seed_extensions(person, identity_attributes)

    if anchors:
        for anchor_class, anchor in anchors.items():
            if (
                anchor.anchor_class is not anchor_class
                or anchor.profile_id != profile.profile_id
                or anchor.person_id != profile.person_id
                or anchor.household_id != profile.household_id
                or anchor.household_id != snapshot.household_id
            ):
                raise ValueError("research anchor does not belong to the requested profile")
        muni_anchor = anchors.get(AnchorClass.municipality)
        if muni_anchor is not None and muni_anchor.anchor_value_norm != "none":
            municipality = muni_anchor.anchor_value
        occ_anchor = anchors.get(AnchorClass.occupation_hint)
        if occ_anchor is not None and occ_anchor.anchor_value_norm != "none":
            occupation_hint = occ_anchor.anchor_value
        sp_anchor = anchors.get(AnchorClass.spouse_name)
        if sp_anchor is not None and sp_anchor.anchor_value_norm != "none":
            spouse_name = sp_anchor.anchor_value
        addr_anchor = anchors.get(AnchorClass.street_address)
        if addr_anchor is not None and addr_anchor.anchor_value_norm != "none":
            street_address = addr_anchor.anchor_value
        contact_values = list(extensions["contact_anchors"])
        for kind, anchor_class in (
            (ContactKind.phone, AnchorClass.phone),
            (ContactKind.email, AnchorClass.email),
        ):
            contact_anchor = anchors.get(anchor_class)
            if contact_anchor is not None and contact_anchor.anchor_value_norm != "none":
                normalized = normalize_contact(kind, contact_anchor.anchor_value)
                contact_values = [
                    value
                    for value in contact_values
                    if not (
                        value.kind is kind and normalize_contact(kind, value.value) == normalized
                    )
                ]
                contact_values.append(ContactAnchor(kind=kind, value=contact_anchor.anchor_value))
        extensions["contact_anchors"] = tuple(contact_values)
        birth_anchor = anchors.get(AnchorClass.birth_date)
        if birth_anchor is not None and birth_anchor.anchor_value_norm != "none":
            parsed, precision = parse_birth_date(birth_anchor.anchor_value)
            extensions["birth_date"] = parsed
            extensions["birth_date_precision"] = precision
        alias_anchor = anchors.get(AnchorClass.alias)
        if alias_anchor is not None and alias_anchor.anchor_value_norm != "none":
            extensions["aliases"] = _aliases(
                extensions["aliases"],
                (alias_anchor.anchor_value,),
            )

    seed = ResearchSeed(
        name=profile.display_name,
        spouse_name=spouse_name,
        municipality=municipality,
        age_band=person.age_band if person is not None and person.age_band else "unknown",
        occupation_hint=occupation_hint,
        disambiguators=disambiguators,
        street_address=street_address,
        **extensions,
    )
    return _with_note_context(
        seed,
        note_context,
        household_id=profile.household_id,
        person_id=profile.person_id,
        profile_id=profile.profile_id,
        expected_subject=expected_note_subject,
    )


def seed_from_first_party_subject(
    subject: FirstPartySubjectNode,
    *,
    name: str,
    municipality: str,
    age_band: str,
    disambiguators: tuple[Disambiguator, ...] = (),
    note_context: NoteContextInput | None = None,
    expected_note_subject: NoteSubject | None = None,
) -> ResearchSeed:
    """Build a typed seed from a canonical source subject."""
    seed = ResearchSeed(
        name=name,
        spouse_name=None,
        municipality=municipality,
        age_band=age_band,
        occupation_hint=None,
        disambiguators=disambiguators,
    )
    return _with_note_context(
        seed,
        note_context,
        household_id=HouseholdId(subject.provisional_household_id),
        person_id=PersonId(subject.provisional_person_id),
        expected_subject=expected_note_subject,
    )


def with_anchor(seed: ResearchSeed, *, anchor: str, value: str) -> ResearchSeed:
    """Return the seed re-anchored for the one permitted re-run after an AMBIGUOUS park.

    Permits exactly the shared ``AnchorClass`` values. Each new value travels through its
    typed seed field rather than through an unstructured context bag.
    """
    if anchor not in ANCHOR_CLASSES:
        raise ValueError(
            f"{anchor!r} is not a permitted disambiguating anchor; allows {list(ANCHOR_CLASSES)}"
        )
    if anchor == AnchorClass.phone.value:
        return dataclasses.replace(
            seed,
            contact_anchors=(*seed.contact_anchors, ContactAnchor(ContactKind.phone, value)),
        )
    if anchor == AnchorClass.email.value:
        return dataclasses.replace(
            seed,
            contact_anchors=(*seed.contact_anchors, ContactAnchor(ContactKind.email, value)),
        )
    if anchor == AnchorClass.birth_date.value:
        parsed, precision = parse_birth_date(value)
        return dataclasses.replace(
            seed,
            birth_date=parsed,
            birth_date_precision=precision,
        )
    if anchor == AnchorClass.alias.value:
        return dataclasses.replace(seed, aliases=_aliases(seed.aliases, (value,)))
    field = {
        AnchorClass.spouse_name.value: "spouse_name",
        AnchorClass.municipality.value: "municipality",
        AnchorClass.occupation_hint.value: "occupation_hint",
        AnchorClass.street_address.value: "street_address",
    }[anchor]
    return dataclasses.replace(seed, **{field: value})


__all__ = [
    "ANCHOR_CLASSES",
    "build_seed",
    "seed_from_record",
    "seed_from_profile",
    "seed_from_first_party_subject",
    "seed_from_snapshot",
    "with_anchor",
]
