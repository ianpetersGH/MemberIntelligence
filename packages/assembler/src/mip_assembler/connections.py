"""Store-backed composition for the named connection read model (#450 S3).

This module deliberately contains no projection rules of its own: identity and evidence
semantics stay in ``mip_contracts.connection_projection``.  It only supplies the snapshot
lookups and the production graph edge set, then gives every kind an explicit availability.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import TYPE_CHECKING

from mip_contracts.affiliation import (
    AffiliationOrganizationKind,
    AffiliationPath,
    OverlapClass,
)
from mip_contracts.connection_projection import (
    CONNECTION_STATUS_LABEL,
    ConnectionEvidenceRef,
    ConnectionKind,
    ConnectionSkip,
    ConnectionStatus,
    HouseholdConnections,
    InstitutionalPathDetail,
    NamedConnection,
    RelationshipEdge,
    RelationshipOrigin,
    assemble_household_connections,
    connections_from_graph_edges,
    connections_from_relationship_edges,
    resolve_household_relationships,
    stale_connection_kinds,
)
from mip_contracts.domain import Fact, Person
from mip_contracts.enums import PersonKind, SourceKind
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.source_chassis import EvidenceScope

if TYPE_CHECKING:
    from . import DossierStore


# Keep this aligned with ``mip_graph.inputs.EMPLOYER_SOURCE_KINDS``.  The assembler may not
# import graph, but every source in this closed set was already admitted by the graph builder
# as a confirmed, source-backed employment fact.  Narrowing this to club exports here would
# make a valid production edge render as if its employer could not be named.
_RENDER_ELIGIBLE_EMPLOYER_SOURCES = frozenset(
    {
        SourceKind.club_export,
        SourceKind.enrichment,
        SourceKind.person_research,
        SourceKind.llm_research,
    }
)

_AFFILIATION_OVERLAP_RANK: dict[OverlapClass, int] = {
    OverlapClass.confirmed_overlap: 0,
    OverlapClass.possible_overlap: 1,
    OverlapClass.unknown: 2,
    OverlapClass.no_overlap: 3,
}


def _person_name(store: DossierStore, person_id: PersonId) -> str | None:
    person = store.person_by_id(person_id)
    if not isinstance(person, Person) or person.kind is not PersonKind.member:
        return None
    return person.full_name


def _employer_text(snapshot_facts: list[Fact], fact_id: str) -> str | None:
    """Return a graph-admitted employer name, never a private/watch assertion."""

    for fact in snapshot_facts:
        if (
            str(fact.fact_id) != fact_id
            or fact.source_kind not in _RENDER_ELIGIBLE_EMPLOYER_SOURCES
        ):
            continue
        body = fact.body
        # Match the graph input adapter's deterministic text selection.  The edge was built
        # from this exact referenced value, so reusing it prevents a display-only heuristic.
        for key in sorted(body):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _year_span(path: AffiliationPath) -> str | None:
    interval = path.overlap_interval
    if interval is None:
        return None
    start = interval.start.year if interval.start is not None else None
    end = interval.end.year if interval.end is not None else None
    if start is not None and end is not None:
        return str(start) if start == end else f"{start}\N{EN DASH}{end}"
    if start is not None:
        return f"from {start}"
    if end is not None:
        return f"through {end}"
    return None


def _institutional_detail_text(path: AffiliationPath) -> str:
    """Project #257's typed explanation into S6's short, neutral row detail."""

    if path.overlap is OverlapClass.no_overlap:
        summary = "same institution, different years"
        return f"{path.organization_name}; {summary}"
    if path.overlap is OverlapClass.unknown:
        summary = "attendance years not established"
        return f"{path.organization_name}; {summary}"

    span = _year_span(path)
    dated_thing = (
        "attendance years"
        if path.organization_kind is AffiliationOrganizationKind.school
        else "affiliation dates"
    )
    qualifier = "overlap" if path.overlap is OverlapClass.confirmed_overlap else "may overlap"
    summary = f"{dated_thing} {qualifier}{f' {span}' if span else ''}"
    return f"{path.organization_name}; {summary}"


