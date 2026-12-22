# ruff: noqa: F401, F403, F405, F811
"""Repeatable-evidence conformance checks (ADR-0021, issues #250/#258).

One suite, both stores. The checks below are the properties that make the two-layer model
safe rather than merely present: records repeat, records are append-only, and no number of
records moves a canonical slot.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from mip_contracts.domain import Person
from mip_contracts.education import (
    DegreeLevel,
    EducationAnchorKind,
    EducationDateBasis,
    EducationIdentityAnchor,
    EducationRecordSubtype,
    EducationSourceKind,
    education_detail,
)
from mip_contracts.education_projection import attendance_phrase, education_records, institutions
from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    PersonKind,
    ResearchClaimState,
    SlotState,
)
from mip_contracts.errors import EvidenceRecordImmutable
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordDetail,
    EvidenceRecordKind,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    evidence_record_id,
    new_evidence_record,
)
from mip_contracts.financial import (
    AmountKind,
    AmountPrecision,
    FinancialRecordDetail,
    FinancialRecordSubtype,
    financial_detail,
)
from mip_contracts.financial_projection import (
    may_be_considered_for_personal_capacity,
    qualifiers_for,
    stated_amounts,
)
from mip_contracts.ids import ClaimId, EvidenceRecordId, HouseholdId, PersonId, RunId
from mip_contracts.regional import RegionalTieBasis, RegionalTieSubtype, regional_tie_detail
from mip_contracts.regional_projection import (
    embeddedness_events,
    profiles_grounded_by,
    regional_records,
)
from mip_contracts.role_projection import household_attached, records_for_profile
from mip_contracts.roles import RoleRecordSubtype, role_detail

from ._shared import *  # noqa: F401,F403
from ._shared import _seeded

RUN = RunId("run-evidence-conformance")


def _record(
    household: HouseholdId,
    claim_id: str,
    *,
    category: ClaimCategory = ClaimCategory.career,
    claim: str = "Alderbrook Chamber of Commerce lists him as a board member.",
    state: ResearchClaimState = ResearchClaimState.CONFIRMED,
    person_id: PersonId | None = None,
    detail: EvidenceRecordDetail | None = None,
    subject_attribution: EvidenceSubjectAttribution = EvidenceSubjectAttribution.primary_person,
    recorded_at: datetime | None = None,
    #: Audit metadata only, and ``None`` for the one category that never competed for a
    #: slot: issue #256's ``education`` maps to none by design (#256 §2.1).
    candidate_slot: str | None = "exec_or_founder_role",
    attachment_reason: str = "no_open_slot_for_category",
) -> EvidenceRecord:
    return new_evidence_record(
        household_id=household,
        run_id=RUN,
        claim_id=ClaimId(claim_id),
        category=category,
        claim=claim,
        source_url=f"https://example.org/{claim_id}",
        source_date=date(2026, 3, 1),
        date_status=DateStatus.dated,
        state=state,
        confidence=ClaimConfidence.medium,
        candidate_slot=candidate_slot,
        attachment_reason=attachment_reason,
        subject_attribution=subject_attribution,
        person_id=person_id,
        detail=detail,
        recorded_at=recorded_at or datetime(2026, 3, 2, 12, tzinfo=UTC),
    )


def check_evidence_records_repeat_under_one_category(factory: StoreFactory) -> None:
    """The whole point of the layer: a household may hold many records for one category.

    This is what the 15 singleton slots cannot express, and what quarantined 47 of the 101
    Issue #239 unmapped claims.
    """
    store, household = _seeded(factory)
    for index in range(3):
        store.append_evidence_record(_record(household, f"claim-{index}"))  # type: ignore[attr-defined]
    records = store.evidence_records_for(household)  # type: ignore[attr-defined]
    assert len(records) == 3, f"expected three repeatable records, got {len(records)}"
    assert len({record.record_id for record in records}) == 3
    assert all(record.category is ClaimCategory.career for record in records)


def check_evidence_records_filter_by_category(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    store.append_evidence_record(_record(household, "claim-career"))  # type: ignore[attr-defined]
    store.append_evidence_record(  # type: ignore[attr-defined]
        _record(household, "claim-regional", category=ClaimCategory.regional)
    )
    careers = store.evidence_records_for(household, category=ClaimCategory.career)  # type: ignore[attr-defined]
    assert [record.claim_id for record in careers] == ["claim-career"]
    assert len(store.evidence_records_for(household)) == 2  # type: ignore[attr-defined]


def check_evidence_append_is_idempotent_and_append_only(factory: StoreFactory) -> None:
    """Re-mapping a run must not duplicate, and must not rewrite (ADR-0021).

    Identity is derived from (household, run, claim), so the same claim mapped twice is one
    row. Different content under that identity is a rewrite of history, and the store
    refuses it — the append-only way to change a judgment is a superseding record.
    """
    store, household = _seeded(factory)
    record = _record(household, "claim-idempotent")
    first = store.append_evidence_record(record)  # type: ignore[attr-defined]
    again = store.append_evidence_record(record)  # type: ignore[attr-defined]
    assert first == again
    assert len(store.evidence_records_for(household)) == 1  # type: ignore[attr-defined]

    rewritten = record.model_copy(update={"claim": "A different proposition entirely."})
    with raises(EvidenceRecordImmutable, "records are append-only"):
        store.append_evidence_record(rewritten)  # type: ignore[attr-defined]
    assert store.evidence_records_for(household)[0].claim == record.claim  # type: ignore[attr-defined]


def check_evidence_records_never_resolve_a_slot(factory: StoreFactory) -> None:
    """A record names a ``candidate_slot`` for audit and resolves nothing.

    UNKNOWN stays unknown: appending evidence must not make a slot look answered, and must
    not make it look ABSENT either (FR8).
    """
    store, household = _seeded(factory)
    store.append_evidence_record(_record(household, "claim-inert"))  # type: ignore[attr-defined]
    slot = store.snapshot(household).slot("exec_or_founder_role")  # type: ignore[attr-defined]
    assert slot.state is SlotState.UNKNOWN, (
        "an evidence record moved a canonical slot; the scoring projection stays singleton "
        "and is resolved only by a fact (ADR-0021)"
    )
    assert slot.research_contributed is False
    assert slot.resolved_by is None


def check_contradicted_evidence_stays_visible_and_negative(factory: StoreFactory) -> None:
    """Issue #258: a contradicted claim round-trips as contradicted, never as support."""
    store, household = _seeded(factory)
    store.append_evidence_record(  # type: ignore[attr-defined]
        _record(
            household,
            "claim-contradicted",
            state=ResearchClaimState.CONTRADICTED,
            claim="An undated bio still describes him as the current chief investment officer.",
        )
    )
    stored = store.evidence_records_for(household)[0]  # type: ignore[attr-defined]
    assert stored.state is ResearchClaimState.CONTRADICTED
    assert stored.temporal_status is EvidenceTemporalStatus.contradicted
    assert stored.is_current is False


