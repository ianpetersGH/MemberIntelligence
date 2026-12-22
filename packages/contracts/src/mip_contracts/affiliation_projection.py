"""Pure normalization and derivation for temporal affiliation paths (#257 S2)."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, date, datetime
from typing import Callable, Iterable, Mapping

from .affiliation import (
    AFFILIATION_PATH_RULE_VERSION,
    SOURCE_BOUNDED_BASES,
    AffiliationDateBasis,
    AffiliationEdge,
    AffiliationEdgeStatus,
    AffiliationInterval,
    AffiliationNormalizationRule,
    AffiliationOrganizationKind,
    AffiliationPath,
    AffiliationSkip,
    AffiliationSkipReason,
    OverlapClass,
    affiliation_edge_id,
    affiliation_path_explanation,
    affiliation_path_id,
    normalization_rule_for,
)
from .education import EducationRecordDetail
from .enums import ResearchClaimState
from .evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
)
from .ids import PersonId
from .roles import (
    DateBasis,
    DatePrecision,
    RoleRecordDetail,
    RoleRecordSubtype,
    normalize_organization_key,
)

# Kept as data rather than a chain of conditionals so additions to the role vocabulary
# cannot silently fall through to an employer edge.  ``None`` means the record is an event
# or recognition, rather than an affiliation interval.
ROLE_AFFILIATION_KIND_MAP: dict[RoleRecordSubtype, AffiliationOrganizationKind | None] = {
    RoleRecordSubtype.employment: AffiliationOrganizationKind.employer,
    RoleRecordSubtype.executive_role: AffiliationOrganizationKind.employer,
    RoleRecordSubtype.founder_role: AffiliationOrganizationKind.employer,
    RoleRecordSubtype.owner_or_partner_role: AffiliationOrganizationKind.employer,
    RoleRecordSubtype.commercial_board_seat: AffiliationOrganizationKind.commercial_board,
    RoleRecordSubtype.nonprofit_board_seat: AffiliationOrganizationKind.nonprofit_board,
    # Attribution is intentionally consulted only for the exceptional nonprofit case.
    # Non-primary records are refused below, so this never re-attaches a foundation role.
    RoleRecordSubtype.advisory_role: AffiliationOrganizationKind.employer,
    RoleRecordSubtype.institutional_membership: AffiliationOrganizationKind.club_or_membership,
    RoleRecordSubtype.investor_role: AffiliationOrganizationKind.investment,
    RoleRecordSubtype.civic_appointment: AffiliationOrganizationKind.civic,
    RoleRecordSubtype.fellowship: AffiliationOrganizationKind.civic,
    RoleRecordSubtype.award_or_recognition: None,
    RoleRecordSubtype.career_transition: None,
}


def role_affiliation_kind(
    subtype: RoleRecordSubtype,
    *,
    subject_attribution: EvidenceSubjectAttribution = EvidenceSubjectAttribution.primary_person,
) -> AffiliationOrganizationKind | None:
    """Return the closed role-to-affiliation mapping used by the adapter.

    Foundation/nonprofit attribution is represented as a nonprofit affiliation in the
    mapping table, but is still rejected by :func:`role_affiliation_edges` because it is
    not the primary person's record.  Keeping that distinction explicit prevents a
    relative or entity role from becoming a person's edge.
    """
    kind = ROLE_AFFILIATION_KIND_MAP[RoleRecordSubtype(subtype)]
    if RoleRecordSubtype(subtype) is RoleRecordSubtype.advisory_role and subject_attribution in {
        EvidenceSubjectAttribution.foundation,
    }:
        return AffiliationOrganizationKind.nonprofit_affiliation
    return kind


def role_affiliation_edges(
    records: Iterable[EvidenceRecord],
    *,
    aliases: Mapping[str, str] | None = None,
    as_of: datetime | None = None,
    rule_version: str = AFFILIATION_PATH_RULE_VERSION,
) -> list[AffiliationEdge]:
    """Project primary-person role evidence into sourced affiliation edges.

    Awards and career transitions intentionally produce no edge.  Household, relative,
    firm and other attributions are refused rather than attached to the primary person.
    ``as_of`` is accepted as part of the adapter contract; stale current records retain an
    open end (freshness never edits a source interval).
    """
    interval_as_of = as_of or datetime.now(UTC)
    aliases = aliases or {}
    edges: list[AffiliationEdge] = []
    for record in records:
        detail = record.detail
        if not isinstance(detail, RoleRecordDetail):
            continue
        if (
            record.person_id is None
            or record.subject_attribution is not EvidenceSubjectAttribution.primary_person
        ):
            continue
        kind = role_affiliation_kind(detail.subtype, subject_attribution=record.subject_attribution)
        if kind is None:
            continue
        organization_key = normalize_organization_key(detail.organization_name)
        canonical_key = _canonical(organization_key, aliases)
        status = (
            AffiliationEdgeStatus.contradicted
            if record.state is ResearchClaimState.CONTRADICTED
            or record.temporal_status is EvidenceTemporalStatus.contradicted
            else AffiliationEdgeStatus.active
        )
        edge_id = affiliation_edge_id(
            person_id=record.person_id,
            canonical_organization_key=canonical_key,
            organization_kind=kind,
            subtype=detail.subtype.value,
            source_record_id=record.record_id,
        )
        edges.append(
            AffiliationEdge(
                edge_id=edge_id,
                person_id=record.person_id,
                household_id=record.household_id,
                organization_kind=kind,
                organization_key=organization_key,
                canonical_organization_key=canonical_key,
                organization_name=detail.organization_name,
                subtype=detail.subtype.value,
                interval=interval_from_role(detail, as_of=interval_as_of),
                source_record_id=record.record_id,
                underlying_event_key=record.underlying_event_key,
                source_url=record.source_url,
                source_date=record.source_date,
                source_kind=record.category.value,
                confidence=record.confidence,
                status=status,
                normalization_rule=normalization_rule_for(kind),
                rule_version=rule_version,
            )
        )
    return edges


def education_affiliation_edges(
    records: Iterable[EvidenceRecord],
    *,
    aliases: Mapping[str, str],
    rule_version: str,
) -> tuple[AffiliationEdge, ...]:
    """Project person-attached education evidence into affiliation edges.

    The adapter deliberately accepts only the typed education payload.  Household-attached
    records remain retained evidence, but cannot become a person's affiliation edge.  Alias
    resolution happens after the education normalizer, preserving the source spelling and
    making the resulting edge identity deterministic.
    """
    records = tuple(records)
    superseded_ids = {
        record.supersedes_record_id for record in records if record.supersedes_record_id is not None
    }
    edges: list[AffiliationEdge] = []
    for record in records:
        detail = record.detail
        if not isinstance(detail, EducationRecordDetail) or record.person_id is None:
            continue
        organization_key = detail.institution_key
        canonical_key = _canonical(organization_key, aliases)
        subtype = detail.subtype.value
        source_edge_id = affiliation_edge_id(
            person_id=record.person_id,
            canonical_organization_key=canonical_key,
            organization_kind=AffiliationOrganizationKind.school,
            subtype=subtype,
            source_record_id=record.record_id,
        )
        if record.state is ResearchClaimState.CONTRADICTED:
            status = AffiliationEdgeStatus.contradicted
            corrected_from = None
        elif record.record_kind is EvidenceRecordKind.correction:
            status = AffiliationEdgeStatus.corrected
            corrected_from = None
            if record.supersedes_record_id is not None:
                corrected_from = affiliation_edge_id(
                    person_id=record.person_id,
                    canonical_organization_key=canonical_key,
                    organization_kind=AffiliationOrganizationKind.school,
                    subtype=subtype,
                    source_record_id=record.supersedes_record_id,
                )
        elif record.record_id in superseded_ids:
            status = AffiliationEdgeStatus.superseded
            corrected_from = None
        else:
            status = AffiliationEdgeStatus.active
            corrected_from = None
        edges.append(
            AffiliationEdge(
                edge_id=source_edge_id,
                person_id=record.person_id,
                household_id=record.household_id,
                organization_kind=AffiliationOrganizationKind.school,
                organization_key=organization_key,
                canonical_organization_key=canonical_key,
                organization_name=detail.institution_name,
                subtype=subtype,
                interval=interval_from_education(detail),
                source_record_id=record.record_id,
                source_url=record.source_url,
                source_date=record.source_date,
                source_kind=detail.source_kind.value,
                confidence=record.confidence,
                status=status,
                corrected_from_edge_id=corrected_from,
                normalization_rule=AffiliationNormalizationRule.institution_key,
                path_eligible=not detail.is_honorary,
                rule_version=rule_version,
            )
        )
    return tuple(sorted(edges, key=lambda edge: edge.edge_id))


def interval_from_education(detail: EducationRecordDetail) -> AffiliationInterval:
    """Translate only source-stated education years; never invent an attendance span."""
    basis = (
        AffiliationDateBasis.estimated
        if detail.date_basis.value == "estimated"
        else AffiliationDateBasis.stated
    )
    if detail.attendance_start_year is not None or detail.attendance_end_year is not None:
        return AffiliationInterval(
            start=(
                date(detail.attendance_start_year, 1, 1) if detail.attendance_start_year else None
            ),
            end=(date(detail.attendance_end_year, 12, 31) if detail.attendance_end_year else None),
            start_precision=(
                DatePrecision.year if detail.attendance_start_year else DatePrecision.unknown
            ),
            end_precision=(
                DatePrecision.year if detail.attendance_end_year else DatePrecision.unknown
            ),
            basis=basis,
            origin_year=(detail.attendance_end_year or detail.attendance_start_year)
            if basis is AffiliationDateBasis.estimated
            else None,
        )
    if detail.graduation_year is not None:
        return AffiliationInterval(
            end=date(detail.graduation_year, 12, 31),
            end_precision=DatePrecision.year,
            basis=AffiliationDateBasis.single_year,
        )
    return AffiliationInterval()


def interval_from_role(detail: RoleRecordDetail, *, as_of: datetime) -> AffiliationInterval:
    """Translate a role's source-bounded dates; an absent end remains open, never current."""
    del as_of  # freshness is deliberately not converted into a date claim in v1.
    if not detail.has_interval:
        return AffiliationInterval()
    return AffiliationInterval(
        start=detail.start_date,
        end=detail.end_date,
        start_precision=detail.start_precision,
        end_precision=detail.end_precision,
        basis=(
            AffiliationDateBasis.derived
            if detail.date_basis is DateBasis.derived
            else AffiliationDateBasis.stated
        ),
    )


