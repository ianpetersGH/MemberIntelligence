"""The full RFID co-presence algorithm, built now and gated shut.

Phase 9.3 activation is meant to be a gate flip rather than a build, so every step the
spec names is implemented here: media resolution with unresolved and transferable media
excluded, time/location pairing, congestion normalisation against gate x time-bucket base
rates, a persistence floor across distinct days, and cross-season weighting.

Nothing in this module reaches production on its own. The engine only runs it for a
fixture-scoped corpus unless the ``access_rfid`` capability is active with all four gates
affirmative, the store refuses a production-scoped co-presence write while any gate is
false — in the database, not only in Python — and the read paths drop co-presence edges
entirely while the capability is inactive. Three independent layers, because a
synthetic-proof algorithm reaching a real render is the failure this subphase is most
able to cause.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from mip_contracts.config import GraphConfig
from mip_contracts.graph_core import (
    CoPresenceEvidence,
    GraphCoreEdge,
    GraphEndpoint,
    GraphEndpointKind,
    GraphSignalKind,
    GraphSkipReason,
    canonical_endpoints,
    graph_edge_id,
)
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.source_chassis import EvidenceScope

from .inputs import GraphInputs, ScanInput
from .signals import skip_on_invalid

#: Northern-hemisphere ski seasons, named by the year the season *opened*. A season is
#: the recurrence unit the spec weights on, so it has to be a stated rule rather than a
#: calendar year: December and the following March belong to one season, not two.
SEASON_START_MONTH = 7


def season_of(moment: datetime) -> str:
    year = moment.year if moment.month >= SEASON_START_MONTH else moment.year - 1
    return f"{year}-{year + 1}"


@dataclass(frozen=True)
class ResolvedScan:
    """A scan that resolved to exactly one person. Unresolved media never gets here."""

    person_id: PersonId
    location_key: str
    occurred_at: datetime
    scan_ref: str


def resolve_media(
    inputs: GraphInputs, *, config: GraphConfig
) -> tuple[list[ResolvedScan], list[GraphSkipReason]]:
    """``media_key -> person``, excluding unresolved and transferable media (F5.4).

    A medium is transferable when its key carries a configured marker (a guest card, a
    loaner, a household pass). Sharing means the medium is not evidence about a person,
    so it cannot create a person edge — the point of the rule is that a phantom edge is
    worse than a missing one.
    """

    skips: list[GraphSkipReason] = []
    resolved: list[ResolvedScan] = []
    markers = tuple(marker.casefold() for marker in config.transferable_media_markers)
    for scan in sorted(inputs.scans, key=lambda item: (item.occurred_at, item.scan_key)):
        folded = scan.media_key.casefold()
        if any(marker in folded for marker in markers):
            skips.append(GraphSkipReason.media_transferable)
            continue
        person = inputs.media_map.get(scan.media_key)
        if person is None:
            skips.append(GraphSkipReason.media_unresolved)
            continue
        resolved.append(
            ResolvedScan(
                person_id=person,
                location_key=scan.location_key,
                occurred_at=scan.occurred_at,
                scan_ref=scan.revision_id,
            )
        )
    return resolved, skips


@dataclass(frozen=True)
class _Bucket:
    """One gate x time-bucket, the unit congestion is measured in."""

    location_key: str
    bucket: int


def _bucket_of(scan: ResolvedScan, *, window: timedelta) -> _Bucket:
    seconds = int(scan.occurred_at.timestamp())
    return _Bucket(scan.location_key, seconds // int(window.total_seconds()))


@dataclass
class _PairState:
    """One pair's accumulated co-presence. ``co_scans`` counts shared buckets."""

    co_scans: int = 0
    days: set[str] = field(default_factory=set)
    seasons: set[str] = field(default_factory=set)
    refs: set[str] = field(default_factory=set)


