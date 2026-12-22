"""The #283 composition adapter projects profile scores without opening scoring imports."""

from __future__ import annotations

from datetime import UTC, date, datetime

from mip_contracts.assessment import HouseholdAssessment
from mip_contracts.config import AppConfig
from mip_contracts.domain import NewFact, Person, ScoreRow
from mip_contracts.enums import PersonKind, SourceKind
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.ingest import DateRange
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.bridges import (
    build_digest_inputs,
    make_result_sink,
    profile_score_adapter,
)
from mip_scoring import stages as scoring_stages

NOW = datetime(2026, 8, 14, tzinfo=UTC)
HOUSEHOLD = HouseholdId("hh-283-profile-score")


def _profile(person_id: PersonId, *, origin: bool = False) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person_id}"),
        household_id=HOUSEHOLD,
        person_id=person_id,
        display_name=str(person_id).title(),
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"patron_crm:{person_id}",
        instantiated_at=NOW,
        is_origin_profile=origin,
    )


def test_multi_profile_scoring_aggregates_an_assessment_before_persistence() -> None:
    store = InMemoryStore()
    alice, bob = PersonId("alice"), PersonId("bob")
    store.create_household(
        HOUSEHOLD,
        "Profile score household",
        people=[
            Person(
                person_id=alice,
                household_id=HOUSEHOLD,
                full_name="Alice",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=bob,
                household_id=HOUSEHOLD,
                full_name="Bob",
                kind=PersonKind.household_member,
            ),
        ],
    )
    store.instantiate_profile(_profile(alice, origin=True))
    store.instantiate_profile(_profile(bob))
    ctx = StageContext(
        record=store.snapshot(HOUSEHOLD),
        stage="score",
        config=StageConfig(
            name="score",
            semantics="route",
            settings={
                "store": store,
                "profile_score_adapter": profile_score_adapter,
            },
        ),
    )

    result = scoring_stages.score(ctx)

    row = ScoreRow.model_validate(result.detail["score"])
    assessment = HouseholdAssessment.model_validate(result.detail["assessment"])
    assert row.fit == (assessment.opportunity_point or 0.0)
    assert len(result.detail["household_projection"]["profiles"]) == 2
    make_result_sink(store)(HOUSEHOLD, "score", result)
    assert store.latest_assessment(HOUSEHOLD) == assessment
    receipt = store.latest_household_projection(HOUSEHOLD)
    assert receipt is not None
    assert tuple(item.person_id for item in receipt.projection.profiles) == (alice, bob)
    digest = build_digest_inputs(
        store,
        AppConfig(),
        period=DateRange(start=date(2026, 8, 10), end=date(2026, 8, 16)),
    )
    [view] = digest.promising_thin
    assert view.assessment == assessment


def test_one_profile_scoring_takes_the_same_assessment_projection_path() -> None:
    store = InMemoryStore()
    alice = PersonId("alice")
    store.create_household(
        HOUSEHOLD,
        "One profile score household",
        people=[
            Person(
                person_id=alice,
                household_id=HOUSEHOLD,
                full_name="Alice",
                kind=PersonKind.candidate,
            )
        ],
    )
    store.instantiate_profile(_profile(alice, origin=True))
    ctx = StageContext(
        record=store.snapshot(HOUSEHOLD),
        stage="score",
        config=StageConfig(
            name="score",
            semantics="route",
            settings={
                "store": store,
                "profile_score_adapter": profile_score_adapter,
            },
        ),
    )

    result = scoring_stages.score(ctx)

    assert "household_projection" in result.detail
    assert "assessment" in result.detail
    assert [row["person_id"] for row in result.detail["household_projection"]["profiles"]] == [
        alice
    ]


def test_joint_event_provenance_is_populated_before_cross_profile_deduplication() -> None:
    """The live score adapter must not rely on a pure-fixture supplied key."""

    store = InMemoryStore()
    alice, bob = PersonId("alice"), PersonId("bob")
    store.create_household(
        HOUSEHOLD,
        "Joint evidence household",
        people=[
            Person(
                person_id=alice,
                household_id=HOUSEHOLD,
                full_name="Alice",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=bob,
                household_id=HOUSEHOLD,
                full_name="Bob",
                kind=PersonKind.household_member,
            ),
        ],
    )
    store.instantiate_profile(_profile(alice, origin=True))
    store.instantiate_profile(_profile(bob))
    store.append(
        NewFact(
            household_id=HOUSEHOLD,
            category="joint_transaction",
            body={
                "underlying_event_key": "joint-sale",
                "joint_instrument_person_ids": [str(alice), str(bob)],
            },
            source_kind=SourceKind.operator_seed,
            source_date=NOW.date(),
            confidence=0.8,
            created_by="operator",
        )
    )
    ctx = StageContext(
        record=store.snapshot(HOUSEHOLD),
        stage="score",
        config=StageConfig(
            name="score",
            semantics="route",
            settings={"store": store, "profile_score_adapter": profile_score_adapter},
        ),
    )

    result = scoring_stages.score(ctx)
    make_result_sink(store)(HOUSEHOLD, "score", result)

    receipt = store.latest_household_projection(HOUSEHOLD)
    assert receipt is not None
    assert receipt.projection.deduplicated_event_keys == ("joint-sale",)


def test_household_score_rank_is_projected_from_the_household_assessment() -> None:
    """The bridge must not reconstruct fit or tier from profile-level score rows."""

    store = InMemoryStore()
    alice, bob = PersonId("alice"), PersonId("bob")
    store.create_household(
        HOUSEHOLD,
        "Split axis household",
        people=[
            Person(
                person_id=alice,
                household_id=HOUSEHOLD,
                full_name="Alice",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=bob,
                household_id=HOUSEHOLD,
                full_name="Bob",
                kind=PersonKind.household_member,
            ),
        ],
    )
    store.instantiate_profile(_profile(alice, origin=True))
    store.instantiate_profile(_profile(bob))
    ctx = StageContext(
        record=store.snapshot(HOUSEHOLD),
        stage="score",
        config=StageConfig(
            name="score",
            semantics="route",
            settings={"store": store, "profile_score_adapter": profile_score_adapter},
        ),
    )

    result = scoring_stages.score(ctx)

    row = ScoreRow.model_validate(result.detail["score"])
    assessment = HouseholdAssessment.model_validate(result.detail["assessment"])
    assert row.fit == (assessment.opportunity_point or 0.0)
    assert row.lookalike_norm == row.fit / 100.0
    assert row.household_id == assessment.household_id
