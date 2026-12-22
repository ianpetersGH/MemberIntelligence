"""Person-profile store conformance checks (ADR-0023)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

from mip_contracts.domain import FactHalf, HouseholdSnapshot, NewFact, Person, Slot
from mip_contracts.enums import (
    CallSite,
    DateStatus,
    IdentitySourceKind,
    PersonKind,
    ResolvedBy,
    SlotState,
    SourceKind,
)
from mip_contracts.errors import ProfileImmutable, SlotNotApplicable
from mip_contracts.identity import IdentityRepairResult, SourceRecordRef
from mip_contracts.ids import FactId, HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    HouseholdProjection,
    HouseholdProjectionReceipt,
    PersonProfile,
    ProfileContribution,
    ProfileInstantiationBasis,
    ProfileProjectionInput,
    ProfileRepairKind,
    ProfileResearchPosture,
    ProfileSupersession,
    SlotRef,
    successor_profile_id,
)
from mip_contracts.profile_projection import project_household, projected_slots_to_legacy_rows
from mip_contracts.research import ResearchRunRecord
from mip_contracts.research_anchor import (
    AnchorClass,
    AnchorOrigin,
    ResearchAnchor,
    anchor_digest,
    derive_anchor_id,
    effective_anchors,
)
from mip_contracts.retrieval_promotion import RetrievalPromotion

from .store import raises

HH = HouseholdId("hh-profile-conformance")
NOW = datetime(2026, 8, 14, 12, tzinfo=UTC)


class ProfileStoreUnderTest(Protocol):
    def create_household(
        self, household: HouseholdId, label: str, *, people: list[Person] | None = ...
    ) -> HouseholdId: ...

    def add_person(self, person: Person) -> PersonId: ...

    def instantiate_profile(self, profile: PersonProfile) -> PersonProfile: ...

    def profiles_for_household(self, household: HouseholdId) -> tuple[PersonProfile, ...]: ...

    def profile_for_person(
        self, household: HouseholdId, person: PersonId
    ) -> PersonProfile | None: ...

    def supersede_profile(self, record: ProfileSupersession) -> ProfileSupersession: ...

    def supersession_for(self, profile_id: ProfileId) -> ProfileSupersession | None: ...

    def supersessions_for_household(
        self, household: HouseholdId
    ) -> tuple[ProfileSupersession, ...]: ...

    def latest_household_projection(
        self, household: HouseholdId
    ) -> HouseholdProjectionReceipt | None: ...

    def profile_lineage(self, profile_id: ProfileId) -> tuple[ProfileId, ...]: ...

    def slots_for_profile(self, household: HouseholdId, person: PersonId) -> list[Slot]: ...

    def effective_slots_for_profile(
        self, household: HouseholdId, person: PersonId
    ) -> list[Slot]: ...

    def append(self, fact: NewFact) -> object: ...

    def resolve_profile_slot(
        self, ref: SlotRef, state: SlotState, fact_ref: object, resolved_by: ResolvedBy
    ) -> None: ...

    def append_household_projection(
        self, projection: HouseholdProjection, *, computed_at: datetime
    ) -> object: ...

    def record_source_ref(self, person_id: PersonId, ref: SourceRecordRef) -> None: ...

    def link_fact_source_refs(self, fact_id: FactId, refs: list[SourceRecordRef]) -> None: ...

    def resolve(
        self,
        household: HouseholdId,
        slot: str,
        state: SlotState,
        fact_ref: FactId | None,
        resolved_by: ResolvedBy,
    ) -> None: ...

    def repair_merge(
        self,
        person_a: PersonId,
        person_b: PersonId,
        *,
        reason: str,
        operator: str,
        apply: bool = ...,
        disposition_ref: str | None = ...,
    ) -> IdentityRepairResult: ...

    def repair_split(
        self,
        person_id: PersonId,
        refs: list[SourceRecordRef],
        *,
        reason: str,
        operator: str,
        new_person_id: PersonId,
        new_household_id: HouseholdId,
        apply: bool = ...,
        disposition_ref: str | None = ...,
    ) -> IdentityRepairResult: ...

    def record_profile_research_posture(
        self,
        profile_id: str,
        posture: ProfileResearchPosture,
        *,
        attempted_at: datetime | None = None,
        next_refresh_due_at: datetime | None = None,
    ) -> PersonProfile: ...

    def append_research_anchor(self, anchor: ResearchAnchor) -> ResearchAnchor: ...

    def research_anchors_for_profile(self, profile_id: ProfileId) -> tuple[ResearchAnchor, ...]: ...

    def append_retrieval_promotion(self, promotion: RetrievalPromotion) -> RetrievalPromotion: ...

    def retrieval_promotion_for(
        self, retrieval_batch_id: str, profile_id: ProfileId
    ) -> RetrievalPromotion | None: ...

    def retrieval_promotions_for_batch(
        self, retrieval_batch_id: str
    ) -> tuple[RetrievalPromotion, ...]: ...

    def retrieval_promotions_for_rerun_batch(
        self, rerun_batch_id: str
    ) -> tuple[RetrievalPromotion, ...]: ...

    def record_evidence_promotion(
        self,
        promotion_id: str,
        *,
        promoted_at: datetime,
        evidence_record_ids: tuple[str, ...],
    ) -> RetrievalPromotion: ...

    def parked_profiles(
        self,
        *,
        posture: ProfileResearchPosture,
        with_new_anchor_since_last_attempt: bool = False,
    ) -> tuple[PersonProfile, ...]: ...

    def queued_candidates(self) -> list[object]: ...

    def latest_run(
        self, household: HouseholdId, call_site: CallSite
    ) -> ResearchRunRecord | None: ...

    def snapshot(self, household: HouseholdId) -> HouseholdSnapshot: ...


ProfileStoreFactory = Callable[[], ProfileStoreUnderTest]


def _profile(person: str, *, source: str | None = None) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person}"),
        household_id=HH,
        person_id=PersonId(person),
        display_name=person.title(),
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=source or f"patron_crm:{person}",
        instantiated_at=NOW,
    )


def _seed(
    factory: ProfileStoreFactory,
) -> tuple[ProfileStoreUnderTest, PersonProfile, PersonProfile]:
    store = factory()
    store.create_household(
        HH,
        "Profile conformance household",
        people=[
            Person(
                person_id=PersonId("alice"),
                household_id=HH,
                full_name="Alice",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=PersonId("bob"),
                household_id=HH,
                full_name="Bob",
                kind=PersonKind.household_member,
            ),
        ],
    )
    return (
        store,
        store.instantiate_profile(_profile("alice")),
        store.instantiate_profile(_profile("bob")),
    )


def check_profiles_materialize_the_unchanged_person_scoped_inventory(
    factory: ProfileStoreFactory,
) -> None:
    store, alice, bob = _seed(factory)
    alice_slots = store.slots_for_profile(HH, alice.person_id)
    bob_slots = store.slots_for_profile(HH, bob.person_id)
    assert len(alice_slots) == len(bob_slots) == 15
    assert {slot.person_id for slot in alice_slots} == {alice.person_id}
    assert {slot.person_id for slot in bob_slots} == {bob.person_id}
    profiles = store.profiles_for_household(HH)
    assert sum(profile.is_origin_profile for profile in profiles) == 1


def check_profile_origin_is_append_only(factory: ProfileStoreFactory) -> None:
    store, alice, _bob = _seed(factory)
    # The pure gate's first profile has no storage knowledge; persistence assigned its
    # deterministic origin marker, and retrying that gate result remains idempotent.
    assert store.instantiate_profile(_profile("alice")) == alice
    with raises(ProfileImmutable, "a profile cannot be silently re-based"):
        store.instantiate_profile(_profile("alice", source="patron_crm:changed"))


def check_profile_facts_cannot_cross_slot_surfaces(factory: ProfileStoreFactory) -> None:
    store, alice, bob = _seed(factory)
    fact_id = store.append(
        NewFact(
            household_id=HH,
            person_id=alice.person_id,
            half=FactHalf.inside,
            category="exec_or_founder_role",
            body={"claim": "Alice founded Example"},
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/alice",
            source_date=None,
            date_status=DateStatus.undated,
            created_by="conformance",
        )
    )
    with raises(ValueError, "another profile's fact must not resolve this slot"):
        store.resolve_profile_slot(
            SlotRef(household_id=HH, person_id=bob.person_id, slot_name="exec_or_founder_role"),
            SlotState.CONFIRMED,
            fact_id,
            ResolvedBy.deterministic,
        )
    store.resolve_profile_slot(
        SlotRef(household_id=HH, person_id=alice.person_id, slot_name="exec_or_founder_role"),
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )


def check_projections_name_every_profile_and_append(factory: ProfileStoreFactory) -> None:
    store, alice, bob = _seed(factory)
    projection = HouseholdProjection(
        household_id=HH,
        profiles=(
            ProfileContribution(
                person_id=alice.person_id,
                display_name=alice.display_name,
                completeness=0.5,
                research_posture=ProfileResearchPosture.confirmed,
            ),
            ProfileContribution(
                person_id=bob.person_id,
                display_name=bob.display_name,
                completeness=0.0,
                research_posture=ProfileResearchPosture.thin,
            ),
        ),
        completeness=0.5,
    )
    first = store.append_household_projection(projection, computed_at=NOW)
    second = store.append_household_projection(projection, computed_at=NOW)
    assert first.projection_version == 1
    assert second.projection_version == 2


# -- identity repair's profile refusal (issue #295, ADR-0024 slice 1) --------------------
#
# The refusal is ADR-0023's fail-closed posture, and until #283 shipped it had exactly one
# test: merge, in-memory, both people profiled.  What that test could not see is that the
# guard was written per *named person* while the baseline profiles exactly one person per household
# — so a repair naming only the unprofiled people of a profiled household went straight
# through.  These checks are the refusal's real perimeter, and they run against every store.

REPAIR_HH_PROFILED = HouseholdId("hh-295-profiled")
REPAIR_HH_PLAIN = HouseholdId("hh-295-plain")
REPAIR_HH_OTHER = HouseholdId("hh-295-other")
_PROFILED_ADULT = PersonId("person-295-profiled")
_UNPROFILED_ADULT = PersonId("person-295-unprofiled")
_PLAIN = PersonId("person-295-plain")
_OTHER = PersonId("person-295-other")
_SECOND_UNPROFILED = PersonId("person-295-second-unprofiled")


def _repair_profile(household: HouseholdId, person: PersonId) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person}"),
        household_id=household,
        person_id=person,
        display_name=str(person).title(),
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"patron_crm:{person}",
        instantiated_at=NOW,
    )


def _person(household: HouseholdId, person: PersonId, kind: PersonKind) -> Person:
    return Person(person_id=person, household_id=household, full_name=str(person), kind=kind)


def _source_ref(upstream_id: str) -> SourceRecordRef:
    return SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id=upstream_id,
        observed_at=NOW,
        payload_fingerprint="e" * 64,
    )


def _refuses_for_a_profiled_household(call: Callable[[], object], hint: str) -> None:
    """Assert the refusal is *the profile refusal*, not some other ValueError."""

    try:
        call()
    except ValueError as exc:
        if "before PersonProfile instantiation" not in str(exc):
            raise AssertionError(f"wrong refusal for {hint}: {exc}") from exc
        return
    raise AssertionError(f"expected the PersonProfile refusal and nothing was raised: {hint}")


def _seed_repair_households(factory: ProfileStoreFactory) -> ProfileStoreUnderTest:
    """A profiled household with a second, unprofiled adult, beside a plain household.

    This is the ordinary post-ingest shape the baseline produces: one origin profile, and a spouse
    added afterwards who has none.
    """

    store = factory()
    store.create_household(
        REPAIR_HH_PROFILED,
        "Profiled household",
        people=[
            _person(REPAIR_HH_PROFILED, _PROFILED_ADULT, PersonKind.candidate),
            _person(REPAIR_HH_PROFILED, _UNPROFILED_ADULT, PersonKind.household_member),
        ],
    )
    store.instantiate_profile(_repair_profile(REPAIR_HH_PROFILED, _PROFILED_ADULT))
    store.create_household(
        REPAIR_HH_PLAIN,
        "Plain household",
        people=[_person(REPAIR_HH_PLAIN, _PLAIN, PersonKind.candidate)],
    )
    store.record_source_ref(_PLAIN, _source_ref("source-295-plain"))
    return store


def check_identity_merge_refuses_every_person_of_a_profiled_household(
    factory: ProfileStoreFactory,
) -> None:
    """The scope is the household, not the person the operator happened to name.

    ``_UNPROFILED_ADULT`` has no profile of their own and never did.  Their household does,
    and a merge that names them still selects its destination slot across the whole
    household — landing on the origin-profile person's slot with someone else's fact.
    """

    store = _seed_repair_households(factory)
    assert store.profiles_for_household(REPAIR_HH_PROFILED)
    assert not store.profiles_for_household(REPAIR_HH_PLAIN)

    _refuses_for_a_profiled_household(
        lambda: store.repair_merge(
            _UNPROFILED_ADULT, _PLAIN, reason="duplicate", operator="reviewer", apply=True
        ),
        "unprofiled person as the merge destination in a profiled household",
    )
    _refuses_for_a_profiled_household(
        lambda: store.repair_merge(
            _PLAIN, _UNPROFILED_ADULT, reason="duplicate", operator="reviewer", apply=True
        ),
        "unprofiled person as the merge source in a profiled household",
    )
    # Not even a dry run: a plan the operator cannot apply is a plan they should not be
    # shown, and the plan and the apply deliberately share one transaction.
    _refuses_for_a_profiled_household(
        lambda: store.repair_merge(
            _PLAIN, _UNPROFILED_ADULT, reason="duplicate", operator="reviewer"
        ),
        "merge dry run touching a profiled household",
    )


def check_identity_split_refuses_a_profiled_source_or_destination_household(
    factory: ProfileStoreFactory,
) -> None:
    """Split had no refusal test at all, and its destination had no profile guard at all.

    The destination was covered only incidentally — by the ``has_people``/resolved-slot/
    municipality compatibility check, which runs much later and only when the destination
    household already exists.
    """

    store = _seed_repair_households(factory)
    store.record_source_ref(_UNPROFILED_ADULT, _source_ref("source-295-unprofiled"))

    _refuses_for_a_profiled_household(
        lambda: store.repair_split(
            _UNPROFILED_ADULT,
            [_source_ref("source-295-unprofiled")],
            reason="two people filed as one",
            operator="reviewer",
            new_person_id=PersonId("person-295-split"),
            new_household_id=REPAIR_HH_OTHER,
            apply=True,
        ),
        "split out of a profiled household",
    )
    _refuses_for_a_profiled_household(
        lambda: store.repair_split(
            _PLAIN,
            [_source_ref("source-295-plain")],
            reason="two people filed as one",
            operator="reviewer",
            new_person_id=PersonId("person-295-split"),
            new_household_id=REPAIR_HH_PROFILED,
            apply=True,
        ),
        "split into a profiled household",
    )


def _repair_an_unprofiled_household(
    factory: ProfileStoreFactory,
) -> tuple[ProfileStoreUnderTest, IdentityRepairResult]:
    """Merge ``_OTHER`` into ``_PLAIN``, leaving repair overlay history in both households.

    Neither household is profiled, so the repair is legal and applies.  The destination
    overlay is addressed to ``_PLAIN``, the person who owns that household's pre-profile
    slot inventory; the source household's overlay clears the slot the fact left.
    """

    store = _seed_repair_households(factory)
    store.create_household(
        REPAIR_HH_OTHER,
        "Other plain household",
        people=[_person(REPAIR_HH_OTHER, _OTHER, PersonKind.candidate)],
    )
    ref = _source_ref("source-295-other")
    store.record_source_ref(_OTHER, ref)
    fact_id = store.append(
        NewFact(
            household_id=REPAIR_HH_OTHER,
            person_id=_OTHER,
            half=FactHalf.inside,
            category="capacity_band",
            body={"claim": "Other has capacity"},
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/other",
            source_ref="source-295-other",
            source_date=None,
            date_status=DateStatus.undated,
            created_by="conformance",
        )
    )
    store.link_fact_source_refs(fact_id, [ref])
    store.resolve(
        REPAIR_HH_OTHER, "capacity_band", SlotState.CONFIRMED, fact_id, ResolvedBy.deterministic
    )
    return store, store.repair_merge(
        _PLAIN, _OTHER, reason="duplicate", operator="reviewer", apply=True
    )


def check_identity_repair_still_works_between_unprofiled_households(
    factory: ProfileStoreFactory,
) -> None:
    """The wider refusal is a rail, not a blanket: an unprofiled repair still applies.

    This is also the check that proves the baseline's overlay trigger admits what it must.  A
    cross-household merge appends the fact assignment and only then writes the slot overlay,
    so a rail reading the fact's *base* household would refuse this legitimate repair.
    """

    _store, result = _repair_an_unprofiled_household(factory)
    assert result.applied is True
    assert result.refusal is None
    assert "capacity_band" in result.moved_slots


# -- the pre-profile slot adoption (issue #298) ------------------------------------------


def check_a_repaired_household_can_still_gain_its_first_profile(
    factory: ProfileStoreFactory,
) -> None:
    """A repair must not lock a household out of the #283 gate forever.

    The adoption trigger originally re-addressed the pre-profile slot surface to a household's
    first origin profile by ``UPDATE``-ing ``identity_slot_assignment``, a table the baseline
    makes append-only and refuses every ``UPDATE`` on.  So the one household shape that most
    needs both operator remedies — repaired, then profiled — could use only the first.  The
    in-memory store did not raise; it copied the repaired surface onto the newcomer, which
    is the ADR-0023 §5 violation from the other direction.

    Neither is the answer.  The baseline declines the adoption when the household holds overlay
    history addressed to someone else: the append-only rows stay exactly where the operator
    put them, the pre-profile person keeps the surface they own, and the new origin profile
    is born from its own UNKNOWN inventory.
    """

    store, _result = _repair_an_unprofiled_household(factory)
    newcomer = PersonId("person-298-newcomer")
    store.add_person(_person(REPAIR_HH_PLAIN, newcomer, PersonKind.household_member))

    profile = store.instantiate_profile(_repair_profile(REPAIR_HH_PLAIN, newcomer))
    assert profile.is_origin_profile is True
    assert store.profiles_for_household(REPAIR_HH_PLAIN) == (profile,)

    slots = store.slots_for_profile(REPAIR_HH_PLAIN, newcomer)
    assert len(slots) == 15
    # Born UNKNOWN, and in particular not resolved by the fact the repair moved onto
    # ``_PLAIN``'s slot.  A newcomer inherits an inventory, never someone else's evidence.
    assert {slot.state for slot in slots} == {SlotState.UNKNOWN}
    assert {slot.fact_ref for slot in slots} == {None}


def check_the_pre_profile_owner_still_adopts_their_own_surface(
    factory: ProfileStoreFactory,
) -> None:
    """The declination is narrow: it names a person, not the presence of a repair.

    ``_PLAIN`` owns both the pre-profile inventory and every overlay row the repair
    addressed in that household, so nothing is crossed and the adoption proceeds exactly as
    the adoption trigger intends.  Without this the fix would be a blanket refusal to profile any
    repaired household, which is the defect wearing a different hat.
    """

    store, _result = _repair_an_unprofiled_household(factory)
    profile = store.instantiate_profile(_repair_profile(REPAIR_HH_PLAIN, _PLAIN))
    assert profile.is_origin_profile is True

    slots = store.slots_for_profile(REPAIR_HH_PLAIN, _PLAIN)
    assert len(slots) == 15
    assert {slot.person_id for slot in slots} == {_PLAIN}


# -- append-only profile lineage (issue #295, ADR-0024 slice 2) --------------------------
#
# Nothing here performs a repair.  ADR-0024 rules that a profile never follows a person: a
# repair supersedes the old profile and instantiates a successor, and the link between them
# is appended through a guarded function and never edited.  These checks are that surface's
# perimeter — at-most-once in both directions, no cycle, replay is a no-op, and the chain
# reads the same from either end — asserted against every store, because an in-memory store
# that quietly disagrees with Postgres about a profile rail is a recorded defect of this
# very issue (#298).

LINEAGE_HH = HouseholdId("hh-295-lineage")
LINEAGE_HH_OTHER = HouseholdId("hh-295-lineage-other")


def _lineage_profile(household: HouseholdId, person: str, *, origin: bool = False) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-295-{person}"),
        household_id=household,
        person_id=PersonId(f"person-295-{person}"),
        display_name=person.title(),
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"patron_crm:{person}",
        instantiated_at=NOW,
        is_origin_profile=origin,
    )


def _link(
    superseded: PersonProfile,
    successor: PersonProfile,
    *,
    kind: ProfileRepairKind = ProfileRepairKind.MERGE,
    reason: str = "filed as two people, is one",
) -> ProfileSupersession:
    return ProfileSupersession(
        superseded_profile_id=superseded.profile_id,
        successor_profile_id=successor.profile_id,
        repair_kind=kind,
        operator="reviewer",
        reason=reason,
        disposition_ref="operator-disposition:295",
        repaired_at=NOW,
    )


def _seed_lineage(
    factory: ProfileStoreFactory,
) -> tuple[ProfileStoreUnderTest, PersonProfile, PersonProfile, PersonProfile]:
    """Three instantiated profiles across two households, and no lineage yet.

    ``carol`` lives in a second household deliberately: a successor may land somewhere else
    entirely, and the lineage surface is explicitly not a household statement.
    """

    store = factory()
    store.create_household(
        LINEAGE_HH,
        "Lineage conformance household",
        people=[
            _person(LINEAGE_HH, PersonId("person-295-anne"), PersonKind.candidate),
            _person(LINEAGE_HH, PersonId("person-295-brett"), PersonKind.household_member),
        ],
    )
    store.create_household(
        LINEAGE_HH_OTHER,
        "Lineage conformance destination",
        people=[_person(LINEAGE_HH_OTHER, PersonId("person-295-carol"), PersonKind.candidate)],
    )
    return (
        store,
        store.instantiate_profile(_lineage_profile(LINEAGE_HH, "anne")),
        store.instantiate_profile(_lineage_profile(LINEAGE_HH, "brett")),
        store.instantiate_profile(_lineage_profile(LINEAGE_HH_OTHER, "carol")),
    )


def check_a_live_profile_has_no_lineage_but_is_its_own_chain(
    factory: ProfileStoreFactory,
) -> None:
    store, anne, _brett, _carol = _seed_lineage(factory)
    assert store.supersession_for(anne.profile_id) is None
    assert store.profile_lineage(anne.profile_id) == (anne.profile_id,)
    # An id nobody instantiated is not a one-element chain; it is not a chain at all.
    assert store.profile_lineage(ProfileId("profile-295-nobody")) == ()


def check_profile_lineage_is_appended_once_and_replays_as_a_no_op(
    factory: ProfileStoreFactory,
) -> None:
    store, anne, brett, carol = _seed_lineage(factory)
    link = _link(anne, brett)
    assert store.supersede_profile(link) == link
    # ADR-0024 §4: "Replay is idempotence, not compensation."  A retry after a lost
    # connection is a no-op, not a second lineage row.
    assert store.supersede_profile(link) == link
    assert store.supersession_for(anne.profile_id) == link

    with raises(ProfileImmutable, "a profile is superseded at most once"):
        store.supersede_profile(_link(anne, carol))
    with raises(ProfileImmutable, "a differing claim is not a replay"):
        store.supersede_profile(_link(anne, brett, reason="a different reason entirely"))
    assert store.supersession_for(anne.profile_id) == link


def check_profile_lineage_requires_both_profiles_to_exist(
    factory: ProfileStoreFactory,
) -> None:
    """A successor named before it is instantiated is a claim about a repair that did not
    happen, and a superseded profile nobody holds is the same claim from the other side."""

    store, anne, _brett, _carol = _seed_lineage(factory)
    ghost = _lineage_profile(LINEAGE_HH, "ghost")
    with raises(ValueError, "the successor must already exist"):
        store.supersede_profile(_link(anne, ghost))
    with raises(ValueError, "the superseded profile must exist"):
        store.supersede_profile(_link(ghost, anne))
    assert store.supersession_for(anne.profile_id) is None


def check_profile_lineage_walks_a_chain_from_either_end(factory: ProfileStoreFactory) -> None:
    store, anne, brett, carol = _seed_lineage(factory)
    store.supersede_profile(_link(anne, brett))
    store.supersede_profile(_link(brett, carol, kind=ProfileRepairKind.SPLIT))

    chain = (anne.profile_id, brett.profile_id, carol.profile_id)
    for member in chain:
        assert store.profile_lineage(member) == chain
    assert store.supersession_for(carol.profile_id) is None
    supersession = store.supersession_for(brett.profile_id)
    assert supersession is not None
    assert supersession.successor_profile_id == carol.profile_id
    assert supersession.repair_kind is ProfileRepairKind.SPLIT


def check_two_repairs_may_converge_on_one_successor(factory: ProfileStoreFactory) -> None:
    """The ordinary repeated-merge case, and the reason the successor is not unique.

    ``_repair_merge_locked`` tombstones one person into another, and the survivor keeps the
    profile it already has: ``person_profile_person_once`` means a fresh successor cannot be
    instantiated for an already-profiled person, and no profile row is ever deleted.  So a
    second duplicate CRM record merged into the same member converges on the same successor.
    Three records for one member is the ordinary identity-repair case, not an exotic one.

    Read from the convergence point, both predecessors are there; read from either
    predecessor, its sibling is not — a sibling is neither an ancestor nor reachable, and
    calling it lineage would make "this person's history" mean "everyone who converged here".
    """

    store, anne, brett, carol = _seed_lineage(factory)
    first = store.supersede_profile(_link(anne, carol))
    second = store.supersede_profile(_link(brett, carol))

    assert store.supersession_for(anne.profile_id) == first
    assert store.supersession_for(brett.profile_id) == second
    assert store.supersession_for(carol.profile_id) is None
    assert store.profile_lineage(carol.profile_id) == tuple(
        sorted((anne.profile_id, brett.profile_id))
    ) + (carol.profile_id,)
    assert store.profile_lineage(anne.profile_id) == (anne.profile_id, carol.profile_id)
    assert store.profile_lineage(brett.profile_id) == (brett.profile_id, carol.profile_id)


def check_profile_lineage_refuses_a_cycle(factory: ProfileStoreFactory) -> None:
    """The primary key does not forbid a cycle: A->B, B->C, C->A satisfies it.

    A cycle is permanent — the lineage surface is append-only and refuses DELETE even to the
    migration owner — and it makes two reads of the same surface disagree.  Refuse it where
    it is written rather than discovering it where it is read.
    """

    store, anne, brett, carol = _seed_lineage(factory)
    store.supersede_profile(_link(anne, brett))
    store.supersede_profile(_link(brett, carol))
    with raises(ValueError, "lineage cannot close into a cycle"):
        store.supersede_profile(_link(carol, anne))
    assert store.profile_lineage(anne.profile_id) == (
        anne.profile_id,
        brett.profile_id,
        carol.profile_id,
    )


def check_profile_lineage_does_not_move_a_profile_or_its_slots(
    factory: ProfileStoreFactory,
) -> None:
    """Slice 2 records lineage and nothing else.

    ADR-0024 §2: person slots do not move, and the profile does not follow the person.  A
    supersession row must therefore leave every profile row and every person-scoped slot
    exactly where it was — the surface is a statement *about* a repair, never a repair.
    """

    store, anne, brett, _carol = _seed_lineage(factory)
    before = store.profiles_for_household(LINEAGE_HH)
    slots_before = store.slots_for_profile(LINEAGE_HH, anne.person_id)
    store.supersede_profile(_link(anne, brett))
    assert store.profiles_for_household(LINEAGE_HH) == before
    assert store.slots_for_profile(LINEAGE_HH, anne.person_id) == slots_before
    assert store.profile_for_person(LINEAGE_HH, anne.person_id) == anne


# -- lineage-aware cadence and bench (issue #295, ADR-0024 slice 5) ----------------------
#
# ``person_profile`` is append-only, so a repair retires a profile without removing it and
# every household-scoped reader keeps seeing the retired row — carrying the very refresh date
# its successor inherited.  These two checks are the store half of what slice 5 needs: the
# bulk read the whole cadence/bench population derives "still a live research subject" from,
# and the ruling that a lineage walk which cannot see the whole chain refuses instead of
# answering from the part it saw.


def check_supersessions_for_household_reads_only_this_households_retirements(
    factory: ProfileStoreFactory,
) -> None:
    """The bulk read every slice-5 consumer derives its live set from.

    Scoped by the **superseded** side: a row retiring this household's profile is returned
    however far away its successor landed, and a row retiring someone else's profile is not,
    even when the successor lives here.  The population asking is asking about *this*
    household's profile set, which is the superseded side of the edge.
    """

    store, anne, brett, carol = _seed_lineage(factory)
    assert store.supersessions_for_household(LINEAGE_HH) == ()
    assert store.supersessions_for_household(LINEAGE_HH_OTHER) == ()

    # `anne` retires into a successor in another household entirely.
    away = store.supersede_profile(_link(anne, carol))
    assert store.supersessions_for_household(LINEAGE_HH) == (away,)
    # And nothing is reported to the household that merely *received* the successor.
    assert store.supersessions_for_household(LINEAGE_HH_OTHER) == ()

    home = store.supersede_profile(_link(brett, carol))
    rows = store.supersessions_for_household(LINEAGE_HH)
    assert rows == tuple(sorted((away, home), key=lambda row: str(row.superseded_profile_id)))
    assert {row.superseded_profile_id for row in rows} == {anne.profile_id, brett.profile_id}
    # A household nobody has repaired reports nothing rather than raising.
    assert store.supersessions_for_household(HouseholdId("hh-295-never-existed")) == ()


def check_a_lineage_walk_refuses_a_truncated_answer(factory: ProfileStoreFactory) -> None:
    """Slice 5's ruling on the baseline's 64-hop bound: raise, never truncate.

    The bound is what makes the walk terminate without resting on an argument about which
    shapes the write guard excludes, and it stays.  What changes is the answer at the bound.
    A 90-hop chain used to return 65 of 91 members with no signal, in both stores — and a
    truncated lineage is precisely the input that makes a live successor read as
    never-researched, which is the bug this slice exists to prevent.

    Sixty-four chained supersessions of one lineage is unreachable in an operator-attended
    lifetime: every hop is one ``mip identity`` run with a named operator and a written
    disposition.  So the branch that fires is far likelier to be a cycle or a runaway than a
    long history, and this repository's posture for "I cannot see the whole answer" is to
    refuse it rather than to answer the part it saw.
    """

    depth = 64
    store = factory()
    people = [PersonId(f"person-295-deep-{index:03d}") for index in range(depth + 2)]
    store.create_household(
        LINEAGE_HH,
        "Lineage depth household",
        people=[_person(LINEAGE_HH, person, PersonKind.household_member) for person in people],
    )
    profiles = [
        store.instantiate_profile(_lineage_profile(LINEAGE_HH, f"deep-{index:03d}"))
        for index in range(depth + 1)
    ]

    # A chain of `depth` profiles is `depth - 1` links, so its deepest member sits one hop
    # inside the bound and reads whole from either end.
    for earlier, later in zip(profiles[: depth - 1], profiles[1:depth], strict=True):
        store.supersede_profile(_link(earlier, later))
    whole = tuple(profile.profile_id for profile in profiles[:depth])
    assert store.profile_lineage(profiles[0].profile_id) == whole
    assert store.profile_lineage(profiles[depth - 1].profile_id) == whole

    # One more hop puts a member *at* the bound, which is the store saying it stopped before
    # it ran out of graph.  Both ends refuse, and neither invents a shorter history.
    store.supersede_profile(_link(profiles[depth - 1], profiles[depth]))
    # The message is asserted, not just the type: a lineage read can raise ``ValueError`` for
    # other reasons, and a check that accepted any of them would pass for the wrong reason.
    for end in (profiles[0], profiles[depth]):
        _refuses_a_truncated_walk(
            lambda member=end: store.profile_lineage(member.profile_id)  # type: ignore[misc]
        )

    # **And the write path is deliberately NOT bounded.**  The ruling above is about a read.
    # ``supersede_profile``'s cycle pre-check exists to mirror the baseline's
    # ``person_profile_supersede()``, whose own check is a ``WITH RECURSIVE ... UNION`` with no
    # bound at all — it walks the whole chain however deep.  A merged migration cannot be
    # edited, so that SQL is the authority; refusing here at a bound the authority does not
    # have would reject writes the authority accepts.  It would also do it asymmetrically:
    # ``identity_repair_profile_move()`` reaches the lineage writer from inside SQL as the
    # definer and never touches this method, while the in-memory repair does call it — so a
    # deep repair would be refused by the fake and accepted by Postgres, which is #298 exactly.
    # This asserts the *absence* of that bound, so a later reader does not "restore symmetry"
    # by adding one.
    newcomer = store.instantiate_profile(_lineage_profile(LINEAGE_HH, f"deep-{depth + 1:03d}"))
    written = store.supersede_profile(_link(newcomer, profiles[0]))
    assert store.supersession_for(newcomer.profile_id) == written


def _refuses_a_truncated_walk(call: Callable[[], object]) -> None:
    try:
        call()
    except ValueError as exc:
        assert "deeper than the walk bound" in str(exc), (
            f"a lineage walk must refuse a truncated answer by name, not by accident: {exc}"
        )
        return
    raise AssertionError("a truncated lineage walk must refuse rather than answer")


def check_the_successor_profile_id_is_deterministic(factory: ProfileStoreFactory) -> None:
    """ADR-0024 §4 makes determinism a correctness property, not a convenience.

    ``person_profile_instantiate()`` returns the existing row on an exact-match retry, so a
    replayed repair is a no-op only if it names the same successor id.  The derivation is a
    pure function of the operation, the superseded profile, the destination household and
    the person; slice 3 is what calls it.
    """

    store, anne, _brett, _carol = _seed_lineage(factory)
    destination = PersonId("person-295-carol")
    first = successor_profile_id(
        repair_kind=ProfileRepairKind.MERGE,
        superseded_profile_id=anne.profile_id,
        destination_household_id=LINEAGE_HH_OTHER,
        person_id=destination,
    )
    assert first == successor_profile_id(
        repair_kind=ProfileRepairKind.MERGE,
        superseded_profile_id=anne.profile_id,
        destination_household_id=LINEAGE_HH_OTHER,
        person_id=destination,
    )
    varied = {
        successor_profile_id(
            repair_kind=kind,
            superseded_profile_id=anne.profile_id,
            destination_household_id=household,
            person_id=person,
        )
        for kind in ProfileRepairKind
        for household in (LINEAGE_HH, LINEAGE_HH_OTHER)
        for person in (destination, PersonId("person-295-anne"))
    }
    assert len(varied) == 8
    # No repair has happened, so no successor exists and the lineage surface says so.
    assert store.profile_lineage(first) == ()


# -- the guarded profile move (issue #295, ADR-0024 slice 3) -----------------------------
#
# The refusal above stays exactly as it is when no disposition reference is supplied.  These
# checks are the other half: what a *named operator with first-party evidence* can now do,
# and the four things they still cannot.

MOVE_HH_A = HouseholdId("hh-295-move-a")
MOVE_HH_B = HouseholdId("hh-295-move-b")
MOVE_HH_SPLIT = HouseholdId("hh-295-move-split")
_MOVE_A = PersonId("person-295-move-a")
_MOVE_B = PersonId("person-295-move-b")
_MOVE_SPLIT = PersonId("person-295-move-split")
MOVE_DISPOSITION = "operator-disposition:295-slice3"


def _seed_move_households(
    factory: ProfileStoreFactory, *, profile_the_survivor: bool = True
) -> tuple[ProfileStoreUnderTest, PersonProfile | None, PersonProfile]:
    store = factory()
    for household, person, label in (
        (MOVE_HH_A, _MOVE_A, "Move A"),
        (MOVE_HH_B, _MOVE_B, "Move B"),
    ):
        store.create_household(
            household, label, people=[_person(household, person, PersonKind.candidate)]
        )
    survivor = (
        store.instantiate_profile(_repair_profile(MOVE_HH_A, _MOVE_A))
        if profile_the_survivor
        else None
    )
    superseded = store.instantiate_profile(_repair_profile(MOVE_HH_B, _MOVE_B))
    store.record_source_ref(_MOVE_B, _source_ref("source-295-move-b"))
    return store, survivor, superseded


def check_a_profile_aware_merge_supersedes_rather_than_moving_a_profile(
    factory: ProfileStoreFactory,
) -> None:
    """ADR-0024 §1, ruling B: the profile does not follow the person.

    The tombstoned person's profile is superseded and the surviving person's profile is the
    successor — the only shape ``person_profile_person_once`` leaves available once the
    survivor already holds one.  Both provenance rows survive the repair unchanged.
    """

    store, survivor, superseded = _seed_move_households(factory)
    assert survivor is not None
    before = (
        store.profiles_for_household(MOVE_HH_A),
        store.profiles_for_household(MOVE_HH_B),
    )

    result = store.repair_merge(
        _MOVE_A,
        _MOVE_B,
        reason="filed as two people, is one",
        operator="reviewer",
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )

    assert result.applied is True
    assert result.refusal is None
    assert result.superseded_profile_id == str(superseded.profile_id)
    assert result.successor_profile_id == str(survivor.profile_id)
    assert (
        store.profiles_for_household(MOVE_HH_A),
        store.profiles_for_household(MOVE_HH_B),
    ) == before
    link = store.supersession_for(superseded.profile_id)
    assert link is not None
    assert link.successor_profile_id == survivor.profile_id
    assert link.repair_kind is ProfileRepairKind.MERGE
    assert link.disposition_ref == MOVE_DISPOSITION
    assert store.profile_lineage(survivor.profile_id) == (
        superseded.profile_id,
        survivor.profile_id,
    )
    # Both affected households can still describe themselves (ADR-0024 §2).
    assert set(result.reprojected_household_ids) == {str(MOVE_HH_A), str(MOVE_HH_B)}
    for household in (MOVE_HH_A, MOVE_HH_B):
        assert store.latest_household_projection(household) is not None


def check_a_merge_into_an_unprofiled_survivor_instantiates_a_deterministic_successor(
    factory: ProfileStoreFactory,
) -> None:
    """The successor is an operator act, at the id ADR-0024 §4 requires to be derivable."""

    store, _survivor, superseded = _seed_move_households(factory, profile_the_survivor=False)
    expected = successor_profile_id(
        repair_kind=ProfileRepairKind.MERGE,
        superseded_profile_id=superseded.profile_id,
        destination_household_id=MOVE_HH_A,
        person_id=_MOVE_A,
    )

    result = store.repair_merge(
        _MOVE_A,
        _MOVE_B,
        reason="duplicate",
        operator="reviewer",
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )

    assert result.successor_profile_id == str(expected)
    successor = store.profile_for_person(MOVE_HH_A, _MOVE_A)
    assert successor is not None
    assert successor.profile_id == expected
    assert successor.instantiation_basis is ProfileInstantiationBasis.operator
    assert successor.instantiated_by_human == "reviewer"
    assert successor.instantiation_source_ref == MOVE_DISPOSITION
    assert successor.is_origin_profile is True
    # ADR-0024 §2: the merge successor inherits the clock rather than re-buying research the
    # store already holds against the same person.
    assert successor.research_posture is superseded.research_posture
    assert successor.next_refresh_due_at == superseded.next_refresh_due_at
    # And the successor's slots are born UNKNOWN.
    assert {slot.state for slot in store.slots_for_profile(MOVE_HH_A, _MOVE_A)} == {
        SlotState.UNKNOWN
    }


def check_a_profile_aware_repair_refuses_a_web_only_disposition_reference(
    factory: ProfileStoreFactory,
) -> None:
    """ADR-0023 §2 / ADR-0024 §4: web research never creates, moves or supersedes a profile."""

    store, _survivor, superseded = _seed_move_households(factory)
    for reference in ("https://example.test/found-them", "web:linkedin", "research:R2-441", "   "):
        with raises(ValueError, "web-only disposition reference"):
            store.repair_merge(
                _MOVE_A,
                _MOVE_B,
                reason="duplicate",
                operator="reviewer",
                apply=True,
                disposition_ref=reference,
            )
    assert store.supersession_for(superseded.profile_id) is None
    # A reference that *quotes* a page inside an operator disposition is not web-only.
    assert (
        store.repair_merge(
            _MOVE_A,
            _MOVE_B,
            reason="duplicate",
            operator="reviewer",
            apply=True,
            disposition_ref="operator-disposition: reviewed https://example.test and the CRM",
        ).applied
        is True
    )


def check_a_profile_aware_split_parks_its_successor_and_supersedes_nothing(
    factory: ProfileStoreFactory,
) -> None:
    """ADR-0024 §6.2, ruled by the operator: a repair spends nothing at the moment it runs.

    And the asymmetry the baseline rules on: a split's source person stays live in the source
    household, so nothing is superseded — freezing their profile would wedge the household
    that kept them.
    """

    store = factory()
    store.create_household(
        MOVE_HH_A, "Fused", people=[_person(MOVE_HH_A, _MOVE_A, PersonKind.candidate)]
    )
    fused = store.instantiate_profile(_repair_profile(MOVE_HH_A, _MOVE_A))
    ref = _source_ref("source-295-move-split")
    store.record_source_ref(_MOVE_A, ref)

    result = store.repair_split(
        _MOVE_A,
        [ref],
        reason="two people filed as one",
        operator="reviewer",
        new_person_id=_MOVE_SPLIT,
        new_household_id=MOVE_HH_SPLIT,
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )

    assert result.applied is True
    assert result.superseded_profile_id is None
    assert store.supersession_for(fused.profile_id) is None
    successor = store.profile_for_person(MOVE_HH_SPLIT, _MOVE_SPLIT)
    assert successor is not None
    assert successor.profile_id == ProfileId(str(result.successor_profile_id))
    assert successor.instantiation_basis is ProfileInstantiationBasis.operator
    assert successor.is_origin_profile is True
    # Parked, never queued: `not_yet_researched`, due at the next ADR-0017 window.
    assert successor.research_posture is ProfileResearchPosture.not_yet_researched
    assert successor.last_research_attempt_at is None
    assert successor.next_refresh_due_at is not None
    assert successor.next_refresh_due_at > successor.instantiated_at
    # Neither side is due now.
    for profile in (successor, store.profile_for_person(MOVE_HH_A, _MOVE_A)):
        assert profile is not None
        assert profile.next_refresh_due_at is None or (
            profile.next_refresh_due_at > successor.instantiated_at
        )
    assert {slot.state for slot in store.slots_for_profile(MOVE_HH_SPLIT, _MOVE_SPLIT)} == {
        SlotState.UNKNOWN
    }
    assert set(result.reprojected_household_ids) == {str(MOVE_HH_A), str(MOVE_HH_SPLIT)}


def check_a_superseded_profile_admits_no_new_slot_resolution(
    factory: ProfileStoreFactory,
) -> None:
    """ADR-0024 §2: the superseded profile's slots are frozen as of supersession."""

    store, survivor, superseded = _seed_move_households(factory)
    assert survivor is not None
    store.repair_merge(
        _MOVE_A,
        _MOVE_B,
        reason="duplicate",
        operator="reviewer",
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )
    with raises(SlotNotApplicable, "resolution against a superseded profile"):
        store.resolve_profile_slot(
            SlotRef(household_id=MOVE_HH_B, person_id=_MOVE_B, slot_name="capacity_band"),
            SlotState.CONFIRMED,
            None,
            ResolvedBy.deterministic,
        )
    assert store.supersession_for(superseded.profile_id) is not None
    # The live successor is unaffected by the freeze.
    store.resolve_profile_slot(
        SlotRef(household_id=MOVE_HH_A, person_id=_MOVE_A, slot_name="capacity_band"),
        SlotState.ABSENT,
        None,
        ResolvedBy.deterministic,
    )