def check_evidence_records_round_trip_every_field(factory: StoreFactory) -> None:
    """Contradiction, qualifier and supersession fields survive persistence.

    They are unused by the first slice's mapper path, which is exactly why they need a
    round-trip check: an unexercised column is where a persistence bug hides until the
    slice that needs it.
    """
    store, household = _seeded(factory)
    base = _record(household, "claim-underlying")
    store.append_evidence_record(base)  # type: ignore[attr-defined]
    qualifier = base.model_copy(
        update={
            "record_id": evidence_record_id(household, RUN, ClaimId("claim-qualifier")),
            "claim_id": ClaimId("claim-qualifier"),
            "claim": "The parties did not disclose the financial terms.",
            "record_kind": EvidenceRecordKind.qualifier,
            "qualifies_record_id": base.record_id,
            "proposition_key": "proposition-acquisition-terms",
            "underlying_event_key": "event-acquisition",
            "disputed_field": "consideration",
            "recorded_at": datetime(2026, 3, 3, 12, tzinfo=UTC),
        }
    )
    store.append_evidence_record(qualifier)  # type: ignore[attr-defined]
    stored = {record.claim_id: record for record in store.evidence_records_for(household)}  # type: ignore[attr-defined]
    persisted = stored["claim-qualifier"]
    assert persisted == qualifier, "an evidence record did not round-trip unchanged"
    assert persisted.qualifies_record_id == base.record_id
    assert persisted.underlying_event_key == "event-acquisition"