def _path_evidence(path: AffiliationPath) -> ConnectionEvidenceRef:
    return ConnectionEvidenceRef(
        evidence_id=path.path_id,
        evidence_kind="affiliation_path",
        source_label=path.explanation.text,
        source_ref=path.path_id,
        source_date=path.as_of.date(),
        as_of=path.as_of,
        underlying_event_keys=tuple(sorted(path.edge_ids)),
    )


def _path_dedup_key(path: AffiliationPath) -> tuple[object, ...]:
    """One display row per member/institution/overlap, across duplicate sources."""

    interval = path.overlap_interval
    return (
        path.subject_household_id,
        path.counterpart_person_id,
        path.counterpart_household_id,
        path.organization_kind,
        path.canonical_organization_key,
        path.overlap,
        interval.start if interval is not None else None,
        interval.end if interval is not None else None,
    )


def connections_from_affiliation_paths(
    paths: Iterable[AffiliationPath],
    *,
    display_name: Callable[[PersonId], str | None],
) -> list[NamedConnection]:
    """Adapt stored #257 paths into neutral, possible named-connection rows.

    Ordinary duplicates merge their evidence. A common organization collapses across
    counterpart members for the subject household and keeps the first real member as its
    deterministic model anchor; the detail states the distinct-member count instead of
    implying that any pair met.
    """

    ordered = sorted(paths, key=lambda path: path.path_id)
    common_groups: dict[tuple[HouseholdId, str, str], list[AffiliationPath]] = {}
    ordinary_groups: dict[tuple[object, ...], list[AffiliationPath]] = {}
    for path in ordered:
        if path.common_organization:
            key = (
                path.subject_household_id,
                path.organization_kind.value,
                path.canonical_organization_key,
            )
            common_groups.setdefault(key, []).append(path)
        else:
            ordinary_groups.setdefault(_path_dedup_key(path), []).append(path)

    rows: list[NamedConnection] = []
    groups: list[tuple[list[AffiliationPath], bool]] = [
        *((group, False) for group in ordinary_groups.values()),
        *((group, True) for group in common_groups.values()),
    ]
    for group, common in groups:
        named = [
            (path, name)
            for path in group
            if (name := display_name(path.counterpart_person_id)) is not None
        ]
        if not named:
            continue
        representative, representative_name = min(
            named,
            key=lambda item: (
                _AFFILIATION_OVERLAP_RANK[item[0].overlap],
                str(item[0].counterpart_person_id),
                item[0].path_id,
            ),
        )
        evidence = tuple(
            _path_evidence(path)
            for path in sorted(
                {path.path_id: path for path, _ in named}.values(), key=lambda path: path.path_id
            )
        )
        if common:
            member_count = len({path.counterpart_person_id for path, _ in named})
            explanation = (
                f"{member_count} members share {representative.organization_name} "
                "(common organization)"
            )
        else:
            explanation = _institutional_detail_text(representative)

        rows.append(
            NamedConnection(
                household_id=representative.subject_household_id,
                counterpart_person_id=representative.counterpart_person_id,
                counterpart_household_id=representative.counterpart_household_id,
                counterpart_display_name=representative_name,
                counterpart_is_member=representative.counterpart_is_member,
                kind=ConnectionKind.institutional_path,
                status=ConnectionStatus.possible,
                relation_label=None,
                detail=InstitutionalPathDetail(
                    organization_name=representative.organization_name,
                    organization_kind=representative.organization_kind.value,
                    overlap_class=representative.overlap,
                    explanation=explanation,
                    path_id=representative.path_id,
                ),
                evidence=evidence,
                strength=None,
                strength_band=None,
                as_of=max(path.as_of for path, _ in named),
            )
        )
    return sorted(rows, key=lambda row: row.sort_key)


