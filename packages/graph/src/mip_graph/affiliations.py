"""Build durable, sourced temporal affiliation paths (issue #257 S6).

This module is deliberately an integration layer.  The contracts package owns edge
projection, interval semantics, overlap classification and path derivation; the store
owns the leased replace-set commit and history.  The engine reads the current corpus,
passes it through those contracts, annotates paths that coincide with the existing
graph substrate, and records a deterministic receipt.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

from mip_contracts.affiliation import (
    AFFILIATION_PATH_RULE_VERSION,
    AffiliationEdge,
    AffiliationEdgeStatus,
    AffiliationOrganizationKind,
    AffiliationPath,
    AffiliationRebuildReceipt,
    AffiliationSkip,
    AffiliationSkipReason,
    affiliation_path_set_checksum,
)
from mip_contracts.affiliation_projection import (
    dedupe_edges,
    derive_paths,
    education_affiliation_edges,
    role_affiliation_edges,
    role_affiliation_kind,
)
from mip_contracts.config import AffiliationConfig, AppConfig
from mip_contracts.education import EducationRecordDetail
from mip_contracts.enums import PersonKind
from mip_contracts.graph_core import (
    GraphCoreEdge,
    GraphEndpoint,
    GraphSignalKind,
    SharedEmployerEvidence,
)
from mip_contracts.ids import PersonId
from mip_contracts.roles import RoleRecordDetail

from .signals import employer_hash, normalize_employer


def rebuild_version_for(as_of: datetime) -> str:
    """Return the reproducible identity of one affiliation rebuild instant."""

    return f"affiliation-rebuild-{as_of.astimezone(UTC):%Y%m%dT%H%M%S}Z"


def _aliases_by_kind(rows: tuple[Any, ...]) -> dict[AffiliationOrganizationKind, dict[str, str]]:
    """Keep the store's kind-scoped alias identity intact.

    Alias keys may legitimately exist in more than one organization namespace.  A flat
    map would let a school alias rewrite an employer (or vice versa), so the integration
    boundary preserves the store primary key's ``(kind, alias)`` shape.
    """

    aliases: dict[AffiliationOrganizationKind, dict[str, str]] = defaultdict(dict)
    for row in rows:
        kind = AffiliationOrganizationKind(row.organization_kind)
        aliases[kind][row.alias_key] = row.canonical_key
    return aliases


def _role_edges(
    records: tuple[Any, ...],
    *,
    aliases: dict[AffiliationOrganizationKind, dict[str, str]],
    as_of: datetime,
) -> list[AffiliationEdge]:
    """Invoke S5 with the alias namespace belonging to each role kind."""

    grouped: dict[AffiliationOrganizationKind, list[Any]] = defaultdict(list)
    for record in records:
        detail = record.detail
        if not isinstance(detail, RoleRecordDetail):
            continue
        kind = role_affiliation_kind(
            detail.subtype,
            subject_attribution=record.subject_attribution,
        )
        if kind is not None:
            grouped[kind].append(record)

    edges: list[AffiliationEdge] = []
    for kind in sorted(grouped, key=lambda item: item.value):
        edges.extend(
            role_affiliation_edges(
                grouped[kind],
                aliases=aliases.get(kind, {}),
                as_of=as_of,
                rule_version=AFFILIATION_PATH_RULE_VERSION,
            )
        )
    return edges


def _endpoint_matches(
    endpoint: GraphEndpoint,
    *,
    household_id: str,
    person_id: PersonId,
) -> bool:
    if str(endpoint.household_id) != household_id:
        return False
    return endpoint.person_id is None or endpoint.person_id == person_id


def _coincident_graph_edge_ids(
    path: AffiliationPath,
    graph_edges: tuple[GraphCoreEdge, ...],
) -> tuple[str, ...]:
    """Find existing shared-employer rows describing the same household pair.

    The graph's candidate endpoint is household-scoped, while its member endpoint names
    the member person.  We therefore require the exact two households, require each
    present person id to match, and require the graph's one-way hash of its normalized
    employer to equal the hash reproduced from the path's sourced organization name.
    Anything less remains two independent leads rather than an asserted coincidence.
    """

    if path.organization_kind is not AffiliationOrganizationKind.employer:
        return ()
    normalized = normalize_employer(path.organization_name)
    if not normalized:
        return ()
    expected_hash = employer_hash(normalized)
    found: list[str] = []
    for edge in graph_edges:
        if edge.signal_kind is not GraphSignalKind.shared_employer:
            continue
        if not isinstance(edge.evidence, SharedEmployerEvidence):
            continue
        if edge.evidence.normalized_employer_hash != expected_hash:
            continue
        direct = _endpoint_matches(
            edge.endpoint_a,
            household_id=str(path.subject_household_id),
            person_id=path.subject_person_id,
        ) and _endpoint_matches(
            edge.endpoint_b,
            household_id=str(path.counterpart_household_id),
            person_id=path.counterpart_person_id,
        )
        reverse = _endpoint_matches(
            edge.endpoint_b,
            household_id=str(path.subject_household_id),
            person_id=path.subject_person_id,
        ) and _endpoint_matches(
            edge.endpoint_a,
            household_id=str(path.counterpart_household_id),
            person_id=path.counterpart_person_id,
        )
        if direct or reverse:
            found.append(edge.edge_id)
    return tuple(sorted(found))


class AffiliationEngine:
    """Rebuild the current temporal-path projection from stored sourced evidence."""

    def __init__(
        self,
        *,
        store: Any,
        config: AppConfig,
        clock: Any = lambda: datetime.now(tz=UTC),
    ) -> None:
        self.store = store
        self.config: AffiliationConfig = config.affiliation
        self.clock = clock

    def rebuild(self, *, as_of: datetime | None = None) -> AffiliationRebuildReceipt:
        """Read, derive and atomically commit one deterministic path set."""

        moment = as_of or self.clock()
        version = rebuild_version_for(moment)
        with self.store.affiliation_rebuild_lease(rebuild_version=version):
            paths, receipt = self._build(moment, version)
            return self.store.commit_affiliation_rebuild(paths=paths, receipt=receipt)

    def _build(
        self,
        moment: datetime,
        version: str,
    ) -> tuple[list[AffiliationPath], AffiliationRebuildReceipt]:
        records: list[Any] = []
        members: set[PersonId] = set()
        live_profile_people: set[PersonId] = set()
        posture_by_person: dict[PersonId, str] = {}
        for household_id in sorted(self.store.list_households()):
            records.extend(self.store.evidence_records_for(household_id))
            snapshot = self.store.snapshot(household_id)
            profiles = tuple(self.store.profiles_for_household(household_id))
            superseded_profiles = {
                row.superseded_profile_id
                for row in self.store.supersessions_for_household(household_id)
            }
            live_profiles = tuple(
                profile for profile in profiles if profile.profile_id not in superseded_profiles
            )
            household_profile_people = {profile.person_id for profile in live_profiles}
            live_profile_people.update(household_profile_people)
            members.update(
                person.person_id
                for person in snapshot.people
                if person.kind is PersonKind.member and person.person_id in household_profile_people
            )
            posture_by_person.update(
                {profile.person_id: profile.research_posture.value for profile in live_profiles}
            )

        ordered_records = tuple(sorted(records, key=lambda record: str(record.record_id)))
        aliases = _aliases_by_kind(tuple(self.store.organization_aliases()))
        education = list(
            education_affiliation_edges(
                ordered_records,
                aliases=aliases.get(AffiliationOrganizationKind.school, {}),
                rule_version=AFFILIATION_PATH_RULE_VERSION,
            )
        )
        role = _role_edges(ordered_records, aliases=aliases, as_of=moment)
        edges = dedupe_edges([*education, *role])

        skip_counts: Counter[AffiliationSkipReason] = Counter()
        skip_counts[AffiliationSkipReason.no_person] += sum(
            isinstance(record.detail, (EducationRecordDetail, RoleRecordDetail))
            and record.person_id is None
            for record in ordered_records
        )
        skip_counts[AffiliationSkipReason.superseded_source] += sum(
            edge.status is AffiliationEdgeStatus.superseded for edge in edges
        )
        skip_counts[AffiliationSkipReason.honorary_not_path_eligible] += sum(
            not edge.path_eligible for edge in edges
        )

        paths: list[AffiliationPath] = []
        edges_by_kind: dict[AffiliationOrganizationKind, list[AffiliationEdge]] = defaultdict(list)
        for edge in edges:
            # The adopted S6 scope is the current research population: a path may join
            # live profiled people only. Roster-only people and append-only profile rows
            # retired by an identity repair retain their evidence, but cannot become a
            # fresh possible-connection lead.
            if edge.person_id not in live_profile_people:
                continue
            edges_by_kind[edge.organization_kind].append(edge)
        for kind in sorted(edges_by_kind, key=lambda item: item.value):
            derived, skips = derive_paths(
                edges_by_kind[kind],
                members=frozenset(members),
                posture_of=lambda person_id: posture_by_person.get(person_id, "unknown"),
                aliases=aliases.get(kind, {}),
                threshold=self.config.common_organization_threshold,
                as_of=moment,
                rebuild_version=version,
            )
            paths.extend(derived)
            skip_counts.update({skip.reason: skip.count for skip in skips})

        graph_edges = tuple(self.store.current_graph_edges())
        paths = sorted(
            (
                path.model_copy(
                    update={
                        "coincident_graph_edge_ids": _coincident_graph_edge_ids(path, graph_edges)
                    }
                )
                for path in paths
            ),
            key=lambda path: path.path_id,
        )
        receipt = AffiliationRebuildReceipt(
            rebuild_version=version,
            rule_version=AFFILIATION_PATH_RULE_VERSION,
            as_of=moment,
            edge_count=len(edges),
            path_count=len(paths),
            by_kind=tuple(
                sorted(
                    Counter(path.organization_kind for path in paths).items(),
                    key=lambda x: x[0].value,
                )
            ),
            by_overlap=tuple(
                sorted(Counter(path.overlap for path in paths).items(), key=lambda x: x[0].value)
            ),
            skips=tuple(
                AffiliationSkip(reason=reason, count=count)
                for reason, count in sorted(skip_counts.items(), key=lambda item: item[0].value)
                if count
            ),
            content_checksum=affiliation_path_set_checksum(paths),
        )
        return paths, receipt


__all__ = ["AffiliationEngine", "rebuild_version_for"]