def check_role_records_attach_to_one_profile_and_round_trip(factory: StoreFactory) -> None:
    """Issue #252: attachment and domain payload survive both stores, unchanged.

    Two records, two attachments: Bob's own executive role attaches to *Bob's* profile as
    his own subject evidence, and the gala co-chairship both adults are named on attaches
    to the household and to no profile. Reading Alice's records back must return neither —
    a spouse's role rendered inside Alice's section is the #280 defect wearing a new coat
    (ADR-0023 §5).
    """
    store = factory()
    store.create_household(  # type: ignore[attr-defined]
        HH,
        "Conformance Household",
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
    detail = role_detail(
        subtype=RoleRecordSubtype.executive_role,
        organization_name="Fernwood Freight Partners",
        role_title="Co-Head, Ports & Rail",
    )
    own = _record(HH, "claim-role", person_id=PersonId("bob"), detail=detail)
    joint = _record(
        HH,
        "claim-joint",
        claim="The foundation listed both of them as hosts of its 2022 dinner.",
        subject_attribution=EvidenceSubjectAttribution.household,
        detail=role_detail(
            subtype=RoleRecordSubtype.civic_appointment,
            organization_name="Example Community Arts Fund",
            role_title="Dinner host",
        ),
    )
    store.append_evidence_record(own)  # type: ignore[attr-defined]
    store.append_evidence_record(joint)  # type: ignore[attr-defined]

    stored = {record.claim_id: record for record in store.evidence_records_for(HH)}  # type: ignore[attr-defined]
    assert stored["claim-role"] == own, "a role record did not round-trip unchanged"
    assert stored["claim-role"].detail == detail
    assert stored["claim-joint"].person_id is None

    records = tuple(stored.values())
    assert [record.claim_id for record in records_for_profile(records, PersonId("bob"))] == [
        "claim-role"
    ]
    assert records_for_profile(records, PersonId("alice")) == ()
    assert [record.claim_id for record in household_attached(records)] == ["claim-joint"]


def check_regional_records_keep_their_region_and_holders(factory: StoreFactory) -> None:
    """Issue #254: the regional payload survives both stores, whole.

    Two properties the domain rests on and neither store may lose. The **named holders**
    are what ADR-0022 §3 grounds a joint deed on — a store that dropped them would leave a
    parcel that cannot be asked whose it is — and the **region** is all the location there
    is; a regional tie stores a region label and a parcel identifier, not the situs
    address (#254 §2.2, which ADR-0029 leaves as a field-shape choice, not a rule).

    The parcel is a joint instrument, so it attributes to the household and attaches to no
    profile, exactly as #252's joint act does; and the valuation on the same parcel shares
    its underlying event, so a parcel and its assessed value never read as two ties.
    """
    store, household = _seeded(factory)
    detail = regional_tie_detail(
        subtype=RegionalTieSubtype.owned_residential_property,
        region_label="Alderbrook, NY",
        in_target_region=True,
        tie_basis=RegionalTieBasis.public_instrument,
        parcel_identifier="150.00-1-23",
        ownership_named_holders=("Osgood Frederick", "Osgood Nell"),
    )
    parcel = _record(
        household,
        "claim-parcel",
        category=ClaimCategory.regional,
        claim="The tentative roll lists both of them as co-owners of a residence in Alderbrook.",
        subject_attribution=EvidenceSubjectAttribution.household,
        detail=detail,
    ).model_copy(update={"underlying_event_key": "event-alderbrook-residence"})
    valuation = _record(
        household,
        "claim-valuation",
        category=ClaimCategory.capacity,
        claim="The tentative roll assigns the jointly owned residence a full market value.",
        subject_attribution=EvidenceSubjectAttribution.household,
    ).model_copy(update={"underlying_event_key": "event-alderbrook-residence"})
    store.append_evidence_record(parcel)  # type: ignore[attr-defined]
    store.append_evidence_record(valuation)  # type: ignore[attr-defined]

    stored = {record.claim_id: record for record in store.evidence_records_for(household)}  # type: ignore[attr-defined]
    assert stored["claim-parcel"] == parcel, "a regional record did not round-trip unchanged"
    assert stored["claim-parcel"].detail == detail
    assert stored["claim-parcel"].person_id is None, "a joint instrument names no profile"
    assert stored["claim-valuation"].detail is None, "an assessed value is not a regional tie"

    records = tuple(stored.values())
    assert [record.claim_id for record in regional_records(records)] == ["claim-parcel"]
    assert embeddedness_events(records) == ("event-alderbrook-residence",)
    assert profiles_grounded_by(
        stored["claim-parcel"], {PersonId("frederick"): "Frederick Osgood"}
    ) == (PersonId("frederick"),)


def check_financial_records_keep_whose_amount_it_is(factory: StoreFactory) -> None:
    """Issue #253: the amount, its owner and the personal bridge survive both stores.

    Three records and one boundary. A firm's AUM figure is the firm's however the record is
    attributed; a person's own donor band carries the bridge a source stated; and the
    qualifier that constrains the AUM figure comes back attached to it, because a qualified
    amount that reads back alone is a qualified amount rendered unqualified (#253 §2.4).
    """
    store, household = _seeded(factory)
    aum = financial_detail(
        subtype=FinancialRecordSubtype.assets_under_management,
        entity_name="Tamarack Capital",
        amount_kind=AmountKind.firm,
        amount_precision=AmountPrecision.reported_estimate,
        amount_minor_units=31_000_000_000,
        currency="USD",
    )
    firm_record = _record(
        household,
        "claim-aum",
        claim="A trade newsletter reported the firm's assets under management at $310 million.",
        subject_attribution=EvidenceSubjectAttribution.firm,
        detail=aum,
    )
    band = _record(
        household,
        "claim-band",
        claim="Reading Lamp Project's annual report lists her in its $300-$799 supporter tier.",
        detail=financial_detail(
            subtype=FinancialRecordSubtype.donor_band,
            entity_name="Reading Lamp Project",
            amount_kind=AmountKind.personal,
            amount_precision=AmountPrecision.band,
            band_low=30_000,
            band_high=79_900,
            currency="USD",
            personal_bridge_supported=True,
            personal_bridge_basis="listed in the $300-$799 supporter tier",
        ),
    )
    store.append_evidence_record(firm_record)  # type: ignore[attr-defined]
    store.append_evidence_record(band)  # type: ignore[attr-defined]
    qualifier = EvidenceRecord.model_validate(
        {
            **_record(
                household,
                "claim-undisclosed",
                claim="The announcement said the transaction's terms were not disclosed.",
                subject_attribution=EvidenceSubjectAttribution.firm,
                detail=financial_detail(
                    subtype=FinancialRecordSubtype.entity_transaction,
                    entity_name="Tamarack Capital",
                ),
            ).model_dump(mode="json"),
            "record_kind": EvidenceRecordKind.qualifier.value,
            "qualifies_record_id": str(firm_record.record_id),
        }
    )
    store.append_evidence_record(qualifier)  # type: ignore[attr-defined]

    stored = {record.claim_id: record for record in store.evidence_records_for(household)}  # type: ignore[attr-defined]
    assert stored["claim-aum"] == firm_record, "a financial record did not round-trip unchanged"
    assert stored["claim-aum"].detail == aum
    kept = stored["claim-band"].detail
    assert isinstance(kept, FinancialRecordDetail)
    assert (kept.band_low, kept.band_high) == (30_000, 79_900)
    assert kept.personal_bridge_supported is True

    records = tuple(stored.values())
    # Two figures, two owners, and nothing that adds them: the read side returns each
    # amount separately and has no total to return (#253 §4).
    assert sorted(amount.amount_kind for amount in stated_amounts(records)) == [
        AmountKind.firm,
        AmountKind.personal,
    ]
    assert [record.claim_id for record in qualifiers_for(stored["claim-aum"], records)] == [
        "claim-undisclosed"
    ]
    # The boundary itself, read back out of the store rather than out of memory.
    assert may_be_considered_for_personal_capacity(stored["claim-aum"], others=records) is False
    assert may_be_considered_for_personal_capacity(stored["claim-band"], others=records) is True


def check_education_records_attach_to_one_adult_and_keep_their_basis(
    factory: StoreFactory,
) -> None:
    """Issue #256: whose schooling it is, and where the dates came from, survive both stores.

    Three records off two readings of two sources, and the properties that make the domain
    safe are the ones a store is most likely to flatten:

    * **an education record names its adult.** Education is an individual fact, so a store
      that dropped ``person_id`` would leave a degree belonging to a household — which is
      what an unanchored alumni-list match looks like, and is the thing §3.2 exists to keep
      out of a profile;
    * **stated and estimated stay apart.** The same alumni page is read twice: once as the
      graduation year it states, once as a four-year span projected from it. If a store
      round-tripped ``date_basis`` carelessly the two would come back identical, and
      Ground Rule 4 would be a comment rather than a rail;
    * **no interval reaches the record.** The payload carries years and the record carries
      dates, and the record's own interval stays empty on both sides.
    """
    store = factory()
    store.create_household(
        HH,
        "Conformance Household",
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
    anchor = EducationIdentityAnchor(
        kind=EducationAnchorKind.employer, value="Fernwood Freight Partners"
    )
    stated = education_detail(
        subtype=EducationRecordSubtype.undergraduate_study,
        institution_name="Harvard College",
        degree_or_program="BA, Geology",
        degree_level=DegreeLevel.bachelor,
        attendance_start_year=2000,
        attendance_end_year=2004,
        graduation_year=2004,
        source_kind=EducationSourceKind.firm_or_company_bio,
        identity_anchor=anchor,
    )
    graduation_only = education_detail(
        subtype=EducationRecordSubtype.graduate_study,
        institution_name="Harvard Business School",
        degree_or_program="MBA",
        degree_level=DegreeLevel.master,
        graduation_year=2010,
        source_kind=EducationSourceKind.university_or_alumni_publication,
        identity_anchor=anchor,
    )
    projected = education_detail(
        subtype=EducationRecordSubtype.graduate_study,
        institution_name="Harvard Business School",
        degree_or_program="MBA",
        degree_level=DegreeLevel.master,
        attendance_start_year=2008,
        attendance_end_year=2010,
        graduation_year=2010,
        date_basis=EducationDateBasis.estimated,
        source_kind=EducationSourceKind.university_or_alumni_publication,
        identity_anchor=anchor,
    )
    education_kwargs = {
        "category": ClaimCategory.education,
        "candidate_slot": None,
        "attachment_reason": "category_has_no_canonical_slot",
        "person_id": PersonId("bob"),
    }
    written = {
        "claim-degree": _record(
            HH,
            "claim-degree",
            claim="The firm's team page says he studied geology at Harvard College.",
            detail=stated,
            **education_kwargs,
        ),
        "claim-mba": _record(
            HH,
            "claim-mba",
            claim="The alumni magazine reports he took an MBA in 2010.",
            detail=graduation_only,
            **education_kwargs,
        ),
        "claim-mba-projected": _record(
            HH,
            "claim-mba-projected",
            claim="The alumni magazine reports he took an MBA in 2010; the span is projected.",
            detail=projected,
            **education_kwargs,
        ),
    }
    for record in written.values():
        store.append_evidence_record(record)  # type: ignore[attr-defined]

    stored = {record.claim_id: record for record in store.evidence_records_for(HH)}  # type: ignore[attr-defined]
    for claim_id, record in written.items():
        assert stored[claim_id] == record, f"{claim_id} did not round-trip unchanged"
        assert stored[claim_id].person_id == PersonId("bob")
        assert stored[claim_id].effective_from is None
        assert stored[claim_id].effective_to is None
        assert stored[claim_id].candidate_slot is None

    assert stored["claim-mba"].detail == graduation_only
    assert stored["claim-mba-projected"].detail == projected
    assert attendance_phrase(stored["claim-mba"].detail) == "graduated 2010"  # type: ignore[arg-type]
    assert attendance_phrase(stored["claim-mba-projected"].detail).startswith("estimated ")  # type: ignore[arg-type,union-attr]

    records = tuple(stored.values())
    assert len(education_records(records)) == 3
    assert [record.claim_id for record in records_for_profile(records, PersonId("bob"))] == [
        "claim-degree",
        "claim-mba",
        "claim-mba-projected",
    ]
    assert records_for_profile(records, PersonId("alice")) == ()
    assert household_attached(records) == ()
    # Two records about one school are one school, and the projection returns keys rather
    # than a number: a count is one step from a feature (#256 Ground Rule 8).
    assert institutions(records) == ("harvard-college", "harvard-business-school")


def check_evidence_record_ordering_is_deterministic(factory: StoreFactory) -> None:
    """Two records recorded in the same instant still read back in one stable order."""
    store, household = _seeded(factory)
    stamp = datetime(2026, 3, 4, 9, tzinfo=UTC)
    for claim_id in ("claim-b", "claim-a", "claim-c"):
        store.append_evidence_record(_record(household, claim_id, recorded_at=stamp))  # type: ignore[attr-defined]
    first = [record.record_id for record in store.evidence_records_for(household)]  # type: ignore[attr-defined]
    second = [record.record_id for record in store.evidence_records_for(household)]  # type: ignore[attr-defined]
    assert first == second == sorted(first)


#: Named individually so a divergence between the two stores shows up as a named failure.
EVIDENCE_RECORD_CHECKS: tuple[Callable[[StoreFactory], None], ...] = (
    check_evidence_records_repeat_under_one_category,
    check_evidence_records_filter_by_category,
    check_evidence_append_is_idempotent_and_append_only,
    check_evidence_records_never_resolve_a_slot,
    check_contradicted_evidence_stays_visible_and_negative,
    check_evidence_records_round_trip_every_field,
    check_role_records_attach_to_one_profile_and_round_trip,
    check_regional_records_keep_their_region_and_holders,
    check_financial_records_keep_whose_amount_it_is,
    check_education_records_attach_to_one_adult_and_keep_their_basis,
    check_evidence_record_ordering_is_deterministic,
)


__all__ = [
    "EVIDENCE_RECORD_CHECKS",
    "check_contradicted_evidence_stays_visible_and_negative",
    "check_evidence_append_is_idempotent_and_append_only",
    "check_evidence_record_ordering_is_deterministic",
    "check_evidence_records_filter_by_category",
    "check_evidence_records_never_resolve_a_slot",
    "check_evidence_records_repeat_under_one_category",
    "check_education_records_attach_to_one_adult_and_keep_their_basis",
    "check_evidence_records_round_trip_every_field",
    "check_financial_records_keep_whose_amount_it_is",
    "check_regional_records_keep_their_region_and_holders",
    "check_role_records_attach_to_one_profile_and_round_trip",
]