def check_a_profile_aware_repair_replays_as_a_no_op(factory: ProfileStoreFactory) -> None:
    """ADR-0024 §4: a retry after a lost connection is a no-op, not a second profile."""

    store, _survivor, superseded = _seed_move_households(factory, profile_the_survivor=False)
    moved_fact = _append_profile_fact(
        store,
        household=MOVE_HH_B,
        person=_MOVE_B,
        slot_name="capacity_band",
        source_refs=(_source_ref("source-295-move-b"),),
    )
    first = store.repair_merge(
        _MOVE_A,
        _MOVE_B,
        reason="duplicate",
        operator="reviewer",
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )
    second = store.repair_merge(
        _MOVE_A,
        _MOVE_B,
        reason="duplicate",
        operator="reviewer",
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )
    assert second.idempotent is True
    assert first.restored_slots == ("capacity_band",)
    assert second.restored_slots == ()
    restored = _slot_by_name(store.effective_slots_for_profile(MOVE_HH_A, _MOVE_A), "capacity_band")
    assert restored.state is SlotState.CONFIRMED and restored.fact_ref == moved_fact
    assert len(store.profiles_for_household(MOVE_HH_A)) == 1
    link = store.supersession_for(superseded.profile_id)
    assert link is not None
    assert str(link.successor_profile_id) == first.successor_profile_id


