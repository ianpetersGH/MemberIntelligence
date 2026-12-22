"""The three always-on core signals: neighbour proximity, shared employer, booking party.

Pure functions over :mod:`mip_graph.inputs` dataclasses. Each returns edges plus a list
of named skip reasons; nothing here reads a store, writes one, or raises on bad input.
A skip is a counted fact about the rebuild, not an error and not a weak negative — an
undetected tie stays UNKNOWN (F4.4, F5.4).
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import asin, cos, radians, sin, sqrt

from pydantic import ValidationError

from mip_contracts.config import GraphConfig
from mip_contracts.graph_core import (
    NEIGHBOR_DISTANCE_ROUNDING_METERS,
    GraphCoreEdge,
    GraphEndpoint,
    GraphEndpointKind,
    GraphSignalKind,
    GraphSkipReason,
    HouseholdPartyEvidence,
    NeighborBand,
    NeighborEvidence,
    SharedEmployerEvidence,
    canonical_endpoints,
    graph_edge_id,
)

from .inputs import GraphInputs, HouseholdInput, PartyObservationInput

#: Corporate-form words dropped before an employer name is compared. Two records that
#: differ only by "Inc." are the same employer; two that differ by a word not on this
#: list are not, and the graph declines to guess.
_EMPLOYER_STOPWORDS = frozenset(
    {
        "inc",
        "incorporated",
        "llc",
        "llp",
        "lp",
        "ltd",
        "limited",
        "co",
        "corp",
        "corporation",
        "company",
        "group",
        "holdings",
        "partners",
        "the",
    }
)


def haversine_meters(first: tuple[float, float], second: tuple[float, float]) -> float:
    lat1, lon1 = map(radians, first)
    lat2, lon2 = map(radians, second)
    inner = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 6_371_000 * 2 * asin(sqrt(inner))


def normalize_employer(value: str) -> str:
    """Casefold, strip accents and punctuation, drop corporate-form words.

    Returns ``""`` when nothing survives, which the builder counts as
    ``employer_unnormalizable`` rather than matching every such record to every other.
    """

    stripped = "".join(
        char for char in unicodedata.normalize("NFKD", value) if not unicodedata.combining(char)
    )
    tokens = [
        token
        for token in re.sub(r"[^\w\s]", " ", stripped).casefold().split()
        if token not in _EMPLOYER_STOPWORDS
    ]
    return " ".join(tokens)


#: Named so the evidence records *which* normalisation produced the match. Bumping the
#: rule id is what makes an old edge's evidence legible after the rule changes.
EMPLOYER_NORMALIZATION_RULE = "employer-normalization-v1"


def employer_hash(normalized: str) -> str:
    return hashlib.sha256(normalized.encode()).hexdigest()


def band_for(distance: float, config: GraphConfig) -> NeighborBand | None:
    if distance <= config.same_street_meters:
        return NeighborBand.same_street
    if distance <= config.half_mile_meters:
        return NeighborBand.within_half_mile
    if distance <= config.two_mile_meters:
        return NeighborBand.within_two_miles
    return None


def _endpoint(household: HouseholdInput, *, member_people: frozenset) -> GraphEndpoint:
    """A person endpoint when the household has a member to name, else a household one.

    This is what makes a neighbour edge usable as a referral route: the far endpoint of a
    member household resolves to the member who could make the introduction, and a
    candidate household with no member simply stays a household reference.
    """

    if household.member_person is not None and household.member_person in member_people:
        return GraphEndpoint(
            endpoint_kind=GraphEndpointKind.person,
            household_id=household.household_id,
            person_id=household.member_person,
            is_member=True,
            identity_provenance=f"household-roster:{household.household_id}",
        )
    return GraphEndpoint(
        endpoint_kind=GraphEndpointKind.household,
        household_id=household.household_id,
        is_member=False,
        identity_provenance=f"household:{household.household_id}",
    )


@contextmanager
def skip_on_invalid(
    skips: list[GraphSkipReason], reason: GraphSkipReason = GraphSkipReason.evidence_refused
) -> Iterator[None]:
    """Count a named skip if the edge's own contracts refuse it, and carry on.

    Spec §9: an input that fails validation skips that edge with a counted reason. It never
    aborts the rebuild and never fabricates a default. A validator firing here is the rail
    working — an anchor reference carrying a precise coordinate, say — and the correct
    response is one fewer edge, not a dead nightly job.
    """

    try:
        yield
    except ValidationError:
        skips.append(reason)


def build_neighbor_edges(
    inputs: GraphInputs,
    *,
    config: GraphConfig,
    as_of: datetime,
    rebuild_version: str,
) -> tuple[list[GraphCoreEdge], list[GraphSkipReason]]:
    """Banded proximity between geocoded households: a band and a coarse distance, never a
    precise coordinate."""

    edges: list[GraphCoreEdge] = []
    skips: list[GraphSkipReason] = []
    usable = []
    for household in inputs.households:
        if household.geo is None or household.anchor_ref is None:
            skips.append(GraphSkipReason.anchor_missing)
            continue
        usable.append(household)

    ttl = timedelta(days=config.ttl_days[GraphSignalKind.neighbor_proximity])
    for index, first in enumerate(usable):
        for second in usable[index + 1 :]:
            assert first.geo is not None and second.geo is not None
            distance = haversine_meters(first.geo, second.geo)
            band = band_for(distance, config)
            if band is None:
                # Not a skip. Two households in different valleys are the ordinary case,
                # and counting the ordinary case grows the receipt with the square of the
                # household count to report a number nobody can act on.
                continue
            end_a, end_b = canonical_endpoints(
                _endpoint(first, member_people=inputs.member_people),
                _endpoint(second, member_people=inputs.member_people),
            )
            if not (end_a.is_member or end_b.is_member):
                skips.append(GraphSkipReason.no_member_endpoint)
                continue
            rounded = (
                round(distance / NEIGHBOR_DISTANCE_ROUNDING_METERS)
                * NEIGHBOR_DISTANCE_ROUNDING_METERS
            )
            anchor_refs = tuple(sorted((str(first.anchor_ref), str(second.anchor_ref))))
            with skip_on_invalid(skips):
                edges.append(
                    GraphCoreEdge(
                        edge_id=graph_edge_id(
                            signal_kind=GraphSignalKind.neighbor_proximity,
                            endpoint_a=end_a,
                            endpoint_b=end_b,
                            evidence_key=band.value,
                        ),
                        signal_kind=GraphSignalKind.neighbor_proximity,
                        endpoint_a=end_a,
                        endpoint_b=end_b,
                        evidence=NeighborEvidence(
                            band=band, distance_meters=rounded, anchor_refs=anchor_refs
                        ),
                        strength=config.band_strength[band],
                        as_of=as_of,
                        expires_at=as_of + ttl,
                        source_records=anchor_refs,
                        rebuild_version=rebuild_version,
                    )
                )
    return edges, skips


def build_employer_edges(
    inputs: GraphInputs,
    *,
    config: GraphConfig,
    as_of: datetime,
    rebuild_version: str,
) -> tuple[list[GraphCoreEdge], list[GraphSkipReason]]:
    """Equality of normalised employer over CONFIRMED, source-backed employment facts."""

    skips: list[GraphSkipReason] = []
    by_employer: dict[str, list[tuple[HouseholdInput, str]]] = defaultdict(list)
    for household in inputs.households:
        if not household.employer_facts:
            skips.append(GraphSkipReason.employment_not_confirmed)
            continue
        for fact_id, raw in household.employer_facts:
            normalized = normalize_employer(raw)
            if not normalized:
                skips.append(GraphSkipReason.employer_unnormalizable)
                continue
            by_employer[normalized].append((household, fact_id))

    ttl = timedelta(days=config.ttl_days[GraphSignalKind.shared_employer])
    edges: list[GraphCoreEdge] = []
    for normalized in sorted(by_employer):
        rows = sorted(by_employer[normalized], key=lambda row: str(row[0].household_id))
        for index, (first, first_fact) in enumerate(rows):
            for second, second_fact in rows[index + 1 :]:
                if first.household_id == second.household_id:
                    skips.append(GraphSkipReason.self_pair)
                    continue
                end_a, end_b = canonical_endpoints(
                    _endpoint(first, member_people=inputs.member_people),
                    _endpoint(second, member_people=inputs.member_people),
                )
                if not (end_a.is_member or end_b.is_member):
                    skips.append(GraphSkipReason.no_member_endpoint)
                    continue
                digest = employer_hash(normalized)
                fact_refs = tuple(sorted((first_fact, second_fact)))
                with skip_on_invalid(skips):
                    edges.append(
                        GraphCoreEdge(
                            edge_id=graph_edge_id(
                                signal_kind=GraphSignalKind.shared_employer,
                                endpoint_a=end_a,
                                endpoint_b=end_b,
                                evidence_key=digest,
                            ),
                            signal_kind=GraphSignalKind.shared_employer,
                            endpoint_a=end_a,
                            endpoint_b=end_b,
                            evidence=SharedEmployerEvidence(
                                normalized_employer_hash=digest,
                                normalization_rule=EMPLOYER_NORMALIZATION_RULE,
                                fact_refs=fact_refs,
                            ),
                            strength=config.shared_employer_strength,
                            as_of=as_of,
                            expires_at=as_of + ttl,
                            source_records=fact_refs,
                            rebuild_version=rebuild_version,
                        )
                    )
    return edges, skips


def build_party_edges(
    inputs: GraphInputs,
    *,
    config: GraphConfig,
    as_of: datetime,
    rebuild_version: str,
) -> tuple[list[GraphCoreEdge], list[GraphSkipReason]]:
    """Source-declared shared-party membership. It merges nothing and asserts nothing."""

    skips: list[GraphSkipReason] = []
    by_booking: dict[str, list[PartyObservationInput]] = defaultdict(list)
    for observation in inputs.party_observations:
        if observation.person_id is None:
            skips.append(GraphSkipReason.party_link_incomplete)
            continue
        by_booking[observation.booking_key].append(observation)

    pairs: dict[tuple[str, str], _PartyPair] = {}
    for booking_key in sorted(by_booking):
        attendees = sorted(by_booking[booking_key], key=lambda row: str(row.person_id))
        for index, first in enumerate(attendees):
            for second in attendees[index + 1 :]:
                if first.household_id == second.household_id:
                    skips.append(GraphSkipReason.self_pair)
                    continue
                key = (str(first.person_id), str(second.person_id))
                pair = pairs.setdefault(key, _PartyPair(first=first, second=second))
                pair.booking_keys.add(booking_key)
                pair.revision_refs.update({first.revision_id, second.revision_id})

    ttl = timedelta(days=config.ttl_days[GraphSignalKind.household_party])
    edges: list[GraphCoreEdge] = []
    for key in sorted(pairs):
        pair = pairs[key]
        end_a, end_b = canonical_endpoints(
            _party_endpoint(pair.first, inputs), _party_endpoint(pair.second, inputs)
        )
        if not (end_a.is_member or end_b.is_member):
            skips.append(GraphSkipReason.no_member_endpoint)
            continue
        bookings = pair.booking_keys
        refs = tuple(sorted(pair.revision_refs))
        if len(refs) < 2:
            # Two attendees of one booking are two canonical observations. One reference
            # for a pair means the source's own party rows collided; the edge is skipped
            # rather than propped up with a duplicated reference.
            skips.append(GraphSkipReason.party_link_incomplete)
            continue
        links = len(bookings)
        strength = min(config.party_strength_cap, config.party_strength_per_link * links)
        with skip_on_invalid(skips):
            edges.append(
                GraphCoreEdge(
                    edge_id=graph_edge_id(
                        signal_kind=GraphSignalKind.household_party,
                        endpoint_a=end_a,
                        endpoint_b=end_b,
                        evidence_key="|".join(sorted(bookings)),
                    ),
                    signal_kind=GraphSignalKind.household_party,
                    endpoint_a=end_a,
                    endpoint_b=end_b,
                    evidence=HouseholdPartyEvidence(
                        booking_keys=tuple(sorted(bookings)),
                        canonical_event_refs=refs,
                        party_links=links,
                    ),
                    strength=strength,
                    as_of=as_of,
                    expires_at=as_of + ttl,
                    source_records=refs,
                    rebuild_version=rebuild_version,
                )
            )
    return edges, skips


@dataclass
class _PartyPair:
    """Accumulator for one pair of attendees across every booking they share."""

    first: PartyObservationInput
    second: PartyObservationInput
    booking_keys: set[str] = field(default_factory=set)
    revision_refs: set[str] = field(default_factory=set)


def _party_endpoint(observation: PartyObservationInput, inputs: GraphInputs) -> GraphEndpoint:
    assert observation.person_id is not None
    return GraphEndpoint(
        endpoint_kind=GraphEndpointKind.person,
        household_id=observation.household_id,
        person_id=observation.person_id,
        is_member=observation.person_id in inputs.member_people,
        identity_provenance=observation.identity_provenance,
    )


__all__ = [
    "EMPLOYER_NORMALIZATION_RULE",
    "band_for",
    "build_employer_edges",
    "build_neighbor_edges",
    "build_party_edges",
    "employer_hash",
    "haversine_meters",
    "normalize_employer",
    "skip_on_invalid",
]
