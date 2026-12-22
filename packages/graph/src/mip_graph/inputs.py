"""Store reads, narrowed into exactly what the builders need.

Kept apart from the builders on purpose: the builders are pure functions over these
dataclasses, which is what makes the rebuild determinism proof cheap to state — same
inputs, byte-identical edge set — and what lets the synthetic co-presence corpus be
tested without a store at all.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from mip_contracts.copresence_input import CoPresenceCorpus
from mip_contracts.domain import Fact, Person, Slot
from mip_contracts.enums import AnchorKind, PersonKind, SlotState, SourceKind
from mip_contracts.first_party import CanonicalEventKind
from mip_contracts.graph_core import GraphSkipReason
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.source_chassis import EvidenceScope

#: Slot names whose CONFIRMED fact names an employer. Both are the ordinary employment
#: slots; ``occupation`` is not in the inventory, so this is the whole vocabulary today
#: and a new employment slot has to be added here deliberately.
EMPLOYMENT_SLOTS: tuple[str, ...] = ("exec_or_founder_role",)

#: Fact provenance a shared-employer edge will rest on. Operator seeds and watch hits are
#: excluded: the spec says deterministic or gate-passed research, and a seed is neither.
EMPLOYER_SOURCE_KINDS: frozenset[SourceKind] = frozenset(
    {
        SourceKind.club_export,
        SourceKind.enrichment,
        SourceKind.person_research,
        SourceKind.llm_research,
    }
)


@dataclass(frozen=True)
class HouseholdInput:
    """One household as the graph sees it."""

    household_id: HouseholdId
    #: The member person who would be named as a possible introducer, if any.
    member_person: PersonId | None
    #: Deterministic residence anchor, if the household has a geocoded one.
    geo: tuple[float, float] | None
    anchor_ref: str | None
    employer_facts: tuple[tuple[str, str], ...] = ()
    """``(fact_id, employer_text)`` for each CONFIRMED, source-backed employment fact."""


@dataclass(frozen=True)
class PartyObservationInput:
    """One canonical ``booking_party`` observation, resolved to a product identity."""

    revision_id: str
    booking_key: str
    subject_node_id: str
    household_id: HouseholdId
    person_id: PersonId | None
    identity_provenance: str


@dataclass(frozen=True)
class ScanInput:
    """One canonical ``scan_observation``. Raw rows never leave this boundary."""

    revision_id: str
    scan_key: str
    media_key: str
    subject_node_id: str | None
    location_key: str
    occurred_at: datetime


@dataclass(frozen=True)
class GraphInputs:
    households: tuple[HouseholdInput, ...] = ()
    party_observations: tuple[PartyObservationInput, ...] = ()
    scans: tuple[ScanInput, ...] = ()
    #: media_key -> person, from the media-mapping facts Phase 9.3 supplies. Empty until
    #: then, which is why co-presence produces nothing outside a fixture corpus.
    media_map: dict[str, PersonId] = field(default_factory=dict)
    person_household: dict[PersonId, HouseholdId] = field(default_factory=dict)
    member_people: frozenset[PersonId] = frozenset()
    #: Skips that happen while *reading* the store rather than while building an edge, such
    #: as a booking-party observation whose subject node has no product assignment.
    collection_skips: tuple[GraphSkipReason, ...] = ()


def _member_person(people: list[Person]) -> PersonId | None:
    """The lowest-ordered member person in a household, or ``None``.

    Deterministic by person id rather than "first in the snapshot", because snapshot
    order is a store detail and a tie's introducer must not depend on it.
    """

    members = sorted(person.person_id for person in people if person.kind is PersonKind.member)
    return members[0] if members else None


def _employer_facts(slots: list[Slot], facts: list[Fact]) -> tuple[tuple[str, str], ...]:
    by_id = {fact.fact_id: fact for fact in facts}
    out: list[tuple[str, str]] = []
    for slot in sorted(slots, key=lambda item: item.slot_name):
        if slot.slot_name not in EMPLOYMENT_SLOTS or slot.state is not SlotState.CONFIRMED:
            continue
        if slot.fact_ref is None:
            continue
        fact = by_id.get(slot.fact_ref)
        if fact is None or fact.source_kind not in EMPLOYER_SOURCE_KINDS:
            continue
        text = _first_text(fact.body)
        if text:
            out.append((str(fact.fact_id), text))
    return tuple(out)


def _first_text(body: dict[str, Any]) -> str:
    for key in sorted(body):
        value = body[key]
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def collect_inputs(store: Any, *, as_of: datetime, scope: EvidenceScope) -> GraphInputs:
    """Read the store once and hand the builders plain data.

    Every read here is a read: nothing in this module writes, and nothing decides what an
    edge is. A household missing an anchor, a person, or an employment fact simply
    contributes less input — the builders turn that into a counted skip, never a default.
    """

    households: list[HouseholdInput] = []
    person_household: dict[PersonId, HouseholdId] = {}
    member_people: set[PersonId] = set()
    skips: list[GraphSkipReason] = []

    anchor_rows, _stamp = store.read_anchor_index()
    geo_by_household: dict[HouseholdId, tuple[tuple[float, float], str]] = {}
    for row in sorted(
        anchor_rows, key=lambda item: (str(item.household_id or ""), str(item.person_id))
    ):
        if row.anchor_kind is not AnchorKind.residence_geo or row.geo is None:
            continue
        if row.household_id is None or row.stale:
            continue
        geo_by_household.setdefault(
            row.household_id,
            ((float(row.geo[0]), float(row.geo[1])), f"anchor:{row.person_id}:residence_geo"),
        )

    for household_id in sorted(store.list_households()):
        snapshot = store.snapshot(household_id, as_of)
        for person in snapshot.people:
            person_household[person.person_id] = household_id
            if person.kind is PersonKind.member:
                member_people.add(person.person_id)
        anchor = geo_by_household.get(household_id)
        households.append(
            HouseholdInput(
                household_id=household_id,
                member_person=_member_person(snapshot.people),
                geo=anchor[0] if anchor else None,
                anchor_ref=anchor[1] if anchor else None,
                employer_facts=_employer_facts(snapshot.slots, snapshot.facts),
            )
        )

    party, party_skips = _collect_party(store, as_of=as_of, scope=scope)
    scans = _collect_scans(store, as_of=as_of, scope=scope)
    return GraphInputs(
        households=tuple(households),
        party_observations=party,
        scans=scans,
        media_map={},
        person_household=person_household,
        member_people=frozenset(member_people),
        collection_skips=tuple(skips) + party_skips,
    )


def _collect_party(
    store: Any, *, as_of: datetime, scope: EvidenceScope
) -> tuple[tuple[PartyObservationInput, ...], tuple[GraphSkipReason, ...]]:
    """Booking-party observations, resolved through *source-given* assignments only.

    An observation whose subject node has no product assignment is dropped here rather
    than guessed at: cross-source linking is Phase 8.15's authority and this subphase
    explicitly does not borrow it. The drop is *counted* — silently returning fewer
    observations would make an absent party edge indistinguishable from a party that
    never happened.
    """

    revisions = store.canonical_revisions_by_kind(CanonicalEventKind.booking_party, scope, as_of)
    out: list[PartyObservationInput] = []
    skips: list[GraphSkipReason] = []
    for revision in sorted(revisions, key=lambda item: item.revision_id):
        body = revision.body
        assignment = store.first_party_assignment(body.subject_node_id)
        if assignment is None:
            skips.append(GraphSkipReason.party_link_incomplete)
            continue
        household = HouseholdId(assignment.product_household_id)
        person = PersonId(assignment.product_person_id)
        out.append(
            PartyObservationInput(
                revision_id=revision.revision_id,
                booking_key=body.booking_key,
                subject_node_id=body.subject_node_id,
                household_id=household,
                person_id=person,
                identity_provenance=assignment.assignment_id,
            )
        )
    return tuple(out), tuple(skips)


def _collect_scans(store: Any, *, as_of: datetime, scope: EvidenceScope) -> tuple[ScanInput, ...]:
    revisions = store.canonical_revisions_by_kind(CanonicalEventKind.scan_observation, scope, as_of)
    return tuple(
        ScanInput(
            revision_id=revision.revision_id,
            scan_key=revision.body.scan_key,
            media_key=revision.body.media_key,
            subject_node_id=revision.body.subject_node_id,
            location_key=revision.body.location_key,
            occurred_at=revision.body.occurred_at,
        )
        for revision in sorted(revisions, key=lambda item: item.revision_id)
    )


def graph_inputs_from_copresence_corpus(
    corpus: CoPresenceCorpus, *, base: GraphInputs
) -> GraphInputs:
    """Fill ``scans`` and ``media_map`` on ``base`` from a labelled input corpus.

    ``base`` supplies everything this contract does not know about — households,
    ``person_household``, ``member_people`` — and is otherwise returned unchanged; only
    ``scans``, ``media_map`` and ``collection_skips`` are replaced.

    Two things happen here that the algorithm in :mod:`mip_graph.copresence` does not do
    on its own, because neither is its job:

    * **Event dedup.** Two :class:`~mip_contracts.copresence_input.CoPresenceScanRecord`
      rows sharing one ``scan_key`` describe one underlying scan, not two — a retry or a
      re-exported window, not a second visit. Only the lexicographically first
      ``revision_ref`` for that ``scan_key`` survives; the rest never reach the engine to
      be bucketed, so a retransmission cannot manufacture a second co-presence bucket or
      inflate a pair's distinct-day count.
    * **Transferable exclusion before resolution.** A medium a source marks
      ``transferable=True`` is dropped from ``media_map`` here, before
      :func:`mip_graph.copresence.resolve_media` runs, and counted as
      ``GraphSkipReason.media_transferable`` — rather than left to fall through as an
      ordinary ``media_unresolved`` miss, which would erase the distinction between "we
      know whose card this is, and it travels" and "we have no idea whose this is".

    ``label == "live"`` changes nothing here: scope is asserted by the caller of the
    engine, never by this adapter, and a fixture-scope rebuild stays fixture-scoped even
    with a live-labelled corpus in hand
    (``test_a_fixture_scope_rebuild_stays_fixture_scoped_even_with_every_gate_open``).
    """

    deduped: dict[str, Any] = {}
    for record in sorted(corpus.records, key=lambda item: (item.scan_key, item.revision_ref)):
        deduped.setdefault(record.scan_key, record)

    resolutions = {resolution.media_key: resolution for resolution in corpus.resolutions}

    media_map: dict[str, PersonId] = {}
    for resolution in corpus.resolutions:
        if resolution.transferable or resolution.person_id is None:
            continue
        media_map[resolution.media_key] = resolution.person_id

    skips: list[GraphSkipReason] = []
    scans: list[ScanInput] = []
    for record in sorted(deduped.values(), key=lambda item: (item.occurred_at, item.scan_key)):
        record_resolution = resolutions.get(record.media_key)
        if record_resolution is not None and record_resolution.transferable:
            skips.append(GraphSkipReason.media_transferable)
        scans.append(
            ScanInput(
                revision_id=record.revision_ref,
                scan_key=record.scan_key,
                media_key=record.media_key,
                subject_node_id=None,
                location_key=record.location_key,
                occurred_at=record.occurred_at,
            )
        )

    return replace(
        base,
        scans=tuple(scans),
        media_map={**base.media_map, **media_map},
        collection_skips=base.collection_skips + tuple(skips),
    )


__all__ = [
    "EMPLOYER_SOURCE_KINDS",
    "EMPLOYMENT_SLOTS",
    "GraphInputs",
    "HouseholdInput",
    "PartyObservationInput",
    "ScanInput",
    "collect_inputs",
    "graph_inputs_from_copresence_corpus",
]