def check_a_superseded_profile_contributes_nothing_to_the_new_projection(
    factory: ProfileStoreFactory,
) -> None:
    """Frozen is not the same as current.

    The superseded profile's own slot rows are untouched — that is what the freeze means —
    but the fact that resolved them left with the person, so the receipt describing the
    household *after* the repair does not credit a retired profile with it. Otherwise the
    receipt and ``_effective_slots_for``, which the repair's overlay clear has already
    brought to UNKNOWN, would disagree about the same household.
    """

    store, survivor, superseded = _seed_move_households(factory)
    assert survivor is not None
    fact_id = store.append(
        NewFact(
            household_id=MOVE_HH_B,
            person_id=_MOVE_B,
            half=FactHalf.inside,
            category="capacity_band",
            body={"claim": "Move B has capacity"},
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/move-b",
            source_ref="source-295-move-b",
            source_date=None,
            date_status=DateStatus.undated,
            created_by="conformance",
        )
    )
    store.link_fact_source_refs(fact_id, [_source_ref("source-295-move-b")])
    store.resolve_profile_slot(
        SlotRef(household_id=MOVE_HH_B, person_id=_MOVE_B, slot_name="capacity_band"),
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )

    store.repair_merge(
        _MOVE_A,
        _MOVE_B,
        reason="duplicate",
        operator="reviewer",
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )

    # The frozen row is exactly where it was.
    frozen = [
        slot
        for slot in store.slots_for_profile(MOVE_HH_B, _MOVE_B)
        if slot.slot_name == "capacity_band"
    ]
    assert frozen and frozen[0].state is SlotState.CONFIRMED
    assert frozen[0].fact_ref == fact_id
    # The receipt describing the household now does not read it.
    receipt = store.latest_household_projection(MOVE_HH_B)
    assert receipt is not None
    projected = {slot.slot_name: slot for slot in receipt.projection.projected_slots}
    assert projected["capacity_band"].state is SlotState.UNKNOWN
    assert projected["capacity_band"].contributing_fact_ref is None
    assert all(slot.contributing_fact_ref is None for slot in receipt.projection.projected_slots)
    assert superseded.profile_id != survivor.profile_id


