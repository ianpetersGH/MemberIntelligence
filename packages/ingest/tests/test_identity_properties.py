"""Deterministic property checks for the identity spine (Phase 7.14 Item 1)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from hypothesis import given, settings
from hypothesis import strategies as st

from mip_contracts.enums import IdentitySourceKind, PersonKind
from mip_contracts.identity import SourceRecordRef
from mip_contracts.testing import InMemoryStore
from mip_ingest.canonical import AGE_BANDS, normalize_municipality, normalize_name, person_key
from mip_ingest.identity import resolve_person

PROPERTY_SETTINGS = settings(
    derandomize=True,
    database=None,
    deadline=None,
    max_examples=60,
)
NOW = datetime(2026, 8, 5, 12, 0, tzinfo=UTC)
MUNICIPALITY = "Alderbrook, NY"
WORD = st.text(
    alphabet=st.characters(min_codepoint=ord("a"), max_codepoint=ord("z")),
    min_size=2,
    max_size=10,
).map(str.title)
CASE_INSENSITIVE_TEXT = st.text(
    alphabet=st.one_of(
        st.characters(min_codepoint=0x20, max_codepoint=0x7E),
        st.sampled_from("éÉñÑöÖ"),
    ),
    max_size=80,
)


@PROPERTY_SETTINGS
@given(CASE_INSENSITIVE_TEXT)
def test_normalization_is_idempotent_and_case_insensitive(value: str) -> None:
    for normalizer in (normalize_name, normalize_municipality):
        normalized = normalizer(value)
        assert normalizer(normalized) == normalized
        assert normalizer(value.lower()) == normalizer(value.upper())

    municipality = "Alderbrook, NY"
    assert person_key(value, municipality) == person_key(value.upper(), municipality.upper())


@st.composite
def _distinguishing_identity_case(
    draw: st.DrawFn,
) -> tuple[str, str | None, str, str, str | None, str]:
    first = draw(WORD)
    last = draw(WORD)
    distinguishing_field = draw(st.sampled_from(("middle", "suffix", "age_band", "spouse_name")))
    age_a = "40s"
    age_b = "40s"
    spouse_a: str | None = None
    spouse_b: str | None = None

    if distinguishing_field == "middle":
        name_a = f"{first} A {last}"
        name_b = f"{first} B {last}"
    elif distinguishing_field == "suffix":
        name_a = f"{first} {last} Jr"
        name_b = f"{first} {last} Sr"
    elif distinguishing_field == "age_band":
        name_a = name_b = f"{first} {last}"
        ages = draw(st.permutations(AGE_BANDS))
        age_a, age_b = ages[:2]
    else:
        name_a = name_b = f"{first} {last}"
        spouse_first, spouse_last = draw(st.lists(WORD, min_size=2, max_size=2, unique=True))
        spouse_a = f"{spouse_first} {spouse_last}"
        spouse_b = f"{spouse_last} {spouse_first}"

    return name_a, spouse_a, age_a, name_b, spouse_b, age_b


@PROPERTY_SETTINGS
@given(_distinguishing_identity_case())
def test_distinct_distinguishing_fields_never_auto_merge(
    case: tuple[str, str | None, str, str, str | None, str],
) -> None:
    name_a, spouse_a, age_a, name_b, spouse_b, age_b = case
    store = InMemoryStore()
    applicable = {spec.slot_name for spec in store.inventory}

    def source_ref(upstream_id: str) -> SourceRecordRef:
        return SourceRecordRef(
            source_kind=IdentitySourceKind.manual_seed,
            upstream_id=upstream_id,
            observed_at=NOW,
            payload_fingerprint=hashlib.sha256(upstream_id.encode()).hexdigest(),
        )

    first = resolve_person(
        store,
        ref=source_ref("identity-property-a"),
        full_name=name_a,
        municipality=MUNICIPALITY,
        age_band=age_a,
        spouse_name=spouse_a,
        kind=PersonKind.candidate,
        label=f"{name_a} household",
        applicable=applicable,
    )
    second = resolve_person(
        store,
        ref=source_ref("identity-property-b"),
        full_name=name_b,
        municipality=MUNICIPALITY,
        age_band=age_b,
        spouse_name=spouse_b,
        kind=PersonKind.candidate,
        label=f"{name_b} household",
        applicable=applicable,
    )

    assert second.person_id != first.person_id
    assert second.attached is False
    assert second.household_id != first.household_id
    assert store.open_identity_holds()