def _intersection(a: AffiliationInterval, b: AffiliationInterval) -> AffiliationInterval | None:
    if not a.has_dates or not b.has_dates:
        return None
    start = (
        max(x for x in (a.start, b.start) if x is not None)
        if a.start and b.start
        else a.start or b.start
    )
    ends = (a.end, b.end)
    end: date | None
    if all(ends):
        end = min(x for x in ends if x is not None)
        if start and end < start:
            return None
    else:
        end = a.end or b.end
    if start and end and end < start:
        return None
    if start is None and end is None:
        return None
    return AffiliationInterval(
        start=start,
        end=end,
        start_precision=(a.start_precision if start == a.start else b.start_precision)
        if start
        else DatePrecision.unknown,
        end_precision=(a.end_precision if end == a.end else b.end_precision)
        if end
        else DatePrecision.unknown,
        basis=AffiliationDateBasis.stated,
    )


def overlap_class(
    a: AffiliationInterval, b: AffiliationInterval
) -> tuple[OverlapClass, AffiliationInterval | None]:
    """Classify two source intervals under the conservative v1 overlap rules."""
    if (
        not a.has_dates
        or not b.has_dates
        or a.basis is AffiliationDateBasis.unknown
        or b.basis is AffiliationDateBasis.unknown
    ):
        return OverlapClass.unknown, None
    if a.basis is AffiliationDateBasis.single_year and b.basis is AffiliationDateBasis.single_year:
        if a.end and b.end and a.end.year == b.end.year:
            return OverlapClass.possible_overlap, AffiliationInterval(
                end=a.end, end_precision=DatePrecision.year, basis=AffiliationDateBasis.single_year
            )
        return OverlapClass.unknown, None
    if a.basis is AffiliationDateBasis.single_year or b.basis is AffiliationDateBasis.single_year:
        single, other = (a, b) if a.basis is AffiliationDateBasis.single_year else (b, a)
        year = single.end
        if year is None or not other.bounded or other.start is None or other.end is None:
            return OverlapClass.unknown, None
        if other.start <= year <= other.end:
            return OverlapClass.possible_overlap, AffiliationInterval(
                end=year, end_precision=single.end_precision, basis=AffiliationDateBasis.single_year
            )
        return OverlapClass.unknown, None
    intersection = _intersection(a, b)
    if intersection is None:
        # An estimate or lone year cannot establish absence either: only two
        # source-bounded ranges may make the negative claim.
        if (
            a.basis is AffiliationDateBasis.single_year
            or b.basis is AffiliationDateBasis.single_year
            or a.basis not in SOURCE_BOUNDED_BASES
            or b.basis not in SOURCE_BOUNDED_BASES
        ):
            return OverlapClass.unknown, None
        return OverlapClass.no_overlap, None
    if (
        a.basis in {AffiliationDateBasis.estimated, AffiliationDateBasis.single_year}
        or b.basis in {AffiliationDateBasis.estimated, AffiliationDateBasis.single_year}
        or not a.bounded
        or not b.bounded
    ):
        return OverlapClass.possible_overlap, intersection
    return OverlapClass.confirmed_overlap, intersection