# -- one effective post-repair read (issue #332, slice 1) -------------------------------


def _append_profile_fact(
    store: ProfileStoreUnderTest,
    *,
    household: HouseholdId,
    person: PersonId,
    slot_name: str,
    source_refs: tuple[SourceRecordRef, ...],
    resolved_by: ResolvedBy = ResolvedBy.deterministic,
) -> FactId:
    fact_id = store.append(
        NewFact(
            household_id=household,
            person_id=person,
            half=FactHalf.inside,
            category=slot_name,
            body={"claim": f"{person} resolves {slot_name}"},
            source_kind=SourceKind.operator_seed,
            source_url=f"https://example.test/332/{person}/{slot_name}",
            source_ref=source_refs[0].upstream_id,
            source_date=None,
            date_status=DateStatus.undated,
            created_by="conformance",
        )
    )
    store.link_fact_source_refs(fact_id, list(source_refs))
    store.resolve_profile_slot(
        SlotRef(household_id=household, person_id=person, slot_name=slot_name),
        SlotState.CONFIRMED,
        fact_id,
        resolved_by,
    )
    return fact_id


def _seed_split_with_resolved_evidence(
    factory: ProfileStoreFactory,
) -> tuple[ProfileStoreUnderTest, PersonProfile, SourceRecordRef, FactId, FactId]:
    store = factory()
    store.create_household(
        MOVE_HH_A,
        "Fused identity",
        people=[_person(MOVE_HH_A, _MOVE_A, PersonKind.candidate)],
    )
    source_profile = store.instantiate_profile(_repair_profile(MOVE_HH_A, _MOVE_A))
    selected = _source_ref("source-332-split-selected")
    retained = _source_ref("source-332-split-retained")
    store.record_source_ref(_MOVE_A, selected)
    store.record_source_ref(_MOVE_A, retained)
    moved_fact = _append_profile_fact(
        store,
        household=MOVE_HH_A,
        person=_MOVE_A,
        slot_name="capacity_band",
        source_refs=(selected,),
    )
    # Seed the adversarial mixed-provenance shape explicitly. Selecting only one of its
    # sources must leave this fact with the source identity rather than half-moving it.
    mixed_fact = store.append(
        NewFact(
            household_id=MOVE_HH_A,
            person_id=_MOVE_A,
            half=FactHalf.inside,
            category="exec_or_founder_role",
            body={"claim": "Two source records support this role"},
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/332/mixed",
            source_ref=selected.upstream_id,
            source_date=None,
            date_status=DateStatus.undated,
            created_by="conformance",
        )
    )
    store.link_fact_source_refs(mixed_fact, [selected, retained])
    return store, source_profile, selected, moved_fact, mixed_fact


