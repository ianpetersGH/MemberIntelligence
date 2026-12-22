"""The seed builder: the narrowing, and the one permitted re-anchoring (F9.10, F3.12)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime

import pytest

from mip_contracts.contact import ContactAnchor, ContactKind
from mip_contracts.domain import CanonicalRecord, Fact, NewFact, Person
from mip_contracts.enums import (
    DateStatus,
    Disambiguator,
    PersonKind,
    SeedIdentityAttribute,
    SourceKind,
)
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.research import ResearchSeed
from mip_contracts.research_anchor import AnchorClass, AnchorOrigin, ResearchAnchor
from mip_contracts.seed_identity import SEED_IDENTITY_FACT_CATEGORIES
from mip_contracts.testing import GOLDEN_MANUAL_SEED, GOLDEN_SNAPSHOTS, InMemoryStore
from mip_contracts.testing.golden import GOLDEN_RESEARCH_SEED, HH_JORDAN
from mip_research import (
    build_seed,
    seed_from_profile,
    seed_from_record,
    seed_from_snapshot,
    with_anchor,
)
from mip_research.seed import ANCHOR_CLASSES


def test_the_builder_reproduces_the_golden_seed_exactly() -> None:
    assert build_seed(GOLDEN_MANUAL_SEED) == GOLDEN_RESEARCH_SEED


def test_the_seed_is_a_frozen_typed_dataclass() -> None:
    seed = build_seed(GOLDEN_MANUAL_SEED)
    assert dataclasses.is_dataclass(seed)
    assert len(dataclasses.fields(seed)) == 12
    with pytest.raises(dataclasses.FrozenInstanceError):
        seed.name = "Someone Else"  # type: ignore[misc]


def test_a_canonical_record_contributes_only_the_whitelisted_attributes() -> None:
    """A record carrying behavioural attributes contributes none of them: nothing looks.

    ``street_address`` is a whitelisted key since ADR-0029 (issue #589): it is the seed's
    own typed field, so it is read from the record like ``spouse_name`` is."""
    record = CanonicalRecord(
        household_id=HouseholdId("hh-x"),
        label="Vale Household",
        people=[
            Person(
                person_id=PersonId("p1"),
                household_id=HouseholdId("hh-x"),
                full_name="Jane Doe",
                kind=PersonKind.candidate,
                age_band="40s",
            )
        ],
        municipality="Brooklyn, NY",
        attributes={
            "spouse_name": "John Doe",
            "occupation_hint": "fintech founder",
            "street_address": "638 Juniper Meadow Road",
            "season_pass_scans": 24,
            "lifetime_spend": 18_400,
        },
    )

    seed = seed_from_record(record, disambiguators=(Disambiguator.has_children,))

    rendered = repr(seed)
    assert seed.name == "Jane Doe"
    assert seed.municipality == "Brooklyn, NY"
    assert seed.street_address == "638 Juniper Meadow Road"
    assert "24" not in rendered and "18400" not in rendered


def test_a_canonical_record_selects_the_candidate_and_retains_the_spouse_anchor() -> None:
    household = HouseholdId("hh-couple")
    record = CanonicalRecord(
        household_id=household,
        label="Candidate Household",
        people=[
            Person(
                person_id=PersonId("person-1-spouse-sorts-first"),
                household_id=household,
                full_name="Alex Candidate",
                spouse_name="Phil Candidate",
                kind=PersonKind.household_member,
            ),
            Person(
                person_id=PersonId("person-2-candidate"),
                household_id=household,
                full_name="Phil Candidate",
                spouse_name="Alex Candidate",
                kind=PersonKind.candidate,
                age_band="30s",
            ),
        ],
        municipality="Cedar Lake, VT",
    )

    seed = seed_from_record(record)

    assert seed.name == "Phil Candidate"
    assert seed.spouse_name == "Alex Candidate"
    assert seed.age_band == "30s"
    assert seed.municipality == "Cedar Lake, VT"


def _manifest_seed(entry: dict[str, object]) -> ResearchSeed:
    value = dict(entry["seed"])  # type: ignore[arg-type]
    value["disambiguators"] = tuple(
        Disambiguator(item)
        for item in value["disambiguators"]  # type: ignore[union-attr]
    )
    return ResearchSeed(**value)  # type: ignore[arg-type]


def _identity_fact(
    household: HouseholdId,
    person: PersonId,
    attribute: SeedIdentityAttribute,
    value: object,
) -> NewFact:
    return NewFact(
        household_id=household,
        person_id=person,
        category=SEED_IDENTITY_FACT_CATEGORIES[attribute],
        body={"value": value},
        source_kind=SourceKind.operator_seed,
        source_ref="issue-235-seed-test",
        confidence=0.9,
        source_date=datetime(2026, 8, 12, tzinfo=UTC).date(),
        created_by="test:issue-235",
    )


def _persist_manifest_seed(store: InMemoryStore, entry: dict[str, object]) -> ResearchSeed:
    expected = _manifest_seed(entry)
    household = HouseholdId(str(entry["household_id"]))
    candidate_id = PersonId(f"{household}-candidate")
    people = []
    if expected.spouse_name:
        people.append(
            Person(
                person_id=PersonId(f"{household}-00-spouse"),
                household_id=household,
                full_name=expected.spouse_name,
                spouse_name=expected.name,
                kind=PersonKind.household_member,
            )
        )
    people.append(
        Person(
            person_id=candidate_id,
            household_id=household,
            full_name=expected.name,
            spouse_name=expected.spouse_name,
            kind=PersonKind.candidate,
            age_band=expected.age_band,
        )
    )
    store.create_household(
        household,
        str(entry["label"]),
        people=people,
        municipality=expected.municipality,
    )
    if expected.occupation_hint:
        store.append(
            _identity_fact(
                household,
                candidate_id,
                SeedIdentityAttribute.occupation_hint,
                expected.occupation_hint,
            )
        )
    if expected.disambiguators:
        store.append(
            _identity_fact(
                household,
                candidate_id,
                SeedIdentityAttribute.disambiguators,
                [item.value for item in expected.disambiguators],
            )
        )
    return seed_from_snapshot(store.snapshot(household))


def test_profile_seed_with_anchors_still_excludes_private_household_attributes() -> None:
    household = HouseholdId("hh-private-anchored")
    person_id = PersonId("person-private-anchored")
    profile = PersonProfile(
        profile_id=ProfileId("profile-private-anchored"),
        household_id=household,
        person_id=person_id,
        display_name="Jordan Example",
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref="fixture",
        instantiated_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    store = InMemoryStore()
    store.create_household(
        household,
        "Example Household",
        people=[
            Person(
                person_id=person_id,
                household_id=household,
                full_name="Jordan Example",
                kind=PersonKind.member,
            )
        ],
    )
    snapshot = store.snapshot(household).model_copy(
        update={
            "attributes": {
                "street_address": "638 Juniper Meadow Road",
                "dob": "1961-04-03",
                "lifetime_spend": 18400,
                "season_pass_visits": 24,
                "season_pass_scans": 19,
            }
        },
    )
    anchor = ResearchAnchor(
        household_id=household,
        person_id=person_id,
        profile_id=profile.profile_id,
        anchor_class=AnchorClass.occupation_hint,
        anchor_value="Landscape Architect",
        origin=AnchorOrigin.operator,
        origin_ref="fixture-anchor",
        recorded_by="fixture",
        recorded_at=datetime(2026, 9, 2, tzinfo=UTC),
    )

    seed = seed_from_profile(
        snapshot,
        profile,
        anchors={AnchorClass.occupation_hint: anchor},
    )

    assert seed.occupation_hint == "Landscape Architect"
    # A profile seed reads an address from an anchor row only, never from the snapshot.
    assert seed.street_address is None
    rendered = repr(seed)
    for forbidden in (
        "638 Juniper Meadow Road",
        "1961-04-03",
        "18400",
        "24",
        "19",
    ):
        assert forbidden not in rendered


def test_a_snapshot_contributes_no_slot_fact_or_graph_data() -> None:
    snapshot = GOLDEN_SNAPSHOTS["researched_thin"]
    seed = seed_from_snapshot(snapshot)

    rendered = repr(seed)
    assert seed.municipality == "Brooklyn, NY"
    for fact in snapshot.facts:
        assert str(fact.body) not in rendered
    for slot in snapshot.slots:
        assert slot.slot_name not in rendered
    assert snapshot.household_id == HH_JORDAN


def test_snapshot_identity_extensions_require_person_owned_facts() -> None:
    original = GOLDEN_SNAPSHOTS["researched_thin"]
    poisoned = original.model_copy(
        update={
            "attributes": {
                **original.attributes,
                "phone": "202-555-0142",
                "email": "relative@example.com",
                "birth_date": "1980-01-01",
                "aliases": ["Relative Name"],
            }
        }
    )
    assert seed_from_snapshot(poisoned) == seed_from_snapshot(original)


@pytest.mark.parametrize("anchor", ANCHOR_CLASSES)
def test_every_shared_anchor_class_reanchors_through_its_typed_seed_field(
    anchor: str,
) -> None:
    """F3.12's recovery path: an anchor arrives from the append tier, the run repeats once."""
    values = {
        "municipality": "Boulder, CO",
        "occupation_hint": "Vale Payments",
        "spouse_name": "Morgan Vale",
        "street_address": "638 Juniper Meadow Road",
        "phone": "202-555-0142",
        "email": "jane@example.com",
        "birth_date": "1980-05-03",
        "alias": "Janie",
    }
    seed = build_seed(GOLDEN_MANUAL_SEED)
    re_anchored = with_anchor(seed, anchor=anchor, value=values[anchor])

    assert isinstance(re_anchored, ResearchSeed)
    if anchor == "phone":
        assert ContactAnchor(ContactKind.phone, values[anchor]) in re_anchored.contact_anchors
    elif anchor == "email":
        assert ContactAnchor(ContactKind.email, values[anchor]) in re_anchored.contact_anchors
    elif anchor == "birth_date":
        assert re_anchored.birth_date == date(1980, 5, 3)
    elif anchor == "alias":
        assert re_anchored.aliases == ("Janie",)
    else:
        assert getattr(re_anchored, anchor) == values[anchor]


def test_anchor_classes_follow_the_shared_persisted_enum() -> None:
    """ADR-0029 (issue #589): a street address re-anchors a parked household like a
    municipality, an employer hint or a spouse name does; the list stays closed."""
    seed = build_seed(GOLDEN_MANUAL_SEED)
    assert tuple(anchor.value for anchor in AnchorClass) == ANCHOR_CLASSES

    re_anchored = with_anchor(seed, anchor="street_address", value="638 Juniper Meadow Road")

    assert re_anchored.street_address == "638 Juniper Meadow Road"
    assert dataclasses.replace(re_anchored, street_address=None) == seed
    with pytest.raises(ValueError, match="not a permitted disambiguating anchor"):
        with_anchor(seed, anchor="folio", value="private operator note")


def _identity_fact(
    household: HouseholdId,
    person_id: PersonId,
    category: str,
    value: object,
    *,
    body: dict[str, object] | None = None,
    source_date: date = date(2026, 9, 8),
) -> NewFact:
    return NewFact(
        household_id=household,
        person_id=person_id,
        category=f"identity.{category}",
        body={"value": value, **(body or {})},
        source_kind=SourceKind.operator_seed,
        source_ref=f"seed:{category}",
        confidence=0.9,
        source_date=source_date,
        date_status=DateStatus.dated,
        created_by="test",
    )


def test_profile_seed_unions_owned_identity_facts_name_variants_and_typed_anchors() -> None:
    household = HouseholdId("hh-profile-extensions")
    person_id = PersonId("person-profile-extensions")
    relative_id = PersonId("person-relative-extensions")
    profile_id = ProfileId("profile-extensions")
    store = InMemoryStore()
    store.create_household(
        household,
        "Profile Extensions",
        people=[
            Person(
                person_id=person_id,
                household_id=household,
                full_name="Jane Doe",
                name_variants=["Janie"],
                spouse_name="John Doe",
                kind=PersonKind.candidate,
                age_band="unknown",
            ),
            Person(
                person_id=relative_id,
                household_id=household,
                full_name="John Doe",
                kind=PersonKind.household_member,
                age_band="50s",
            ),
        ],
        municipality="Alderbrook, NY",
    )
    for fact in (
        _identity_fact(household, person_id, "phone", "202-555-0142"),
        _identity_fact(household, person_id, "aliases", ["Jane A. Doe"]),
        _identity_fact(
            household,
            person_id,
            "birth_date",
            "1980-05-01",
            body={"precision": "month", "verified_by": "operator"},
        ),
        _identity_fact(household, relative_id, "email", "relative@example.com"),
        _identity_fact(
            household,
            relative_id,
            "birth_date",
            "1970-01-01",
            body={"precision": "exact", "verified_by": "operator"},
        ),
    ):
        store.append(fact)
    profile = PersonProfile(
        profile_id=profile_id,
        household_id=household,
        person_id=person_id,
        display_name="Jane Doe",
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref="test",
        instantiated_at=datetime(2026, 9, 8, tzinfo=UTC),
    )
    anchors = {
        AnchorClass.email: ResearchAnchor(
            household_id=household,
            person_id=person_id,
            profile_id=profile_id,
            anchor_class=AnchorClass.email,
            anchor_value="JANE@EXAMPLE.COM",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-email",
            recorded_by="operator",
            recorded_at=datetime(2026, 9, 8, tzinfo=UTC),
        ),
        AnchorClass.alias: ResearchAnchor(
            household_id=household,
            person_id=person_id,
            profile_id=profile_id,
            anchor_class=AnchorClass.alias,
            anchor_value="Jayne Doe",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-alias",
            recorded_by="operator",
            recorded_at=datetime(2026, 9, 8, tzinfo=UTC),
        ),
    }

    snapshot = store.snapshot(household)
    owned_phone = next(fact for fact in snapshot.facts if fact.category == "identity.phone")
    provider_phone = Fact.model_validate(
        {
            **owned_phone.model_dump(),
            "fact_id": "fact-provider-contact",
            "source_kind": SourceKind.llm_research,
            "source_url": "https://source.example/contact",
            "research_run_id": "run-provider-contact",
            "body": {"value": "202-555-0999"},
            "retrieved_at": owned_phone.retrieved_at.replace(year=2027),
        }
    )
    snapshot = snapshot.model_copy(update={"facts": [*snapshot.facts, provider_phone]})
    seed = seed_from_profile(snapshot, profile, anchors=anchors)

    assert seed.birth_date == date(1980, 5, 1)
    assert seed.birth_date_precision.value == "month"
    assert seed.contact_anchors == (
        ContactAnchor(ContactKind.phone, "202-555-0142"),
        ContactAnchor(ContactKind.email, "JANE@EXAMPLE.COM"),
    )
    assert seed.aliases == ("Janie", "Jane A. Doe", "Jayne Doe")
    assert "relative@example.com" not in repr(seed)
    assert "1970-01-01" not in repr(seed)
    for wrong_owner in (
        {"person_id": relative_id},
        {"profile_id": ProfileId("other-profile")},
        {"household_id": HouseholdId("other-household")},
        {"anchor_class": AnchorClass.phone},
    ):
        foreign_anchor = anchors[AnchorClass.email].model_copy(update=wrong_owner)
        with pytest.raises(ValueError, match="does not belong"):
            seed_from_profile(
                store.snapshot(household),
                profile,
                anchors={AnchorClass.email: foreign_anchor},
            )


def test_profile_birth_date_uses_the_newest_owned_fact_effective_at_snapshot_time() -> None:
    household = HouseholdId("hh-profile-birth-history")
    person_id = PersonId("person-profile-birth-history")
    profile_id = ProfileId("profile-birth-history")
    store = InMemoryStore()
    store.create_household(
        household,
        "Birth History",
        people=[
            Person(
                person_id=person_id,
                household_id=household,
                full_name="Jane Doe",
                kind=PersonKind.candidate,
            )
        ],
        municipality="Alderbrook, NY",
    )
    old_id = store.append(
        _identity_fact(
            household,
            person_id,
            "birth_date",
            "1980-05-03",
            body={"precision": "exact", "verified_by": "operator"},
            source_date=date(2020, 1, 1),
        )
    )
    store.append(
        _identity_fact(
            household,
            person_id,
            "birth_date",
            "1981-06-04",
            body={"precision": "exact", "verified_by": "operator"},
            source_date=date(2026, 1, 1),
        )
    )
    profile = PersonProfile(
        profile_id=profile_id,
        household_id=household,
        person_id=person_id,
        display_name="Jane Doe",
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref="test",
        instantiated_at=datetime(2026, 9, 8, tzinfo=UTC),
    )

    current = seed_from_profile(store.snapshot(household), profile)
    historical_snapshot = store.snapshot(
        household,
        as_of=datetime(2025, 1, 1, tzinfo=UTC),
    )
    historical = seed_from_profile(historical_snapshot, profile)

    assert current.birth_date == date(1981, 6, 4)
    assert historical.birth_date == date(1980, 5, 3)
    assert [fact.fact_id for fact in historical_snapshot.facts] == [old_id]


def test_seed_from_profile_without_anchors_and_never_coopts_other_adult() -> None:
    """A profile holder is the sole subject name; another profiled adult is never co-opted as spouse (#280 rail)."""
    hh_id = HouseholdId("hh-two-adults")
    p1_id = PersonId("p1-alice")
    p2_id = PersonId("p2-bob")
    snapshot = (
        InMemoryStore()
        .snapshot(
            HouseholdId("hh-temp"),
        )
        .model_copy(
            update={
                "household_id": hh_id,
                "people": [
                    Person(
                        person_id=p1_id,
                        household_id=hh_id,
                        full_name="Alice Candidate",
                        kind=PersonKind.candidate,
                        age_band="40s",
                    ),
                    Person(
                        person_id=p2_id,
                        household_id=hh_id,
                        full_name="Bob Spouse",
                        kind=PersonKind.candidate,
                        age_band="40s",
                    ),
                ],
                "attributes": {SeedIdentityAttribute.municipality.value: "Boulder, CO"},
            }
        )
    )
    profile = PersonProfile(
        profile_id=ProfileId("prof-alice"),
        household_id=hh_id,
        person_id=p1_id,
        display_name="Alice Candidate",
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref="test",
        instantiated_at=datetime.now(UTC),
    )

    seed = seed_from_profile(snapshot, profile)
    assert seed.name == "Alice Candidate"
    assert seed.municipality == "Boulder, CO"
    assert seed.spouse_name is None
    assert seed.occupation_hint is None
    assert seed.age_band == "40s"


def test_seed_from_profile_with_anchors_overrides_and_respects_withdrawals() -> None:
    hh_id = HouseholdId("hh-anchored")
    p_id = PersonId("p-freddie")
    prof_id = ProfileId("prof-freddie")
    snapshot = (
        InMemoryStore()
        .snapshot(
            HouseholdId("hh-temp"),
        )
        .model_copy(
            update={
                "household_id": hh_id,
                "people": [
                    Person(
                        person_id=p_id,
                        household_id=hh_id,
                        full_name="Freddie Candidate",
                        kind=PersonKind.candidate,
                        age_band="50s",
                    ),
                ],
                "attributes": {SeedIdentityAttribute.municipality.value: "Denver, CO"},
            }
        )
    )
    profile = PersonProfile(
        profile_id=prof_id,
        household_id=hh_id,
        person_id=p_id,
        display_name="Freddie Candidate",
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref="test",
        instantiated_at=datetime.now(UTC),
    )

    anchors = {
        AnchorClass.municipality: ResearchAnchor(
            household_id=hh_id,
            person_id=p_id,
            profile_id=prof_id,
            anchor_class=AnchorClass.municipality,
            anchor_value="Aspen, CO",
            origin=AnchorOrigin.operator,
            origin_ref="ref-1",
            recorded_by="op",
            recorded_at=datetime.now(UTC),
        ),
        AnchorClass.occupation_hint: ResearchAnchor(
            household_id=hh_id,
            person_id=p_id,
            profile_id=prof_id,
            anchor_class=AnchorClass.occupation_hint,
            anchor_value="Physician",
            origin=AnchorOrigin.operator,
            origin_ref="ref-2",
            recorded_by="op",
            recorded_at=datetime.now(UTC),
        ),
        AnchorClass.spouse_name: ResearchAnchor(
            household_id=hh_id,
            person_id=p_id,
            profile_id=prof_id,
            anchor_class=AnchorClass.spouse_name,
            anchor_value="Dana Candidate",
            origin=AnchorOrigin.operator,
            origin_ref="ref-3",
            recorded_by="op",
            recorded_at=datetime.now(UTC),
        ),
        AnchorClass.street_address: ResearchAnchor(
            household_id=hh_id,
            person_id=p_id,
            profile_id=prof_id,
            anchor_class=AnchorClass.street_address,
            anchor_value="638 Juniper Meadow Road",
            origin=AnchorOrigin.operator,
            origin_ref="ref-4",
            recorded_by="op",
            recorded_at=datetime.now(UTC),
        ),
    }

    seed = seed_from_profile(snapshot, profile, anchors=anchors)
    assert seed.name == "Freddie Candidate"
    assert seed.municipality == "Aspen, CO"
    assert seed.occupation_hint == "Physician"
    assert seed.spouse_name == "Dana Candidate"
    assert seed.street_address == "638 Juniper Meadow Road"

    # With withdrawal row for occupation_hint
    anchors_with_withdrawal = {
        **anchors,
        AnchorClass.occupation_hint: ResearchAnchor(
            household_id=hh_id,
            person_id=p_id,
            profile_id=prof_id,
            anchor_class=AnchorClass.occupation_hint,
            anchor_value="none",
            origin=AnchorOrigin.operator,
            origin_ref="ref-withdraw",
            recorded_by="op",
            recorded_at=datetime.now(UTC),
            supersedes_anchor_id=anchors[AnchorClass.occupation_hint].anchor_id,
        ),
    }
    seed2 = seed_from_profile(snapshot, profile, anchors=anchors_with_withdrawal)
    assert seed2.occupation_hint is None
    assert seed2.municipality == "Aspen, CO"
    assert seed2.spouse_name == "Dana Candidate"
    assert seed2.street_address == "638 Juniper Meadow Road"