def _canonical(key: str, aliases: Mapping[str, str]) -> str:
    seen: set[str] = set()
    while key in aliases and key not in seen:
        seen.add(key)
        key = aliases[key]
    return key


def dedupe_edges(edges: Iterable[AffiliationEdge]) -> list[AffiliationEdge]:
    """Merge duplicate evidence for one underlying event deterministically."""
    groups: dict[tuple[object, ...], list[list[AffiliationEdge]]] = defaultdict(list)
    for edge in sorted(edges, key=lambda item: (str(item.source_record_id), item.edge_id)):
        # An event key is direct provenance for a merge.  Without one, only source-stated
        # intervals which overlap may describe the same affiliation; equal endpoints are
        # merely one instance of that more general, conservative rule.
        identity = (
            edge.person_id,
            edge.organization_kind,
            edge.canonical_organization_key,
            edge.subtype,
        )
        candidates = groups[identity]
        if edge.underlying_event_key is not None:
            matched = next(
                (
                    group
                    for group in candidates
                    if group[0].underlying_event_key == edge.underlying_event_key
                ),
                None,
            )
        else:
            matched = next(
                (
                    group
                    for group in candidates
                    if group[0].underlying_event_key is None
                    and group[0].interval.basis is AffiliationDateBasis.stated
                    and edge.interval.basis is AffiliationDateBasis.stated
                    and _intersection(group[0].interval, edge.interval) is not None
                ),
                None,
            )
        if matched is None:
            candidates.append([edge])
        else:
            matched.append(edge)
    result: list[AffiliationEdge] = []
    for candidates in groups.values():
        for group in candidates:
            ordered = sorted(group, key=lambda edge: (str(edge.source_record_id), edge.edge_id))
            primary = ordered[0]
            sources = sorted(
                {
                    source
                    for edge in ordered
                    for source in (edge.source_record_id, *edge.additional_source_record_ids)
                }
            )
            primary_id = sources[0]
            extras = tuple(source for source in sources if source != primary_id)
            result.append(
                primary.model_copy(
                    update={
                        "edge_id": affiliation_edge_id(
                            person_id=primary.person_id,
                            canonical_organization_key=primary.canonical_organization_key,
                            organization_kind=primary.organization_kind,
                            subtype=primary.subtype,
                            source_record_id=primary_id,
                        ),
                        "source_record_id": primary_id,
                        "additional_source_record_ids": extras,
                    }
                )
            )
    return sorted(result, key=lambda edge: edge.edge_id)