def _apply_profile_split(
    factory: ProfileStoreFactory,
) -> tuple[ProfileStoreUnderTest, PersonProfile, IdentityRepairResult, FactId, FactId]:
    store, source_profile, selected, moved_fact, mixed_fact = _seed_split_with_resolved_evidence(
        factory
    )
    result = store.repair_split(
        _MOVE_A,
        [selected],
        reason="two people filed as one",
        operator="reviewer",
        new_person_id=_MOVE_SPLIT,
        new_household_id=MOVE_HH_SPLIT,
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )
    assert result.applied is True
    assert result.moved_fact_ids == (str(moved_fact),)
    assert result.mixed_provenance_fact_ids == (str(mixed_fact),)
    return store, source_profile, result, moved_fact, mixed_fact


def _apply_profile_merge(
    factory: ProfileStoreFactory, *, conflicting_successor: bool = False
) -> tuple[ProfileStoreUnderTest, PersonProfile, IdentityRepairResult, FactId]:
    store, survivor, _superseded = _seed_move_households(factory)
    assert survivor is not None
    source_ref = _source_ref("source-295-move-b")
    moved_fact = _append_profile_fact(
        store,
        household=MOVE_HH_B,
        person=_MOVE_B,
        slot_name="capacity_band",
        source_refs=(source_ref,),
    )
    if conflicting_successor:
        destination_ref = _source_ref("source-332-merge-destination")
        store.record_source_ref(_MOVE_A, destination_ref)
        _append_profile_fact(
            store,
            household=MOVE_HH_A,
            person=_MOVE_A,
            slot_name="capacity_band",
            source_refs=(destination_ref,),
        )
    result = store.repair_merge(
        _MOVE_A,
        _MOVE_B,
        reason="duplicate identity",
        operator="reviewer",
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )
    assert result.applied is True
    assert result.moved_fact_ids == (str(moved_fact),)
    return store, survivor, result, moved_fact


def _slot_by_name(slots: list[Slot], slot_name: str) -> Slot:
    return next(slot for slot in slots if slot.slot_name == slot_name)


def _slot_signature(slot: Slot) -> tuple[SlotState, FactId | None, ResolvedBy | None, bool]:
    return slot.state, slot.fact_ref, slot.resolved_by, slot.research_contributed


def check_effective_slots_apply_the_latest_overlay_and_zero_superseded_profiles(
    factory: ProfileStoreFactory,
) -> None:
    """The effective read owns both overlay selection and retirement zeroing."""

    store, survivor, superseded = _seed_move_households(factory)
    assert survivor is not None
    fact_id = _append_profile_fact(
        store,
        household=MOVE_HH_B,
        person=_MOVE_B,
        slot_name="capacity_band",
        source_refs=(_source_ref("source-295-move-b"),),
    )
    # Retire without an identity repair so no overlay can accidentally make this assertion
    # pass: zeroing must be a property of the read itself.
    store.supersede_profile(
        ProfileSupersession(
            superseded_profile_id=superseded.profile_id,
            successor_profile_id=survivor.profile_id,
            repair_kind=ProfileRepairKind.MERGE,
            operator="reviewer",
            reason="contract-only retirement fixture",
            disposition_ref=MOVE_DISPOSITION,
            repaired_at=NOW,
        )
    )
    frozen = _slot_by_name(store.slots_for_profile(MOVE_HH_B, _MOVE_B), "capacity_band")
    effective = _slot_by_name(
        store.effective_slots_for_profile(MOVE_HH_B, _MOVE_B), "capacity_band"
    )
    assert frozen.state is SlotState.CONFIRMED and frozen.fact_ref == fact_id
    assert _slot_signature(effective) == (SlotState.UNKNOWN, None, None, False)

    # A live split source exercises the other half of the rule: the latest repair overlay
    # clears a departed fact even though its base row remains resolved.
    split_store, _profile, _result, split_fact, _mixed = _apply_profile_split(factory)
    split_frozen = _slot_by_name(split_store.slots_for_profile(MOVE_HH_A, _MOVE_A), "capacity_band")
    split_effective = _slot_by_name(
        split_store.effective_slots_for_profile(MOVE_HH_A, _MOVE_A), "capacity_band"
    )
    assert split_frozen.state is SlotState.CONFIRMED and split_frozen.fact_ref == split_fact
    assert _slot_signature(split_effective) == (SlotState.UNKNOWN, None, None, False)

    # A correction acts on the frozen source row, but the cited fact has already moved.
    # It must remain live for its effective destination owner, and a later source resolution
    # must advance the profile overlay instead of remaining hidden behind the repair clear.
    source_ref = SlotRef(
        household_id=MOVE_HH_A,
        person_id=_MOVE_A,
        slot_name="capacity_band",
    )
    split_store.correct_profile_slot(source_ref, reason="replace departed source evidence")
    moved = next(
        fact for fact in split_store.facts_for(MOVE_HH_SPLIT) if fact.fact_id == split_fact
    )
    assert moved.valid_to is None
    replacement_source = _source_ref("source-332-split-replacement")
    split_store.record_source_ref(_MOVE_A, replacement_source)
    replacement_fact = split_store.append(
        NewFact(
            household_id=MOVE_HH_A,
            person_id=_MOVE_A,
            half=FactHalf.inside,
            category="capacity_band",
            body={"claim": "replacement source evidence after split"},
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/332/split-replacement",
            source_ref=replacement_source.upstream_id,
            source_date=None,
            date_status=DateStatus.undated,
            created_by="conformance",
        )
    )
    split_store.link_fact_source_refs(replacement_fact, [replacement_source])
    split_store.resolve_profile_slot(
        source_ref,
        SlotState.CONFIRMED,
        replacement_fact,
        ResolvedBy.deterministic,
    )
    replacement = _slot_by_name(
        split_store.effective_slots_for_profile(MOVE_HH_A, _MOVE_A), "capacity_band"
    )
    assert replacement.state is SlotState.CONFIRMED
    assert replacement.fact_ref == replacement_fact

    # Repeating a same-state resolution is monotone and must preserve the effective fact,
    # even when the base and repair-overlay histories began with different answers.
    split_store.resolve_profile_slot(
        source_ref,
        SlotState.CONFIRMED,
        None,
        ResolvedBy.deterministic,
    )
    repeated = _slot_by_name(
        split_store.effective_slots_for_profile(MOVE_HH_A, _MOVE_A), "capacity_band"
    )
    assert repeated.fact_ref == replacement_fact
    assert repeated.resolved_by is ResolvedBy.deterministic

    # A correction now acts on the effective fact rather than the stale base history.
    split_store.correct_profile_slot(source_ref, reason="withdraw replacement evidence")
    corrected_history = {fact.fact_id: fact for fact in split_store.fact_history(MOVE_HH_A)}
    assert corrected_history[replacement_fact].valid_to is not None
    moved_after_corrections = next(
        fact for fact in split_store.facts_for(MOVE_HH_SPLIT) if fact.fact_id == split_fact
    )
    assert moved_after_corrections.valid_to is None

    # Supersession still follows the ordinary append rule at the fact's effective owner.
    destination_replacement = split_store.append(
        NewFact(
            household_id=MOVE_HH_SPLIT,
            person_id=_MOVE_SPLIT,
            half=FactHalf.inside,
            category="capacity_band",
            body={"claim": "destination supersedes its moved capacity evidence"},
            source_kind=SourceKind.operator_seed,
            source_url="https://example.test/332/destination-replacement",
            source_ref="source-332-destination-replacement",
            source_date=None,
            date_status=DateStatus.undated,
            created_by="conformance",
        )
    )
    destination_history = {fact.fact_id: fact for fact in split_store.fact_history(MOVE_HH_SPLIT)}
    assert destination_history[split_fact].valid_to is not None
    assert destination_history[destination_replacement].valid_to is None