def pair_scans(
    scans: list[ResolvedScan], *, config: GraphConfig
) -> tuple[dict[tuple[str, str], _PairState], dict[PersonId, int], int]:
    """Co-scan counts per pair, plus each person's bucket presence and the bucket total.

    Two people are paired when they scan the same ``location_key`` inside the same
    window. Bucketing rather than sliding-window pairing is deliberate: it makes the
    denominator of the congestion correction a real, countable quantity — how many
    buckets each person appeared in — instead of an estimate.
    """

    window = timedelta(seconds=config.copresence_window_seconds)
    occupancy: dict[_Bucket, dict[PersonId, list[ResolvedScan]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for scan in scans:
        occupancy[_bucket_of(scan, window=window)][scan.person_id].append(scan)

    pairs: dict[tuple[str, str], _PairState] = {}
    person_buckets: dict[PersonId, int] = defaultdict(int)
    total_buckets = 0
    for bucket in sorted(occupancy, key=lambda item: (item.location_key, item.bucket)):
        present = occupancy[bucket]
        total_buckets += 1
        for person in present:
            person_buckets[person] += 1
        people = sorted(present, key=str)
        for index, first in enumerate(people):
            for second in people[index + 1 :]:
                key = (str(first), str(second))
                state = pairs.setdefault(key, _PairState())
                state.co_scans += 1
                for scan in present[first] + present[second]:
                    state.days.add(scan.occurred_at.date().isoformat())
                    state.seasons.add(season_of(scan.occurred_at))
                    state.refs.add(scan.scan_ref)
    return pairs, dict(person_buckets), total_buckets


def lift_for(
    co_buckets: int,
    first_buckets: int,
    second_buckets: int,
    total_buckets: int,
) -> float:
    """PMI-style lift: observed co-occurrence over what independence would predict.

    ``P(a,b) / (P(a) * P(b))``. A pair that only ever meets because the gate is busy has
    a lift near 1.0 and is refused; a pair that meets far more than their individual
    traffic explains is what an edge is supposed to mean. This is the step that stops a
    naive co-scan count from wiring the whole mountain together on a powder day.
    """

    if not (total_buckets and first_buckets and second_buckets):
        return 0.0
    joint = co_buckets / total_buckets
    independent = (first_buckets / total_buckets) * (second_buckets / total_buckets)
    if independent <= 0:
        return 0.0
    return joint / independent


def build_copresence_edges(
    inputs: GraphInputs,
    *,
    config: GraphConfig,
    as_of: datetime,
    rebuild_version: str,
    scope: EvidenceScope,
) -> tuple[list[GraphCoreEdge], list[GraphSkipReason]]:
    """The full algorithm: resolve, pair, normalise congestion, require persistence."""

    resolved, skips = resolve_media(inputs, config=config)
    pairs, person_buckets, total_buckets = pair_scans(resolved, config=config)
    ttl = timedelta(days=config.ttl_days[GraphSignalKind.rfid_copresence])
    edges: list[GraphCoreEdge] = []

    for key in sorted(pairs):
        state = pairs[key]
        first, second = PersonId(key[0]), PersonId(key[1])
        if len(state.days) < config.copresence_min_distinct_days:
            skips.append(GraphSkipReason.copresence_below_persistence)
            continue
        lift = lift_for(
            state.co_scans,
            person_buckets.get(first, 0),
            person_buckets.get(second, 0),
            total_buckets,
        )
        if lift < config.copresence_min_lift:
            skips.append(GraphSkipReason.copresence_below_lift)
            continue
        first_household = inputs.person_household.get(first)
        second_household = inputs.person_household.get(second)
        if first_household is None or second_household is None:
            skips.append(GraphSkipReason.endpoint_unresolvable)
            continue
        if first_household == second_household:
            skips.append(GraphSkipReason.self_pair)
            continue
        end_a, end_b = canonical_endpoints(
            _person_endpoint(first, first_household, inputs),
            _person_endpoint(second, second_household, inputs),
        )
        if not (end_a.is_member or end_b.is_member):
            skips.append(GraphSkipReason.no_member_endpoint)
            continue
        seasons = tuple(sorted(state.seasons))
        persistence = _persistence(state, config)
        strength = min(1.0, _normalized_lift(lift, config) * persistence)
        refs = tuple(sorted(state.refs))
        with skip_on_invalid(skips):
            edges.append(
                GraphCoreEdge(
                    edge_id=graph_edge_id(
                        signal_kind=GraphSignalKind.rfid_copresence,
                        endpoint_a=end_a,
                        endpoint_b=end_b,
                        evidence_key="|".join(seasons),
                    ),
                    signal_kind=GraphSignalKind.rfid_copresence,
                    endpoint_a=end_a,
                    endpoint_b=end_b,
                    evidence=CoPresenceEvidence(
                        co_scans=state.co_scans,
                        distinct_days=len(state.days),
                        seasons=seasons,
                        lift=lift,
                        scan_refs=refs,
                    ),
                    strength=strength,
                    as_of=as_of,
                    expires_at=as_of + ttl,
                    source_records=refs,
                    rebuild_version=rebuild_version,
                    scope=scope,
                )
            )
    return edges, skips


def _normalized_lift(lift: float, config: GraphConfig) -> float:
    """Squash lift into ``[0, 1]``, anchored on the configured floor.

    A pair exactly at the floor contributes nothing on its own; strength grows with how
    far past the floor the pair sits and saturates, so one freak week cannot produce a
    maximum-strength tie.
    """

    excess = max(0.0, lift - config.copresence_min_lift)
    return excess / (excess + config.copresence_min_lift)


def _persistence(state: _PairState, config: GraphConfig) -> float:
    """Distinct days above the floor, weighted once for cross-season recurrence."""

    days = len(state.days)
    floor = config.copresence_min_distinct_days
    base = min(1.0, days / (floor * 2))
    if len(state.seasons) >= 2:
        base *= config.copresence_cross_season_multiplier
    return min(1.0, base)


def _person_endpoint(
    person: PersonId, household: HouseholdId, inputs: GraphInputs
) -> GraphEndpoint:
    return GraphEndpoint(
        endpoint_kind=GraphEndpointKind.person,
        household_id=household,
        person_id=person,
        is_member=person in inputs.member_people,
        identity_provenance=f"media-map:{person}",
    )


__all__ = [
    "SEASON_START_MONTH",
    "ResolvedScan",
    "ScanInput",
    "build_copresence_edges",
    "lift_for",
    "pair_scans",
    "resolve_media",
    "season_of",
]