def _merge_coincident_affiliation_evidence(
    rows: list[NamedConnection], paths: Iterable[AffiliationPath]
) -> tuple[list[NamedConnection], list[AffiliationPath]]:
    """Keep one row when #257 records a path behind a live graph edge.

    ``coincident_graph_edge_ids`` is #257's recorded cross-projection identity.  It is
    stronger and less error-prone than comparing organization names or display names: a
    path is withheld only when the production graph row actually reached this household
    projection.  Its path receipt remains on that row's audit evidence, while unrelated
    paths continue through the institutional adapter.
    """

    row_index: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        for evidence in row.evidence:
            if evidence.evidence_kind == "graph_edge":
                row_index.setdefault(evidence.evidence_id, []).append(index)
    by_row: dict[int, list[AffiliationPath]] = {}
    remaining: list[AffiliationPath] = []
    for path in paths:
        matches = sorted(
            {
                index
                for edge_id in path.coincident_graph_edge_ids
                for index in row_index.get(edge_id, [])
                if rows[index].household_id == path.subject_household_id
                and rows[index].counterpart_person_id == path.counterpart_person_id
                and rows[index].counterpart_household_id == path.counterpart_household_id
            }
        )
        if not matches:
            remaining.append(path)
            continue
        for index in matches:
            by_row.setdefault(index, []).append(path)

    merged = list(rows)
    for index, coincident_paths in by_row.items():
        row = merged[index]
        additions = sorted(
            (_path_evidence(path) for path in coincident_paths),
            key=lambda evidence: evidence.evidence_id,
        )
        existing_ids = {evidence.evidence_id for evidence in row.evidence}
        merged[index] = row.model_copy(
            update={
                "evidence": row.evidence
                + tuple(
                    evidence for evidence in additions if evidence.evidence_id not in existing_ids
                )
            }
        )
    return merged, remaining