def check_a_split_source_receipt_reads_departed_slots_as_unknown(
    factory: ProfileStoreFactory,
) -> None:
    """A repair cannot append a statement contradicted by its own source clear."""

    store, _profile, _result, moved_fact, _mixed = _apply_profile_split(factory)
    frozen = _slot_by_name(store.slots_for_profile(MOVE_HH_A, _MOVE_A), "capacity_band")
    assert frozen.state is SlotState.CONFIRMED and frozen.fact_ref == moved_fact
    receipt = store.latest_household_projection(MOVE_HH_A)
    assert receipt is not None
    projected = next(
        slot for slot in receipt.projection.projected_slots if slot.slot_name == "capacity_band"
    )
    assert projected.state is SlotState.UNKNOWN
    assert projected.contributing_fact_ref is None


def check_a_merge_successor_recovers_moved_evidence_through_the_guarded_path(
    factory: ProfileStoreFactory,
) -> None:
    """Moved evidence is re-resolved onto an UNKNOWN successor slot and reported."""

    store, survivor, result, moved_fact = _apply_profile_merge(factory)
    assert result.restored_slots == ("capacity_band",)
    assert result.restoration_conflicts == ()
    restored = _slot_by_name(
        store.effective_slots_for_profile(MOVE_HH_A, survivor.person_id), "capacity_band"
    )
    assert restored.state is SlotState.CONFIRMED
    assert restored.fact_ref == moved_fact
    assert restored.resolved_by is ResolvedBy.deterministic


def check_restoration_records_a_conflict_instead_of_forcing_a_transition(
    factory: ProfileStoreFactory,
) -> None:
    """The successor's existing monotone resolution wins and the conflict is visible."""

    store, survivor, result, moved_fact = _apply_profile_merge(factory, conflicting_successor=True)
    assert result.restored_slots == ()
    assert result.restoration_conflicts == ("capacity_band",)
    retained = _slot_by_name(
        store.effective_slots_for_profile(MOVE_HH_A, survivor.person_id), "capacity_band"
    )
    assert retained.state is SlotState.CONFIRMED
    assert retained.fact_ref is not None
    assert retained.fact_ref != moved_fact
    assert str(moved_fact) in result.moved_fact_ids


def check_restoration_reads_the_moved_profiles_slots_not_the_household_winner(
    factory: ProfileStoreFactory,
) -> None:
    """A co-profile's winning same-name slot cannot hide the moved person's evidence."""

    store = factory()
    store.create_household(
        MOVE_HH_A,
        "Two profiled people",
        people=[
            _person(MOVE_HH_A, _MOVE_A, PersonKind.candidate),
            _person(MOVE_HH_A, _MOVE_B, PersonKind.household_member),
        ],
    )
    store.instantiate_profile(_repair_profile(MOVE_HH_A, _MOVE_A))
    store.instantiate_profile(_repair_profile(MOVE_HH_A, _MOVE_B))
    selected = _source_ref("source-332-hidden-moved")
    retained = _source_ref("source-332-household-winner")
    store.record_source_ref(_MOVE_A, selected)
    store.record_source_ref(_MOVE_B, retained)
    moved_fact = _append_profile_fact(
        store,
        household=MOVE_HH_A,
        person=_MOVE_A,
        slot_name="capacity_band",
        source_refs=(selected,),
        resolved_by=ResolvedBy.research,
    )
    retained_fact = _append_profile_fact(
        store,
        household=MOVE_HH_A,
        person=_MOVE_B,
        slot_name="capacity_band",
        source_refs=(retained,),
    )

    result = store.repair_split(
        _MOVE_A,
        [selected],
        reason="co-profile evidence belongs to the extracted person",
        operator="reviewer",
        new_person_id=_MOVE_SPLIT,
        new_household_id=MOVE_HH_SPLIT,
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )

    assert result.moved_slots == ("capacity_band",)
    assert result.restored_slots == ("capacity_band",)
    source = _slot_by_name(store.effective_slots_for_profile(MOVE_HH_A, _MOVE_A), "capacity_band")
    retained_slot = _slot_by_name(
        store.effective_slots_for_profile(MOVE_HH_A, _MOVE_B), "capacity_band"
    )
    restored = _slot_by_name(
        store.effective_slots_for_profile(MOVE_HH_SPLIT, _MOVE_SPLIT), "capacity_band"
    )
    assert _slot_signature(source) == (SlotState.UNKNOWN, None, None, False)
    assert retained_slot.state is SlotState.CONFIRMED and retained_slot.fact_ref == retained_fact
    assert restored.state is SlotState.CONFIRMED and restored.fact_ref == moved_fact
    assert restored.resolved_by is ResolvedBy.research
    assert restored.research_contributed is True
    assert store.snapshot(MOVE_HH_A).slot("capacity_band").fact_ref == retained_fact
    with raises(ValueError, "the effective owner has left the source household"):
        store.resolve_profile_slot(
            SlotRef(
                household_id=MOVE_HH_A,
                person_id=_MOVE_A,
                slot_name="exec_or_founder_role",
            ),
            SlotState.CONFIRMED,
            moved_fact,
            ResolvedBy.deterministic,
        )


def check_a_repair_spends_nothing_and_queues_nothing(factory: ProfileStoreFactory) -> None:
    """A deterministic repair neither creates research work nor records a research run."""

    store, _profile, selected, _moved_fact, _mixed = _seed_split_with_resolved_evidence(factory)
    observed_households = (MOVE_HH_A, MOVE_HH_SPLIT)
    queue_before = store.queued_candidates()
    runs_before = {
        (household, call_site): store.latest_run(household, call_site)
        for household in observed_households
        for call_site in CallSite
    }
    store.repair_split(
        _MOVE_A,
        [selected],
        reason="two people filed as one",
        operator="reviewer",
        new_person_id=_MOVE_SPLIT,
        new_household_id=MOVE_HH_SPLIT,
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )
    assert store.queued_candidates() == queue_before
    assert {
        (household, call_site): store.latest_run(household, call_site)
        for household in observed_households
        for call_site in CallSite
    } == runs_before
    # Keep this check staged with the effective-read implementation: a repair that spends
    # nothing but still exposes the departed evidence is not a correct zero-spend repair.
    effective = _slot_by_name(
        store.effective_slots_for_profile(MOVE_HH_A, _MOVE_A), "capacity_band"
    )
    assert effective.state is SlotState.UNKNOWN


def check_receipt_snapshot_and_score_inputs_agree_after_repair(
    factory: ProfileStoreFactory,
) -> None:
    """The receipt and snapshot equal the effective rows supplied to projection/scoring."""

    store, profile, _result, _moved_fact, _mixed = _apply_profile_split(factory)
    effective = tuple(store.effective_slots_for_profile(MOVE_HH_A, profile.person_id))
    score_input = ProfileProjectionInput(profile=profile, slots=effective)
    expected_projection = project_household(MOVE_HH_A, (score_input,))
    receipt = store.latest_household_projection(MOVE_HH_A)
    assert receipt is not None
    assert receipt.projection == expected_projection

    expected_snapshot_slots = projected_slots_to_legacy_rows(expected_projection, (score_input,))
    actual_snapshot_slots = store.snapshot(MOVE_HH_A).slots
    assert {slot.slot_name: _slot_signature(slot) for slot in actual_snapshot_slots} == {
        slot.slot_name: _slot_signature(slot) for slot in expected_snapshot_slots
    }


