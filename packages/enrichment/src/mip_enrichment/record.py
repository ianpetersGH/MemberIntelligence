"""Build the canonical record passed to enrichment connectors.

There is exactly one place in this component that builds a
:class:`~mip_contracts.domain.CanonicalRecord`, and it is :func:`build_record`. That is the
whole handoff: connectors consume this minimized record rather than a household snapshot.

**Where the geography comes from.** ``HouseholdSnapshot.attributes`` is the declared home
for applicability attributes (Architecture E.10), but no store populates it today — both
the Postgres store and ``InMemoryStore`` hard-code ``attributes={}``, and an operator's
seeded municipality lands as an ``identity.municipality`` *fact*. So this function reads
the attribute first and falls back to that fact. Without the fallback the second identity
anchor never reaches a connector, and every source that requires two (`12` §2 rule 3 — FEC
most of all) degrades on every household in the system.
"""

from __future__ import annotations

from mip_contracts.domain import CanonicalRecord, HouseholdSnapshot, Person

#: The fact category ``ingest`` writes an operator-seeded municipality to.
MUNICIPALITY_FACT = "identity.municipality"


def _municipality_fact(snapshot: HouseholdSnapshot, kept: list[Person]) -> str | None:
    """The household's municipality, read off its current facts.

    Household-scoped rows (``person_id is None``) always count.

    Current rows only: a superseded municipality (``valid_to`` set) is the address they
    moved *from*, and querying a vendor with it would anchor the identity to the wrong
    place — worse than having no second anchor at all, because a wrong anchor still lets a
    query through.
    """
    allowed = {person.person_id for person in kept}
    for fact in snapshot.facts:
        if fact.category != MUNICIPALITY_FACT or fact.valid_to is not None:
            continue
        if fact.person_id is not None and fact.person_id not in allowed:
            continue
        value = fact.body.get("value")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def build_record(
    snapshot: HouseholdSnapshot, store: object | None = None
) -> tuple[CanonicalRecord | None, list[str]]:
    """The only ``CanonicalRecord`` this component constructs.

    Returns ``(record, excluded_person_ids)``. The record is deliberately thin — enough to
    look a household up, with no behavioural payload: a ``municipality`` and
    ``geo_anchors`` travel. Connectors query by name, municipality and parcel anchor; the
    addresses they return ride on their own values (ADR-0029), not on this record.
    """
    del store
    kept = list(snapshot.people)
    excluded: list[str] = []

    municipality = snapshot.attributes.get("municipality") or _municipality_fact(snapshot, kept)
    record = CanonicalRecord(
        household_id=snapshot.household_id,
        label=snapshot.label,
        people=kept,
        municipality=str(municipality) if municipality else None,
        attributes=dict(snapshot.attributes),
    )
    return record, excluded


__all__ = ["MUNICIPALITY_FACT", "build_record"]