def household_connections(
    store: DossierStore, household: HouseholdId, *, as_of: datetime
) -> HouseholdConnections:
    """Read and compose all direct ties for ``household``.

    The graph reader is explicitly scoped to production.  The member name is resolved by
    ``PersonId`` from the identity store; household labels and name matching are never used.
    """

    snapshot = store.snapshot(household, as_of=as_of)
    edges = store.graph_edges_for(household, scope=EvidenceScope.production)
    allow_copresence = store.copresence_capability_active()

    def fact_text(ref: str) -> str | None:
        return _employer_text(snapshot.facts, ref)

    def event_date(ref: str):
        reader = getattr(store, "canonical_revision", None)
        revision = reader(ref) if callable(reader) else None
        return revision.effective_at.date() if revision is not None else None

    rows = connections_from_graph_edges(
        edges,
        household=household,
        as_of=as_of,
        display_name=lambda person_id: _person_name(store, person_id),
        fact_text=fact_text,
        allow_copresence=allow_copresence,
        event_date=event_date,
    )
    # First-party facts name subject nodes; research rows use identity keys.  Resolve both
    # only through assignments/person ids, never a display-name fallback.
    first_party_rows = []
    for person in snapshot.people:
        for node in store.subject_nodes_for_person(person.person_id):
            first_party_rows.extend(store.family_relationships(node))
    research_rows = (
        store.research_relationships_for(household)
        if hasattr(store, "research_relationships_for")
        else ()
    )

    first_party_by_id = {row.relationship_fact_id: row for row in first_party_rows}
    research_by_id = {row.relationship_fact_id: row for row in research_rows}
    first_party_nodes = {
        node
        for row in first_party_rows
        for node in (row.subject_node_id, row.related_subject_node_id)
    }
    research_keys = {
        key for row in research_rows for key in (row.subject_key, row.related_subject_key)
    }

    def resolved_person(person_id: PersonId):
        person = store.person_by_id(person_id)
        if not isinstance(person, Person):
            return None
        return person.person_id, person.household_id, person.kind is PersonKind.member

    def person_of_node(node: str):
        assigned = None
        if node in first_party_nodes:
            assignment = store.first_party_assignment(node)
            if assignment is not None:
                assigned = resolved_person(PersonId(assignment.product_person_id))
        researched = resolved_person(PersonId(node)) if node in research_keys else None
        # An opaque first-party node must never become a person merely because its string
        # happens to equal a PersonId. When both namespaces contain the key, accept it only
        # when the recorded assignment and the exact research person resolve identically.
        if node in first_party_nodes and node in research_keys:
            return assigned if assigned is not None and assigned == researched else None
        return assigned if node in first_party_nodes else researched

    def relationship_evidence(
        edge: RelationshipEdge, status: ConnectionStatus
    ) -> ConnectionEvidenceRef:
        source_ref = edge.edge_id
        source_date = edge.valid_from.date() if edge.valid_from is not None else None
        if edge.origin is RelationshipOrigin.research:
            fact = research_by_id[edge.edge_id]
            source_ref = fact.source_url
            source_date = fact.source_date
        elif edge.edge_id in first_party_by_id:
            fact = first_party_by_id[edge.edge_id]
            source_ref = fact.source_id
            source_date = fact.effective_at.date()
        return ConnectionEvidenceRef(
            evidence_id=edge.edge_id,
            evidence_kind="relationship_fact",
            source_label=CONNECTION_STATUS_LABEL[status],
            source_ref=source_ref,
            source_date=source_date,
            as_of=edge.valid_from,
            expires_at=edge.valid_to,
            underlying_event_keys=(
                "relationship:" + ":".join((*edge.pair, edge.relationship_type.value)),
            ),
        )

    relationship_skips: list[ConnectionSkip] = []
    relationship_rows = connections_from_relationship_edges(
        resolve_household_relationships(first_party=first_party_rows, research=research_rows),
        household=household,
        as_of=as_of,
        display_name=lambda person_id: _person_name(store, person_id),
        person_of_node=person_of_node,
        evidence_for_edge=relationship_evidence,
        skips=relationship_skips,
    )
    # Stored first-party edges use source-local subject-node ids, while research edges use
    # product person ids. Apply the established first-party precedence after both have been
    # resolved to the exact counterpart PersonId as well, or the two namespaces can make one
    # real pair look unrelated and render twice.
    declared_counterparts = {
        row.counterpart_person_id
        for row in relationship_rows
        if row.status is ConnectionStatus.declared
    }
    rows.extend(
        row
        for row in relationship_rows
        if row.status is ConnectionStatus.declared
        or row.counterpart_person_id not in declared_counterparts
    )
    affiliation_receipts = store.affiliation_rebuild_receipts()
    affiliation_paths_derived = bool(affiliation_receipts)
    if affiliation_paths_derived:
        affiliation_paths = list(store.affiliation_paths_for(household))
        rows, affiliation_paths = _merge_coincident_affiliation_evidence(rows, affiliation_paths)
        rows.extend(
            connections_from_affiliation_paths(
                affiliation_paths,
                display_name=lambda person_id: _person_name(store, person_id),
            )
        )
    stale = stale_connection_kinds(
        edges, household=household, as_of=as_of, allow_copresence=allow_copresence
    )
    connections = assemble_household_connections(
        rows,
        household=household,
        as_of=as_of,
        copresence_active=allow_copresence,
        institutional_paths_derived=affiliation_paths_derived,
        stale_kinds=stale,
    )
    return connections.model_copy(
        update={
            "skips": tuple(
                sorted(
                    relationship_skips,
                    key=lambda skip: (skip.evidence_id, skip.reason.value, skip.endpoint_ids),
                )
            )
        }
    )


__all__ = ["connections_from_affiliation_paths", "household_connections"]