def check_a_disposition_reference_waives_only_what_the_plan_adjudicates(
    factory: ProfileStoreFactory,
) -> None:
    """A caller-supplied string cannot buy a refusal it has nothing to do with.

    The waiver and the plan are two decisions and they must not be made apart. When the
    named people hold no profile there is nothing to move, so the disposition reference has
    bought nothing and the household-scoped refusal stands — otherwise a repair naming only
    the *unprofiled* adults of profiled households runs the legacy cross-boundary path, which
    is the exact shape ADR-0024's Context names and slice 1 widened the guard to close from
    the front. No corruption follows in the shape below (an unprofiled person owns no
    resolved slot, so the copy never fires, and the baseline's overlay trigger sits behind it), and that is the
    point: the safety is incidental, and #297 and #298 were both incidental safety.
    """

    store = _seed_repair_households(factory)
    store.create_household(
        REPAIR_HH_OTHER,
        "Second profiled household",
        people=[
            _person(REPAIR_HH_OTHER, _OTHER, PersonKind.candidate),
            _person(REPAIR_HH_OTHER, _SECOND_UNPROFILED, PersonKind.household_member),
        ],
    )
    store.instantiate_profile(_repair_profile(REPAIR_HH_OTHER, _OTHER))
    store.record_source_ref(_SECOND_UNPROFILED, _source_ref("source-295-second-unprofiled"))
    store.record_source_ref(_UNPROFILED_ADULT, _source_ref("source-295-unprofiled"))

    assert store.profile_for_person(REPAIR_HH_PROFILED, _UNPROFILED_ADULT) is None
    assert store.profile_for_person(REPAIR_HH_OTHER, _SECOND_UNPROFILED) is None

    # Merge: two unprofiled people, in two households that both hold a profile.
    _refuses_for_a_profiled_household(
        lambda: store.repair_merge(
            _UNPROFILED_ADULT,
            _SECOND_UNPROFILED,
            reason="duplicate",
            operator="reviewer",
            apply=True,
            disposition_ref=MOVE_DISPOSITION,
        ),
        "merge of unprofiled people in profiled households, with a disposition reference",
    )
    # Split: the source household is profiled, the named source person is not.
    _refuses_for_a_profiled_household(
        lambda: store.repair_split(
            _UNPROFILED_ADULT,
            [_source_ref("source-295-unprofiled")],
            reason="two people filed as one",
            operator="reviewer",
            new_person_id=PersonId("person-295-waiver-split"),
            new_household_id=HouseholdId("hh-295-waiver-split"),
            apply=True,
            disposition_ref=MOVE_DISPOSITION,
        ),
        "split of an unprofiled person out of a profiled household, with a disposition reference",
    )
    # Nothing was applied and nothing was profiled on the way past.
    assert _SECOND_UNPROFILED not in getattr(store, "identity_tombstones", {})
    assert store.profile_for_person(REPAIR_HH_PROFILED, _UNPROFILED_ADULT) is None
    assert store.profile_for_person(HouseholdId("hh-295-waiver-split"), _UNPROFILED_ADULT) is None

    # And the reference still buys exactly what it should: a profiled *person* moves.
    store.record_source_ref(_OTHER, _source_ref("source-295-other-crm"))
    moved = store.repair_merge(
        _PROFILED_ADULT,
        _OTHER,
        reason="duplicate",
        operator="reviewer",
        apply=True,
        disposition_ref=MOVE_DISPOSITION,
    )
    assert moved.applied is True
    assert moved.superseded_profile_id is not None


def check_research_anchor_id_is_deterministic_and_idempotent_append(
    factory: ProfileStoreFactory,
) -> None:
    store, alice, _ = _seed(factory)
    target = store.append_research_anchor(
        ResearchAnchor(
            household_id=alice.household_id,
            person_id=alice.person_id,
            profile_id=alice.profile_id,
            anchor_class=AnchorClass.municipality,
            anchor_value="Boulder, CO",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-429-target",
            recorded_by="operator@example.com",
            recorded_at=NOW - timedelta(minutes=1),
        )
    )
    anchor = ResearchAnchor(
        household_id=alice.household_id,
        person_id=alice.person_id,
        profile_id=alice.profile_id,
        anchor_class=AnchorClass.municipality,
        anchor_value="Denver, CO",
        origin=AnchorOrigin.retrieval,
        origin_ref="ticket-429-001",
        source_url="https://example.test/denver",
        recorded_by="operator@example.com",
        recorded_at=NOW,
        supersedes_anchor_id=target.anchor_id,
    )
    expected_id = derive_anchor_id(
        str(alice.profile_id),
        AnchorClass.municipality,
        "denver, co",
        "ticket-429-001",
    )
    assert anchor.anchor_id == expected_id

    appended1 = store.append_research_anchor(anchor)
    assert appended1.anchor_id == expected_id

    # A replay may have a later observed timestamp, but every other stored field must match.
    appended2 = store.append_research_anchor(
        anchor.model_copy(update={"recorded_at": NOW + timedelta(minutes=1)})
    )
    assert appended2.anchor_id == expected_id

    rows = store.research_anchors_for_profile(alice.profile_id)
    assert len(rows) == 2
    assert rows[-1].anchor_id == expected_id

    mismatches = (
        {"anchor_value": "DENVER, CO"},
        {"origin": AnchorOrigin.first_party},
        {"source_url": "https://example.test/different"},
        {"source_date": NOW.date()},
        {"recorded_by": "different-operator"},
        {"supersedes_anchor_id": None},
    )
    for update in mismatches:
        try:
            store.append_research_anchor(anchor.model_copy(update=update))
        except ValueError as exc:
            assert "must match the stored content" in str(exc)
        else:
            raise AssertionError(f"idempotent append accepted differing content: {update}")


def check_research_anchor_effective_derivation_and_supersession(
    factory: ProfileStoreFactory,
) -> None:
    store, alice, _ = _seed(factory)
    t1 = NOW + timedelta(minutes=1)
    t2 = NOW + timedelta(minutes=2)
    t3 = NOW + timedelta(minutes=3)
    t4 = NOW + timedelta(minutes=4)

    a1 = store.append_research_anchor(
        ResearchAnchor(
            household_id=alice.household_id,
            person_id=alice.person_id,
            profile_id=alice.profile_id,
            anchor_class=AnchorClass.municipality,
            anchor_value="Austin, TX",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-001",
            recorded_by="operator@example.com",
            recorded_at=t1,
        )
    )
    a2 = store.append_research_anchor(
        ResearchAnchor(
            household_id=alice.household_id,
            person_id=alice.person_id,
            profile_id=alice.profile_id,
            anchor_class=AnchorClass.municipality,
            anchor_value="Dallas, TX",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-002",
            recorded_by="operator@example.com",
            recorded_at=t2,
            supersedes_anchor_id=a1.anchor_id,
        )
    )
    try:
        store.append_research_anchor(
            ResearchAnchor(
                household_id=alice.household_id,
                person_id=alice.person_id,
                profile_id=alice.profile_id,
                anchor_class=AnchorClass.municipality,
                anchor_value="Houston, TX",
                origin=AnchorOrigin.operator,
                origin_ref="ticket-002-second-successor",
                recorded_by="operator@example.com",
                recorded_at=t2 + timedelta(seconds=1),
                supersedes_anchor_id=a1.anchor_id,
            )
        )
    except ValueError as exc:
        assert "already has a successor" in str(exc)
    else:
        raise AssertionError("one anchor accepted two successor rows")
    a3 = store.append_research_anchor(
        ResearchAnchor(
            household_id=alice.household_id,
            person_id=alice.person_id,
            profile_id=alice.profile_id,
            anchor_class=AnchorClass.occupation_hint,
            anchor_value="Software Engineer",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-003",
            recorded_by="operator@example.com",
            recorded_at=t3,
        )
    )

    rows = store.research_anchors_for_profile(alice.profile_id)
    assert len(rows) == 3
    assert [r.anchor_id for r in rows] == [a1.anchor_id, a2.anchor_id, a3.anchor_id]

    effective = effective_anchors(rows)
    assert len(effective) == 2
    assert effective[AnchorClass.municipality].anchor_value_norm == "dallas, tx"
    assert effective[AnchorClass.occupation_hint].anchor_value_norm == "software engineer"

    # Now withdraw occupation_hint using 'none' sentinel
    store.append_research_anchor(
        ResearchAnchor(
            household_id=alice.household_id,
            person_id=alice.person_id,
            profile_id=alice.profile_id,
            anchor_class=AnchorClass.occupation_hint,
            anchor_value="none",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-004",
            recorded_by="operator@example.com",
            recorded_at=t4,
            supersedes_anchor_id=a3.anchor_id,
        )
    )
    rows_after = store.research_anchors_for_profile(alice.profile_id)
    assert len(rows_after) == 4
    effective_after = effective_anchors(rows_after)
    assert len(effective_after) == 1
    assert AnchorClass.occupation_hint not in effective_after
    assert effective_after[AnchorClass.municipality].anchor_value_norm == "dallas, tx"


def check_research_anchor_digest_is_order_independent(
    factory: ProfileStoreFactory,
) -> None:
    store, alice, _ = _seed(factory)
    a_muni = ResearchAnchor(
        household_id=alice.household_id,
        person_id=alice.person_id,
        profile_id=alice.profile_id,
        anchor_class=AnchorClass.municipality,
        anchor_value="Denver, CO",
        origin=AnchorOrigin.operator,
        origin_ref="ticket-1",
        recorded_by="op",
        recorded_at=NOW,
    )
    a_occ = ResearchAnchor(
        household_id=alice.household_id,
        person_id=alice.person_id,
        profile_id=alice.profile_id,
        anchor_class=AnchorClass.occupation_hint,
        anchor_value="Architect",
        origin=AnchorOrigin.operator,
        origin_ref="ticket-2",
        recorded_by="op",
        recorded_at=NOW,
    )
    d1 = anchor_digest({AnchorClass.municipality: a_muni, AnchorClass.occupation_hint: a_occ})
    d2 = anchor_digest({AnchorClass.occupation_hint: a_occ, AnchorClass.municipality: a_muni})
    assert d1 is not None
    assert len(d1) == 12
    assert d1 == d2
    assert anchor_digest({}) is None


def check_parked_profiles_filtering_and_recency(
    factory: ProfileStoreFactory,
) -> None:
    store, alice, bob = _seed(factory)
    # Put alice in ambiguous posture
    store.record_profile_research_posture(
        str(alice.profile_id),
        ProfileResearchPosture.ambiguous,
        attempted_at=NOW,
    )
    # Alice is parked at ambiguous
    parked = store.parked_profiles(posture=ProfileResearchPosture.ambiguous)
    assert len(parked) == 1
    assert parked[0].profile_id == alice.profile_id

    # With flag: no anchors yet, so empty
    with_new = store.parked_profiles(
        posture=ProfileResearchPosture.ambiguous,
        with_new_anchor_since_last_attempt=True,
    )
    assert len(with_new) == 0

    # Record older anchor before attempt -> still empty
    store.append_research_anchor(
        ResearchAnchor(
            household_id=alice.household_id,
            person_id=alice.person_id,
            profile_id=alice.profile_id,
            anchor_class=AnchorClass.municipality,
            anchor_value="Boulder, CO",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-pre",
            recorded_by="op",
            recorded_at=NOW - timedelta(hours=1),
        )
    )
    assert (
        len(
            store.parked_profiles(
                posture=ProfileResearchPosture.ambiguous,
                with_new_anchor_since_last_attempt=True,
            )
        )
        == 0
    )

    # Record new anchor after last_research_attempt_at -> now matches!
    store.append_research_anchor(
        ResearchAnchor(
            household_id=alice.household_id,
            person_id=alice.person_id,
            profile_id=alice.profile_id,
            anchor_class=AnchorClass.occupation_hint,
            anchor_value="Engineer",
            origin=AnchorOrigin.operator,
            origin_ref="ticket-post",
            recorded_by="op",
            recorded_at=NOW + timedelta(hours=1),
        )
    )
    matching = store.parked_profiles(
        posture=ProfileResearchPosture.ambiguous,
        with_new_anchor_since_last_attempt=True,
    )
    assert len(matching) == 1
    assert matching[0].profile_id == alice.profile_id