def derive_paths(
    edges: Iterable[AffiliationEdge],
    *,
    members: frozenset[PersonId],
    posture_of: Callable[[PersonId], str],
    aliases: Mapping[str, str],
    threshold: int,
    as_of: datetime,
    rebuild_version: str,
) -> tuple[list[AffiliationPath], list[AffiliationSkip]]:
    """Derive deterministic, depth-one subject-to-member affiliation paths."""
    canonicalized = [
        edge.model_copy(
            update={"canonical_organization_key": _canonical(edge.organization_key, aliases)}
        )
        for edge in edges
    ]
    usable = [
        edge
        for edge in dedupe_edges(canonicalized)
        if edge.status in {AffiliationEdgeStatus.active, AffiliationEdgeStatus.corrected}
        and edge.path_eligible
    ]
    by_key: dict[tuple[AffiliationOrganizationKind, str], list[AffiliationEdge]] = defaultdict(list)
    for edge in usable:
        by_key[(edge.organization_kind, edge.canonical_organization_key)].append(edge)
    skips: Counter[AffiliationSkipReason] = Counter()
    paths: list[AffiliationPath] = []
    for kind, key in sorted(by_key, key=lambda item: (item[0].value, item[1])):
        group = sorted(by_key[(kind, key)], key=lambda edge: edge.edge_id)
        population = len({edge.person_id for edge in group})
        member_edge_counts = Counter(edge.person_id for edge in group if edge.person_id in members)
        self_pairs = sum(count > 1 for count in member_edge_counts.values())
        if self_pairs:
            skips[AffiliationSkipReason.self_pair] += self_pairs
        for subject in group:
            if subject.person_id in members:
                continue
            counterparts = [
                edge
                for edge in group
                if edge.person_id != subject.person_id and edge.person_id in members
            ]
            if not counterparts:
                skips[AffiliationSkipReason.no_member_counterpart] += 1
            for counterpart in counterparts:
                overlap, interval = overlap_class(subject.interval, counterpart.interval)
                path = AffiliationPath(
                    path_id=affiliation_path_id((subject.edge_id, counterpart.edge_id)),
                    subject_person_id=subject.person_id,
                    subject_household_id=subject.household_id,
                    counterpart_person_id=counterpart.person_id,
                    counterpart_household_id=counterpart.household_id,
                    counterpart_posture=posture_of(counterpart.person_id),
                    organization_kind=subject.organization_kind,
                    canonical_organization_key=key,
                    organization_name=subject.organization_name,
                    edge_ids=(subject.edge_id, counterpart.edge_id),
                    overlap=overlap,
                    overlap_interval=interval,
                    organization_population=population,
                    common_organization=population >= threshold,
                    explanation=affiliation_path_explanation(
                        organization_kind=subject.organization_kind,
                        overlap=overlap,
                        organization_name=subject.organization_name,
                    ),
                    rebuild_version=rebuild_version,
                    as_of=as_of,
                )
                paths.append(path)
    return sorted(paths, key=lambda path: path.path_id), [
        AffiliationSkip(reason=reason, count=count)
        for reason, count in sorted(skips.items(), key=lambda item: item[0].value)
    ]


__all__ = [
    "ROLE_AFFILIATION_KIND_MAP",
    "dedupe_edges",
    "derive_paths",
    "education_affiliation_edges",
    "interval_from_education",
    "interval_from_role",
    "overlap_class",
    "role_affiliation_edges",
    "role_affiliation_kind",
]
