"""Issue #525 S3.3: pure retrieval-anchor derivation rules."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from mip_contracts.enums import Disambiguator
from mip_contracts.research import ResearchSeed
from mip_contracts.research_anchor import AnchorClass
from mip_contracts.retrieval import AdmittedRetrievalResult, DateBasis, RetrievedSource
from mip_research import (
    build_person_research_request,
    interpret_person_research_run,
    union_person_research_runs,
)
from mip_research.retrieval_anchors import (
    AnchorDisposition,
    DerivedAnchor,
    derive_anchors,
    independent_source_origin_pairs,
    independent_source_origins,
)
from mip_research.retrieval_interpretation import ResolvedAnchor


def _request(*, version: str = "2"):
    return build_person_research_request(
        ResearchSeed(
            name="Ada North",
            spouse_name="River North",
            municipality="Alderbrook, NY",
            age_band="40s",
            occupation_hint="Northstar Systems founder",
            disambiguators=(Disambiguator.employer_hint,),
        ),
        repeat_ordinal=1,
        version=version,
    )


def _resolved(
    kind: str,
    value: str,
    source_url: str,
    source_date: str = "undated",
) -> dict[str, str]:
    return {
        "kind": kind,
        "value": value,
        "source_url": source_url,
        "source_date": source_date,
    }


def _claim(source_url: str) -> dict[str, str]:
    return {
        "category": "family",
        "state": "CONFIRMED",
        "claim": "Ada North is married to River North.",
        "source_url": source_url,
        "source_date": "undated",
        "confidence": "high",
    }


def _result(
    *,
    status: str = "CONFIRMED",
    resolved: tuple[dict[str, str], ...] = (),
    source_urls: tuple[str, ...] = (),
    claims: tuple[dict[str, str], ...] = (),
    version: str = "2",
) -> AdmittedRetrievalResult:
    output: dict[str, object] = {
        "identity_status": status,
        "identity_anchors_used": ["name", "employer"] if status == "CONFIRMED" else ["name"],
        "claims": list(claims),
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
    }
    if version in {"2", "2.1", "2.2"}:
        output["resolved_anchors"] = list(resolved)
    return AdmittedRetrievalResult(
        structured_output=output,
        sources=tuple(
            RetrievedSource(url=url, date_basis=DateBasis.undated) for url in source_urls
        ),
    )


def _union(
    *results: AdmittedRetrievalResult,
    version: str = "2",
):
    request = _request(version=version)
    return union_person_research_runs(
        interpret_person_research_run(request, result) for result in results
    )


def _typed_union(*runs: tuple[dict[str, str], ...]):
    """Stand in for S4's v4 schema while exercising S3's downstream class mapping."""
    request = _request(version="2.2")
    interpretations = []
    for resolved in runs:
        urls = tuple(dict.fromkeys(item["source_url"] for item in resolved))
        result = _result(source_urls=urls, version="2.2")
        interpretation = interpret_person_research_run(request, result)
        typed = tuple(
            ResolvedAnchor(
                kind=item["kind"],
                value=item["value"],
                source_url=item["source_url"],
                source_date=(
                    None
                    if item.get("source_date", "undated") == "undated"
                    else date.fromisoformat(item["source_date"])
                ),
            )
            for item in resolved
        )
        interpretations.append(replace(interpretation, resolved_anchors=typed))
    return union_person_research_runs(interpretations)


def test_agreement_yields_one_anchor_per_class_with_the_first_original_value_and_page() -> None:
    town_url = "https://example.com/town"
    employer_url = "https://example.com/employer"
    spouse_url = "https://example.com/spouse"
    first = _result(
        resolved=(
            _resolved("municipality", "  Alderbrook,   NY. ", town_url, "2026-08-30"),
            _resolved("employer", "Ｎｏｒｔｈｓｔａｒ Systems.", employer_url),
            _resolved("spouse", "Dr. River M. North", spouse_url),
        ),
        source_urls=(town_url, employer_url),
        claims=(_claim(spouse_url),),
    )
    second = _result(
        resolved=(
            _resolved("municipality", "alderbrook, ny", town_url),
            _resolved("employer", "northstar systems", employer_url),
            _resolved("spouse", "River North.", spouse_url),
        ),
        source_urls=(town_url, employer_url, spouse_url),
    )

    anchors, disposition, reasons = derive_anchors(_union(first, second))

    assert anchors == (
        DerivedAnchor(
            AnchorClass.municipality,
            "  Alderbrook,   NY. ",
            town_url,
            date(2026, 8, 30),
        ),
        DerivedAnchor(
            AnchorClass.occupation_hint,
            "Ｎｏｒｔｈｓｔａｒ Systems.",
            employer_url,
            None,
        ),
        DerivedAnchor(AnchorClass.spouse_name, "Dr. River M. North", spouse_url, None),
    )
    assert disposition is AnchorDisposition.anchored
    assert reasons == ()


def test_disagreement_drops_only_that_class_and_keeps_an_agreeing_class() -> None:
    town_url = "https://example.com/town"
    first = _result(
        resolved=(
            _resolved("municipality", "Alderbrook, NY", town_url),
            _resolved("employer", "Northstar", "https://example.com/a"),
        ),
        source_urls=(town_url, "https://example.com/a"),
    )
    second = _result(
        resolved=(
            _resolved("municipality", "alderbrook, ny.", town_url),
            _resolved("employer", "Southstar", "https://example.com/b"),
        ),
        source_urls=(town_url, "https://example.com/b"),
    )

    anchors, disposition, reasons = derive_anchors(_union(first, second))

    assert [anchor.anchor_class for anchor in anchors] == [AnchorClass.municipality]
    assert disposition is AnchorDisposition.anchored
    assert reasons == ("occupation_hint: disagreement across runs",)


def test_disagreement_in_every_stated_class_is_conflicting() -> None:
    first = _result(
        resolved=(
            _resolved("employer", "Northstar", "https://example.com/a"),
            _resolved("spouse", "River North", "https://example.com/c"),
        ),
        source_urls=("https://example.com/a", "https://example.com/c"),
    )
    second = _result(
        resolved=(
            _resolved("employer", "Southstar", "https://example.com/b"),
            _resolved("spouse", "Morgan North", "https://example.com/d"),
        ),
        source_urls=("https://example.com/b", "https://example.com/d"),
    )

    anchors, disposition, reasons = derive_anchors(_union(first, second))

    assert anchors == ()
    assert disposition is AnchorDisposition.conflicting
    assert reasons == (
        "occupation_hint: disagreement across runs",
        "spouse_name: disagreement across runs",
    )


def test_independent_source_origins_require_distinct_runs_classes_and_origins() -> None:
    same_page = "https://www.identity.example.test/people/ada"
    same_page_union = _union(
        _result(
            resolved=(
                _resolved("municipality", "Alderbrook, NY", same_page),
                _resolved("employer", "Northstar", same_page),
            ),
            source_urls=(same_page,),
        ),
        _result(
            resolved=(
                _resolved(
                    "municipality", "alderbrook, ny", "http://identity.example.test/people/ada"
                ),
                _resolved("employer", "northstar", "http://identity.example.test/people/ada"),
            ),
            source_urls=("http://identity.example.test/people/ada",),
        ),
    )
    assert independent_source_origins(same_page_union) == frozenset()
    assert independent_source_origin_pairs(same_page_union) == frozenset()

    independent_union = _union(
        _result(
            resolved=(
                _resolved("municipality", "Alderbrook, NY", "https://registry.example.com/ada"),
            ),
            source_urls=("https://registry.example.com/ada",),
        ),
        _result(
            resolved=(_resolved("employer", "Northstar", "https://press.example.org/ada"),),
            source_urls=("https://press.example.org/ada",),
        ),
    )
    assert independent_source_origins(independent_union) == {
        "example.com",
        "example.org",
    }
    assert independent_source_origin_pairs(independent_union) == {("example.com", "example.org")}


def test_v1_only_confirmation_has_no_anchor_and_no_confirmation_is_unconfirmed() -> None:
    v1 = derive_anchors(_union(_result(version="1"), version="1"))
    unconfirmed = derive_anchors(_union(_result(status="AMBIGUOUS")))

    assert v1 == ((), AnchorDisposition.no_anchor, ())
    assert unconfirmed == ((), AnchorDisposition.unconfirmed, ())


def test_incidental_phone_text_no_longer_discards_an_otherwise_valid_anchor() -> None:
    town_url = "https://example.com/town"
    employer_url = "https://example.com/employer"
    result = _result(
        resolved=(
            _resolved("employer", "Northstar 917-555-0142", employer_url),
            _resolved("municipality", "Alderbrook, NY", town_url),
        ),
        source_urls=(employer_url, town_url),
    )

    anchors, disposition, reasons = derive_anchors(_union(result))

    assert [anchor.anchor_class for anchor in anchors] == [
        AnchorClass.occupation_hint,
        AnchorClass.municipality,
    ]
    assert disposition is AnchorDisposition.anchored
    assert reasons == ()


def test_typed_contact_birth_date_and_alias_anchors_survive_double_confirmation() -> None:
    source_url = "https://example.com/profile"
    values = (
        _resolved("phone", "(202) 555-0142", source_url),
        _resolved("email", "Jane@Example.com", source_url),
        _resolved("birth_date", "1980-05-03", source_url),
        _resolved("alias", "Janie Doe", source_url),
    )
    anchors, disposition, reasons = derive_anchors(
        _typed_union(
            values,
            (
                _resolved("phone", "202-555-0142", source_url),
                _resolved("email", "jane@example.com", source_url),
                _resolved("birth_date", "1980-05-03", source_url),
                _resolved("alias", "janie doe", source_url),
            ),
        )
    )

    assert [anchor.anchor_class for anchor in anchors] == [
        AnchorClass.phone,
        AnchorClass.email,
        AnchorClass.birth_date,
        AnchorClass.alias,
    ]
    assert anchors[0].value == "(202) 555-0142"
    assert anchors[1].value == "Jane@Example.com"
    assert disposition is AnchorDisposition.anchored
    assert reasons == ()


@pytest.mark.parametrize(
    ("kind", "value", "reason"),
    [
        ("phone", "555", "phone: invalid phone"),
        ("email", "jane at example dot com", "email: invalid email"),
        ("birth_date", "1980-05", "birth_date: invalid birth date"),
        ("alias", "Janie 2", "alias: invalid alias"),
    ],
)
def test_typed_anchor_kinds_refuse_values_of_the_wrong_shape(
    kind: str, value: str, reason: str
) -> None:
    source_url = "https://example.com/profile"
    anchors, disposition, reasons = derive_anchors(
        _typed_union((_resolved(kind, value, source_url),))
    )
    assert anchors == ()
    assert disposition is AnchorDisposition.conflicting
    assert reasons == (reason,)


def test_an_address_stated_as_a_municipality_is_dropped_as_the_wrong_field_shape() -> None:
    """A municipality is a town or region; an address is a different kind of value with its
    own class (ADR-0029). The drop is a field-shape judgement, not a contact-detail one."""
    result = _result(
        resolved=(
            _resolved("municipality", "12 Main Street", "https://example.com/town"),
            _resolved("employer", "Northstar", "https://example.com/employer"),
        ),
        source_urls=("https://example.com/town", "https://example.com/employer"),
    )

    anchors, disposition, reasons = derive_anchors(_union(result))

    assert [anchor.anchor_class for anchor in anchors] == [AnchorClass.occupation_hint]
    assert disposition is AnchorDisposition.anchored
    assert reasons == ("municipality: invalid municipality",)


def _hand_built_union(*runs: tuple[tuple[dict[str, str], ...], tuple[str, ...]]):
    """Exercise the current provider schema, interpretation and union before derivation."""
    request = _request(version="2.2")
    interpretations = []
    for resolved, source_urls in runs:
        result = _result(resolved=resolved, source_urls=source_urls, version="2.2")
        interpretation = interpret_person_research_run(request, result)
        assert interpretation.boundary_error is None
        interpretations.append(interpretation)
    return union_person_research_runs(interpretations)


def test_a_street_address_kind_becomes_the_fourth_anchor_class() -> None:
    """ADR-0029 (issue #589): a provider label of ``street_address`` derives
    an ``AnchorClass.street_address`` anchor, first spelling and page kept."""
    deed_url = "https://example.com/deed"
    roll_url = "https://example.com/assessment-roll"
    union = _hand_built_union(
        (
            (
                _resolved("street_address", "638 Juniper Meadow Road", deed_url, "2026-08-30"),
                _resolved("employer", "Northstar", "https://example.com/employer"),
            ),
            (deed_url, "https://example.com/employer"),
        ),
        ((_resolved("street_address", "  638 juniper meadow road. ", roll_url),), (roll_url,)),
    )

    anchors, disposition, reasons = derive_anchors(union)

    assert anchors == (
        DerivedAnchor(
            anchor_class=AnchorClass.street_address,
            value="638 Juniper Meadow Road",
            source_url=deed_url,
            source_date=date(2026, 8, 30),
        ),
        DerivedAnchor(
            anchor_class=AnchorClass.occupation_hint,
            value="Northstar",
            source_url="https://example.com/employer",
            source_date=None,
        ),
    )
    assert disposition is AnchorDisposition.anchored
    assert reasons == ()


def test_disagreeing_street_addresses_drop_only_the_disagreement() -> None:
    """The retrieval rules never vote: "Road" and "Rd." are a disagreement, and the class
    is dropped while the employer anchor survives. A value carrying a phone number is
    remains source-shaped even when it includes incidental contact text."""
    deed_url = "https://example.com/deed"
    disagreeing = _hand_built_union(
        (
            (
                _resolved("street_address", "638 Juniper Meadow Road", deed_url),
                _resolved("employer", "Northstar", "https://example.com/employer"),
            ),
            (deed_url, "https://example.com/employer"),
        ),
        (
            (_resolved("street_address", "638 Juniper Meadow Rd.", "https://example.com/roll"),),
            ("https://example.com/roll",),
        ),
    )

    anchors, disposition, reasons = derive_anchors(disagreeing)

    assert [anchor.anchor_class for anchor in anchors] == [AnchorClass.occupation_hint]
    assert disposition is AnchorDisposition.anchored
    assert reasons == ("street_address: disagreement across runs",)

    phone_bearing = _hand_built_union(
        (
            (
                _resolved("street_address", "638 Juniper Meadow Road, 202-555-0142", deed_url),
                _resolved("employer", "Northstar", "https://example.com/employer"),
            ),
            (deed_url, "https://example.com/employer"),
        ),
    )

    anchors, disposition, reasons = derive_anchors(phone_bearing)

    assert [anchor.anchor_class for anchor in anchors] == [
        AnchorClass.street_address,
        AnchorClass.occupation_hint,
    ]
    assert disposition is AnchorDisposition.anchored
    assert reasons == ()