def check_research_anchor_refuses_mismatched_owner_or_missing_superseded(
    factory: ProfileStoreFactory,
) -> None:
    store, alice, bob = _seed(factory)
    # Mismatched person_id for alice's profile_id
    mismatched = ResearchAnchor(
        household_id=alice.household_id,
        person_id=bob.person_id,
        profile_id=alice.profile_id,
        anchor_class=AnchorClass.municipality,
        anchor_value="Denver, CO",
        origin=AnchorOrigin.operator,
        origin_ref="ticket-bad-owner",
        recorded_by="op",
        recorded_at=NOW,
    )
    with raises(ValueError, "mismatched owner triple"):
        store.append_research_anchor(mismatched)

    # Unknown superseded anchor id
    bad_supersedes = ResearchAnchor(
        household_id=alice.household_id,
        person_id=alice.person_id,
        profile_id=alice.profile_id,
        anchor_class=AnchorClass.municipality,
        anchor_value="Denver, CO",
        origin=AnchorOrigin.operator,
        origin_ref="ticket-bad-super",
        recorded_by="op",
        recorded_at=NOW,
        supersedes_anchor_id="anchor-000000000000000000000000",
    )
    with raises(ValueError, "unknown superseded anchor"):
        store.append_research_anchor(bad_supersedes)


def check_retrieval_promotion_is_idempotent_ordered_and_immutable(
    factory: ProfileStoreFactory,
) -> None:
    store, alice, bob = _seed(factory)
    if hasattr(store, "register_bootstrap_research_batch"):
        from mip_contracts.bootstrap_research import (
            BootstrapBatchKind,
            BootstrapResearchBatch,
            BootstrapResearchBatchProfile,
        )

        batch = BootstrapResearchBatch(
            batch_id="bootstrap-batch-000000000000000000000001",
            batch_checksum="a" * 64,
            kind=BootstrapBatchKind.initial,
            source_manifest_checksum="b" * 64,
            source_content_checksum="c" * 64,
            planned_by="test",
            decision_ref="test",
            profiles=(
                BootstrapResearchBatchProfile(
                    ordinal=1,
                    household_id=alice.household_id,
                    person_id=alice.person_id,
                    profile_id=alice.profile_id,
                ),
            ),
        )
        store.register_bootstrap_research_batch(batch)
    first = RetrievalPromotion(
        retrieval_batch_id="retrieval-batch-z",
        retrieval_call_ids=("call-a-1", "call-a-2"),
        household_id=alice.household_id,
        person_id=alice.person_id,
        profile_id=alice.profile_id,
        disposition="anchored",
        reasons=("age_band: not promotable",),
        anchor_ids=("anchor-000000000000000000000001",),
        rerun_batch_id="bootstrap-batch-000000000000000000000001",
        promoted_at=NOW,
    )
    second = RetrievalPromotion(
        retrieval_batch_id="retrieval-batch-z",
        retrieval_call_ids=("call-b-1", "call-b-2"),
        household_id=bob.household_id,
        person_id=bob.person_id,
        profile_id=bob.profile_id,
        disposition="no_anchor",
        promoted_at=NOW,
    )
    assert store.append_retrieval_promotion(second) == second
    assert store.append_retrieval_promotion(first) == first
    # The observation time is not identity. Retrying the same durable decision returns
    # the original row, rather than rewriting it.
    assert (
        store.append_retrieval_promotion(
            first.model_copy(update={"promoted_at": NOW + timedelta(minutes=1)})
        )
        == first
    )
    assert store.retrieval_promotion_for(first.retrieval_batch_id, first.profile_id) == first
    assert store.retrieval_promotions_for_batch(first.retrieval_batch_id) == (first, second)
    assert store.retrieval_promotions_for_rerun_batch(first.rerun_batch_id or "") == (first,)
    assert store.retrieval_promotions_for_rerun_batch("unknown-rerun-batch") == ()
    with raises(ValueError, "a unique promotion pair cannot be rebound"):
        store.append_retrieval_promotion(
            first.model_copy(update={"reasons": ("different decision",)})
        )


def check_retrieval_promotion_records_evidence_once(factory: ProfileStoreFactory) -> None:
    store, alice, _ = _seed(factory)
    proposed = RetrievalPromotion(
        retrieval_batch_id="retrieval-batch-evidence",
        retrieval_call_ids=("call-evidence-1",),
        household_id=alice.household_id,
        person_id=alice.person_id,
        profile_id=alice.profile_id,
        disposition="anchored",
        anchor_ids=("anchor-000000000000000000000002",),
        promoted_at=NOW,
    )
    with raises(ValueError, "evidence cannot be prefilled on the disposition insert"):
        store.append_retrieval_promotion(
            proposed.model_copy(
                update={
                    "evidence_promoted_at": NOW,
                    "evidence_record_ids": ("evidence-bypass",),
                }
            )
        )
    promotion = store.append_retrieval_promotion(proposed)
    recorded = store.record_evidence_promotion(
        promotion.promotion_id,
        promoted_at=NOW + timedelta(minutes=1),
        evidence_record_ids=("evidence-1", "evidence-2"),
    )
    assert recorded.evidence_promoted_at == NOW + timedelta(minutes=1)
    assert recorded.evidence_record_ids == ("evidence-1", "evidence-2")
    assert (
        store.retrieval_promotion_for(promotion.retrieval_batch_id, promotion.profile_id)
        == recorded
    )
    with raises(ValueError, "the evidence receipt is a one-way transition"):
        store.record_evidence_promotion(
            promotion.promotion_id,
            promoted_at=NOW + timedelta(minutes=2),
            evidence_record_ids=("evidence-3",),
        )


# All staged #332 effective-read and restoration checks now run against both stores.
EXPECTED_TO_FAIL_UNTIL: set[str] = set()
EXPECTED_FAILURE_BY_CHECK: dict[str, str] = {}


PROFILE_STORE_CHECKS: tuple[Callable[[ProfileStoreFactory], None], ...] = (
    check_profiles_materialize_the_unchanged_person_scoped_inventory,
    check_profile_origin_is_append_only,
    check_profile_facts_cannot_cross_slot_surfaces,
    check_projections_name_every_profile_and_append,
    check_identity_merge_refuses_every_person_of_a_profiled_household,
    check_identity_split_refuses_a_profiled_source_or_destination_household,
    check_identity_repair_still_works_between_unprofiled_households,
    check_a_repaired_household_can_still_gain_its_first_profile,
    check_the_pre_profile_owner_still_adopts_their_own_surface,
    check_a_live_profile_has_no_lineage_but_is_its_own_chain,
    check_profile_lineage_is_appended_once_and_replays_as_a_no_op,
    check_profile_lineage_requires_both_profiles_to_exist,
    check_profile_lineage_walks_a_chain_from_either_end,
    check_two_repairs_may_converge_on_one_successor,
    check_profile_lineage_refuses_a_cycle,
    check_profile_lineage_does_not_move_a_profile_or_its_slots,
    check_supersessions_for_household_reads_only_this_households_retirements,
    check_a_lineage_walk_refuses_a_truncated_answer,
    check_the_successor_profile_id_is_deterministic,
    check_a_profile_aware_merge_supersedes_rather_than_moving_a_profile,
    check_a_merge_into_an_unprofiled_survivor_instantiates_a_deterministic_successor,
    check_a_profile_aware_repair_refuses_a_web_only_disposition_reference,
    check_a_profile_aware_split_parks_its_successor_and_supersedes_nothing,
    check_a_superseded_profile_admits_no_new_slot_resolution,
    check_a_profile_aware_repair_replays_as_a_no_op,
    check_a_superseded_profile_contributes_nothing_to_the_new_projection,
    check_effective_slots_apply_the_latest_overlay_and_zero_superseded_profiles,
    check_a_split_source_receipt_reads_departed_slots_as_unknown,
    check_a_merge_successor_recovers_moved_evidence_through_the_guarded_path,
    check_restoration_records_a_conflict_instead_of_forcing_a_transition,
    check_restoration_reads_the_moved_profiles_slots_not_the_household_winner,
    check_a_repair_spends_nothing_and_queues_nothing,
    check_receipt_snapshot_and_score_inputs_agree_after_repair,
    check_a_disposition_reference_waives_only_what_the_plan_adjudicates,
    check_research_anchor_id_is_deterministic_and_idempotent_append,
    check_research_anchor_effective_derivation_and_supersession,
    check_research_anchor_digest_is_order_independent,
    check_parked_profiles_filtering_and_recency,
    check_research_anchor_refuses_mismatched_owner_or_missing_superseded,
    check_retrieval_promotion_is_idempotent_ordered_and_immutable,
    check_retrieval_promotion_records_evidence_once,
)


__all__ = [
    "EXPECTED_FAILURE_BY_CHECK",
    "EXPECTED_TO_FAIL_UNTIL",
    "PROFILE_STORE_CHECKS",
    "ProfileStoreFactory",
    "ProfileStoreUnderTest",
    "check_a_lineage_walk_refuses_a_truncated_answer",
    "check_a_live_profile_has_no_lineage_but_is_its_own_chain",
    "check_supersessions_for_household_reads_only_this_households_retirements",
    "check_a_repaired_household_can_still_gain_its_first_profile",
    "check_identity_merge_refuses_every_person_of_a_profiled_household",
    "check_identity_repair_still_works_between_unprofiled_households",
    "check_identity_split_refuses_a_profiled_source_or_destination_household",
    "check_profile_facts_cannot_cross_slot_surfaces",
    "check_a_disposition_reference_waives_only_what_the_plan_adjudicates",
    "check_a_merge_into_an_unprofiled_survivor_instantiates_a_deterministic_successor",
    "check_a_profile_aware_merge_supersedes_rather_than_moving_a_profile",
    "check_a_profile_aware_repair_refuses_a_web_only_disposition_reference",
    "check_a_profile_aware_repair_replays_as_a_no_op",
    "check_a_profile_aware_split_parks_its_successor_and_supersedes_nothing",
    "check_a_repair_spends_nothing_and_queues_nothing",
    "check_a_merge_successor_recovers_moved_evidence_through_the_guarded_path",
    "check_a_split_source_receipt_reads_departed_slots_as_unknown",
    "check_a_superseded_profile_admits_no_new_slot_resolution",
    "check_a_superseded_profile_contributes_nothing_to_the_new_projection",
    "check_effective_slots_apply_the_latest_overlay_and_zero_superseded_profiles",
    "check_profile_lineage_does_not_move_a_profile_or_its_slots",
    "check_profile_lineage_is_appended_once_and_replays_as_a_no_op",
    "check_profile_lineage_refuses_a_cycle",
    "check_profile_lineage_requires_both_profiles_to_exist",
    "check_profile_lineage_walks_a_chain_from_either_end",
    "check_profile_origin_is_append_only",
    "check_profiles_materialize_the_unchanged_person_scoped_inventory",
    "check_projections_name_every_profile_and_append",
    "check_receipt_snapshot_and_score_inputs_agree_after_repair",
    "check_restoration_records_a_conflict_instead_of_forcing_a_transition",
    "check_restoration_reads_the_moved_profiles_slots_not_the_household_winner",
    "check_the_pre_profile_owner_still_adopts_their_own_surface",
    "check_the_successor_profile_id_is_deterministic",
    "check_two_repairs_may_converge_on_one_successor",
    "check_research_anchor_id_is_deterministic_and_idempotent_append",
    "check_research_anchor_effective_derivation_and_supersession",
    "check_research_anchor_digest_is_order_independent",
    "check_parked_profiles_filtering_and_recency",
    "check_research_anchor_refuses_mismatched_owner_or_missing_superseded",
]
