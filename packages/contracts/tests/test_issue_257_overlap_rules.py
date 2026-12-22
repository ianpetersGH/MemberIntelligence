"""Behavioural coverage for #257 S2's conservative temporal derivation."""

from datetime import date, datetime, timezone

import pytest

from mip_contracts.affiliation import (
    AffiliationDateBasis,
    AffiliationEdge,
    AffiliationInterval,
    AffiliationNormalizationRule,
    AffiliationOrganizationKind,
    AffiliationSkipReason,
    OverlapClass,
    affiliation_edge_id,
)
from mip_contracts.affiliation_projection import dedupe_edges, derive_paths, overlap_class
from mip_contracts.enums import ClaimConfidence
from mip_contracts.roles import DatePrecision, RoleRecordSubtype


def interval(
    start: int | None, end: int | None, basis: AffiliationDateBasis = AffiliationDateBasis.stated
) -> AffiliationInterval:
    return AffiliationInterval(
        start=date(start, 1, 1) if start else None,
        end=date(end, 12, 31) if end else None,
        start_precision=DatePrecision.year if start else DatePrecision.unknown,
        end_precision=DatePrecision.year if end else DatePrecision.unknown,
        basis=basis,
        origin_year=end if basis is AffiliationDateBasis.estimated else None,
    )


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (interval(2001, 2005), interval(2003, 2007), OverlapClass.confirmed_overlap),
        (interval(2001, 2005), interval(2006, 2010), OverlapClass.no_overlap),
        (
            AffiliationInterval(
                end=date(2004, 12, 31),
                end_precision=DatePrecision.year,
                basis=AffiliationDateBasis.single_year,
            ),
            interval(2001, 2005),
            OverlapClass.possible_overlap,
        ),
        (
            AffiliationInterval(
                end=date(2004, 12, 31),
                end_precision=DatePrecision.year,
                basis=AffiliationDateBasis.single_year,
            ),
            AffiliationInterval(
                end=date(2004, 12, 31),
                end_precision=DatePrecision.year,
                basis=AffiliationDateBasis.single_year,
            ),
            OverlapClass.possible_overlap,
        ),
        (
            AffiliationInterval(
                end=date(2004, 12, 31),
                end_precision=DatePrecision.year,
                basis=AffiliationDateBasis.single_year,
            ),
            AffiliationInterval(
                end=date(2005, 12, 31),
                end_precision=DatePrecision.year,
                basis=AffiliationDateBasis.single_year,
            ),
            OverlapClass.unknown,
        ),
        (
            interval(2000, 2004, AffiliationDateBasis.estimated),
            interval(2002, 2003),
            OverlapClass.possible_overlap,
        ),
        (interval(2004, None), interval(2005, 2006), OverlapClass.possible_overlap),
        (interval(2004, None), interval(1999, 2001), OverlapClass.no_overlap),
        (AffiliationInterval(), interval(2001, 2005), OverlapClass.unknown),
    ],
)
def test_overlap_matrix(
    a: AffiliationInterval, b: AffiliationInterval, expected: OverlapClass
) -> None:
    assert overlap_class(a, b)[0] is expected


