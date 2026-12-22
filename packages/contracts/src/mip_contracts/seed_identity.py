"""Closed persisted identity projection for the seven-field research seed.

Manual seed identity anchors are facts so they retain provenance and supersession history.
This module is the shared vocabulary between ingest, both stores, and research: only current
``operator_seed`` facts in the exact categories below may become snapshot attributes.  An
arbitrary fact, slot, note, graph edge, visit, or spend value therefore has no lookup key by
which it can enter a :class:`~mip_contracts.research.ResearchSeed`. A street address enters
only through its own ``identity.street_address`` category (ADR-0029, issue #589).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date
from types import MappingProxyType
from typing import Any

from .contact import ContactKind, normalize_contact
from .domain import Fact, Person
from .enums import Disambiguator, PersonKind, SeedIdentityAttribute, SourceKind
from .privacy import validate_municipality

IDENTITY_FACT_PREFIX = "identity."

# Public and immutable: producers and consumers share one category/attribute vocabulary.
SEED_IDENTITY_FACT_CATEGORIES = MappingProxyType(
    {attribute: f"{IDENTITY_FACT_PREFIX}{attribute.value}" for attribute in SeedIdentityAttribute}
)
SEED_IDENTITY_ATTRIBUTES_BY_CATEGORY = MappingProxyType(
    {category: attribute for attribute, category in SEED_IDENTITY_FACT_CATEGORIES.items()}
)


def select_research_person(people: Sequence[Person]) -> Person | None:
    """Select the candidate deterministically, with a legacy first-person fallback."""
    ordered = sorted(people, key=lambda person: str(person.person_id))
    return next(
        (person for person in ordered if person.kind is PersonKind.candidate),
        ordered[0] if ordered else None,
    )


def _nonblank(value: Any, *, max_length: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    if not normalized or len(normalized) > max_length:
        return None
    return normalized


def _validated_value(attribute: SeedIdentityAttribute, value: Any) -> Any | None:
    if attribute is SeedIdentityAttribute.municipality:
        candidate = _nonblank(value)
        if candidate is None:
            return None
        try:
            return validate_municipality(candidate, required=True)
        except ValueError:
            return None
    if attribute is SeedIdentityAttribute.disambiguators:
        if not isinstance(value, (list, tuple)):
            return None
        projected: list[str] = []
        for item in value:
            try:
                normalized = Disambiguator(str(item)).value
            except ValueError:
                return None
            if normalized not in projected:
                projected.append(normalized)
        return projected
    if attribute in {SeedIdentityAttribute.phone, SeedIdentityAttribute.email}:
        candidate = _nonblank(value)
        if candidate is None:
            return None
        try:
            normalize_contact(ContactKind(attribute.value), candidate)
        except ValueError:
            return None
        return candidate
    if attribute is SeedIdentityAttribute.birth_date:
        candidate = _nonblank(value)
        if candidate is None:
            return None
        try:
            return date.fromisoformat(candidate).isoformat()
        except ValueError:
            return None
    if attribute is SeedIdentityAttribute.aliases:
        if not isinstance(value, (list, tuple)):
            return None
        aliases: list[str] = []
        for item in value:
            alias = _nonblank(item)
            if alias is None:
                return None
            if alias not in aliases:
                aliases.append(alias)
        return aliases
    return _nonblank(value)


def project_seed_identity_attributes(
    people: Sequence[Person], facts: Iterable[Fact]
) -> dict[str, Any]:
    """Project current operator identity facts for the selected research person.

    Store readers already supply only live/effective facts.  ``valid_to`` is checked again
    so a direct caller cannot accidentally project historical rows.
    """
    primary = select_research_person(people)
    if primary is None:
        return {}
    attributes: dict[str, Any] = {}
    for fact in facts:
        attribute = SEED_IDENTITY_ATTRIBUTES_BY_CATEGORY.get(fact.category)
        if (
            attribute is None
            or fact.valid_to is not None
            or fact.source_kind is not SourceKind.operator_seed
            or fact.person_id != primary.person_id
        ):
            continue
        value = _validated_value(attribute, fact.body.get("value"))
        if value is not None:
            attributes[attribute.value] = value
    return attributes


__all__ = [
    "IDENTITY_FACT_PREFIX",
    "SEED_IDENTITY_ATTRIBUTES_BY_CATEGORY",
    "SEED_IDENTITY_FACT_CATEGORIES",
    "project_seed_identity_attributes",
    "select_research_person",
]