@pytest.mark.parametrize(
    ("left", "right", "intersecting", "disjoint"),
    [
        (
            AffiliationDateBasis.stated,
            AffiliationDateBasis.stated,
            OverlapClass.confirmed_overlap,
            OverlapClass.no_overlap,
        ),
        (
            AffiliationDateBasis.stated,
            AffiliationDateBasis.derived,
            OverlapClass.confirmed_overlap,
            OverlapClass.no_overlap,
        ),
        (
            AffiliationDateBasis.stated,
            AffiliationDateBasis.estimated,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
        (
            AffiliationDateBasis.stated,
            AffiliationDateBasis.single_year,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
        (
            AffiliationDateBasis.derived,
            AffiliationDateBasis.stated,
            OverlapClass.confirmed_overlap,
            OverlapClass.no_overlap,
        ),
        (
            AffiliationDateBasis.derived,
            AffiliationDateBasis.derived,
            OverlapClass.confirmed_overlap,
            OverlapClass.no_overlap,
        ),
        (
            AffiliationDateBasis.derived,
            AffiliationDateBasis.estimated,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
        (
            AffiliationDateBasis.derived,
            AffiliationDateBasis.single_year,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
        (
            AffiliationDateBasis.estimated,
            AffiliationDateBasis.stated,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
        (
            AffiliationDateBasis.estimated,
            AffiliationDateBasis.derived,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
        (
            AffiliationDateBasis.estimated,
            AffiliationDateBasis.estimated,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
        (
            AffiliationDateBasis.estimated,
            AffiliationDateBasis.single_year,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
        (
            AffiliationDateBasis.single_year,
            AffiliationDateBasis.stated,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
        (
            AffiliationDateBasis.single_year,
            AffiliationDateBasis.derived,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
        (
            AffiliationDateBasis.single_year,
            AffiliationDateBasis.estimated,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
        (
            AffiliationDateBasis.single_year,
            AffiliationDateBasis.single_year,
            OverlapClass.possible_overlap,
            OverlapClass.unknown,
        ),
    ],
)
def test_all_sixteen_basis_pairings_cover_intersecting_and_disjoint_ranges(
    left: AffiliationDateBasis,
    right: AffiliationDateBasis,
    intersecting: OverlapClass,
    disjoint: OverlapClass,
) -> None:
    def by_basis(
        basis: AffiliationDateBasis, start: int, end: int, *, single_year: int
    ) -> AffiliationInterval:
        if basis is AffiliationDateBasis.single_year:
            return AffiliationInterval(
                end=date(single_year, 12, 31),
                end_precision=DatePrecision.year,
                basis=basis,
            )
        return interval(start, end, basis)

    assert (
        overlap_class(
            by_basis(left, 2001, 2005, single_year=2004),
            by_basis(right, 2003, 2007, single_year=2004),
        )[0]
        is intersecting
    )
    assert (
        overlap_class(
            by_basis(left, 2001, 2002, single_year=2000),
            by_basis(right, 2005, 2007, single_year=1999),
        )[0]
        is disjoint
    )


def edge(
    person: str, record: str, *, event: str | None = None, dates: AffiliationInterval | None = None
) -> AffiliationEdge:
    key = "example-inc"
    return AffiliationEdge(
        edge_id=affiliation_edge_id(
            person_id=person,
            canonical_organization_key=key,
            organization_kind=AffiliationOrganizationKind.employer,
            subtype=RoleRecordSubtype.employment.value,
            source_record_id=record,
        ),
        person_id=person,
        household_id=f"household-{person}",
        organization_kind=AffiliationOrganizationKind.employer,
        organization_key=key,
        canonical_organization_key=key,
        organization_name="Example Inc.",
        subtype=RoleRecordSubtype.employment.value,
        interval=dates or interval(2001, 2005),
        source_record_id=record,
        underlying_event_key=event,
        source_url=f"https://example.test/{record}",
        source_kind="public",
        confidence=ClaimConfidence.high,
        normalization_rule=AffiliationNormalizationRule.organization_key,
    )


def test_dedupe_merges_underlying_event_sources() -> None:
    merged = dedupe_edges(
        [edge("subject", "r2", event="event"), edge("subject", "r1", event="event")]
    )
    assert len(merged) == 1
    assert merged[0].source_record_id == "r1"
    assert merged[0].additional_source_record_ids == ("r2",)


def test_dedupe_merges_overlapping_stated_intervals_without_event_key() -> None:
    merged = dedupe_edges(
        [
            edge("subject", "r1", dates=interval(2001, 2005)),
            edge("subject", "r2", dates=interval(2003, 2007)),
        ]
    )
    assert len(merged) == 1
    assert merged[0].additional_source_record_ids == ("r2",)


def test_dedupe_does_not_merge_an_estimated_interval_without_event_key() -> None:
    merged = dedupe_edges(
        [
            edge("subject", "r1", dates=interval(2001, 2005)),
            edge(
                "subject",
                "r2",
                dates=interval(2003, 2007, AffiliationDateBasis.estimated),
            ),
        ]
    )
    assert len(merged) == 2


def test_derive_paths_is_deterministic_and_only_points_subject_at_member() -> None:
    subject, member = edge("subject", "s"), edge("member", "m")
    args = dict(
        members=frozenset({"member"}),
        posture_of=lambda _: "established",
        aliases={},
        threshold=2,
        as_of=datetime(2026, 1, 1, tzinfo=timezone.utc),
        rebuild_version="test",
    )
    forward, skips = derive_paths([subject, member], **args)
    backward, _ = derive_paths([member, subject], **args)
    assert [path.path_id for path in forward] == [path.path_id for path in backward]
    assert forward[0].subject_person_id == "subject"
    assert forward[0].counterpart_person_id == "member"
    assert forward[0].common_organization is True
    assert not skips


def test_no_member_counterpart_is_counted() -> None:
    _, skips = derive_paths(
        [edge("subject", "s")],
        members=frozenset(),
        posture_of=lambda _: "x",
        aliases={},
        threshold=5,
        as_of=datetime(2026, 1, 1, tzinfo=timezone.utc),
        rebuild_version="test",
    )
    assert skips[0].reason is AffiliationSkipReason.no_member_counterpart


def test_member_edges_never_pair_with_the_same_member() -> None:
    _, skips = derive_paths(
        [edge("member", "r1", event="one"), edge("member", "r2", event="two")],
        members=frozenset({"member"}),
        posture_of=lambda _: "x",
        aliases={},
        threshold=5,
        as_of=datetime(2026, 1, 1, tzinfo=timezone.utc),
        rebuild_version="test",
    )
    assert [(skip.reason, skip.count) for skip in skips] == [(AffiliationSkipReason.self_pair, 1)]
