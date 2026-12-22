"""Issue #321 — the producer that makes the #256 coverage report measure the web.

#256 shipped four layers and built three of them. The prompt asks for education, the schema
accepts the category, the baseline gives the store an `institution_key` — and no
producer ever wrote an :class:`~mip_contracts.education.EducationRecordDetail`, so
``education_details()`` filtered every profile to empty and the §5.2 report could only ever
read *0 found of N*, structurally, whatever the public web published. That number would have
rendered identically to a finding about the web while being a finding about our own
extractor, and #261's go/no-go would have read it as a coverage rate.

The tests here are organised around the three things that has to become true, and each one
is asserted as a *reachable* path rather than as a capability:

1. a research pass that finds a subject's schooling produces a stored record **carrying the
   payload**, attached to the profiled adult whose schooling it is;
2. a pass whose anchor belongs to somebody else produces a durable, countable **refusal**
   rather than silence — because a zero meaning "we never captured it" must not print in
   the same cell as a zero meaning "no refusals occurred"; and
3. everything a producer did *not* say stays unsaid: no institution is parsed out of claim
   text, no interval is manufactured, and a payload the #256 contract refuses is surfaced
   rather than repaired.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from mip_contracts.domain import Person
from mip_contracts.education import (
    DegreeLevel,
    EducationAnchorKind,
    EducationDateBasis,
    EducationIdentityAnchor,
    EducationRecordDetail,
    EducationRecordSubtype,
    EducationSourceKind,
)
from mip_contracts.education_projection import (
    EducationOutcome,
    ProfileEducationOutcome,
    education_details,
    execution_route_of,
)
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    FootprintVerdict,
    IdentityStatus,
    PersonKind,
    ResearchClaimState,
    RunOutcome,
)
from mip_contracts.evidence import EvidenceScoringEligibility, EvidenceSubjectAttribution
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.research import ResearchClaim, ResearchEducation, ResearchRunRecord
from mip_contracts.testing.memory_store import InMemoryStore
from mip_research.mapper import (
    EDUCATION_PAYLOAD_NOT_CONSTRUCTIBLE,
    QUARANTINE_REASONS,
    apply_plan_to_claims,
    plan_mapping,
    plan_profile_mapping,
    profile_anchor_values,
)
from mip_research.routing import mvp_research_config

HH = HouseholdId("hh-education-321")
NOW = datetime(2026, 8, 16, 12, tzinfo=UTC)
CONFIG = mvp_research_config()

#: The run's own identity anchors, in the shape `12` §2 rule 3 requires — the evidence, and
#: the person named as the sources write them, never the bare label.
DUNCAN_ANCHORS = [
    "name+employer (Duncan Rutledge / Halyard Robotics co-founder)",
    "name+geography (Duncan Rutledge / Brackett, New York)",
]
RENATA_ANCHORS = [
    "name+employer (Renata Rutledge / Tamarack Capital founding partner)",
    "name+geography (Renata Rutledge / Brackett, New York)",
]


def _profile(person_id: str, display_name: str) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person_id}"),
        household_id=HH,
        person_id=PersonId(person_id),
        display_name=display_name,
        instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
        instantiation_source_ref=f"patron_crm:{person_id}",
        instantiated_at=NOW,
    )


def _education(**overrides: object) -> ResearchEducation:
    """A well-formed payload anchored to Duncan through his employer."""
    fields: dict[str, object] = {
        "subtype": EducationRecordSubtype.undergraduate_study,
        "institution_name": "Harvard College",
        "identity_anchor": EducationIdentityAnchor(
            kind=EducationAnchorKind.employer,
            value="the Halyard Robotics leadership bio carrying this degree names Duncan Rutledge",
        ),
        "degree_or_program": "BA, Geology",
        "degree_level": DegreeLevel.bachelor,
        "graduation_year": 1998,
        "source_kind": EducationSourceKind.firm_or_company_bio,
    }
    fields.update(overrides)
    return ResearchEducation(**fields)  # type: ignore[arg-type]


def _claim(
    run_id: RunId,
    claim_id: str,
    *,
    education: ResearchEducation | None = None,
    category: ClaimCategory = ClaimCategory.education,
) -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId(claim_id),
        run_id=run_id,
        category=category,
        state=ResearchClaimState.CONFIRMED,
        claim=(
            "The Halyard Robotics leadership page says Duncan Rutledge holds a BA in "
            "geology from Harvard College."
        ),
        source_url="https://halyardrobotics.example.org/leadership/duncan-rutledge",
        source_date=date(2026, 2, 1),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        anchors=["name+employer"],
        education=education,
    )


def _run(
    profile: PersonProfile,
    claims: list[ResearchClaim],
    *,
    anchors: list[str],
    prompt_version: str = "12-v2.4",
) -> ResearchRunRecord:
    return ResearchRunRecord(
        run_id=RunId(f"run-{profile.person_id}"),
        household_id=HH,
        profile_id=profile.profile_id,
        person_id=profile.person_id,
        call_site=CallSite.R2,
        prompt_version=prompt_version,
        identity_status=IdentityStatus.CONFIRMED,
        identity_anchors_used=list(anchors),
        outcome=RunOutcome.completed,
        claims=claims,
        claims_returned=len(claims),
        cache_key=f"{profile.profile_id}|r2",
    )


@pytest.fixture
def household() -> tuple[InMemoryStore, PersonProfile, PersonProfile]:
    store = InMemoryStore()
    store.create_household(
        HH,
        "Duncan Rutledge / Renata Rutledge household",
        people=[
            Person(
                person_id=PersonId("duncan"),
                household_id=HH,
                full_name="Duncan Rutledge",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=PersonId("renata"),
                household_id=HH,
                full_name="Renata Rutledge",
                kind=PersonKind.household_member,
            ),
        ],
    )
    return (
        store,
        store.instantiate_profile(_profile("duncan", "Duncan Rutledge")),
        store.instantiate_profile(_profile("renata", "Renata Rutledge")),
    )


def _map(store: InMemoryStore, profile: PersonProfile, run: ResearchRunRecord) -> ResearchRunRecord:
    plan = plan_profile_mapping(
        run,
        profile=profile,
        profile_slots=store.slots_for_profile(HH, profile.person_id),
        snapshot=store.snapshot(HH),
        facts=store.facts_for(HH),
        config=CONFIG,
    )
    plan.commit(store)
    stamped = run.model_copy(update={"claims": apply_plan_to_claims(run, plan)})
    # Persisted the way the service persists it, because #320's producer attributes a
    # household-attached refusal to a profile through the run that produced it — an
    # assertion that only means anything against a stored run.
    store.persist(stamped)
    return stamped


# --- 1. the payload actually lands -------------------------------------------------------


def test_a_research_pass_that_finds_schooling_stores_a_record_carrying_the_payload(
    household,
) -> None:
    """#321's acceptance criterion, first half — and the whole reason #308 could not run.

    Before this, the same claim produced a record whose ``detail`` was ``None``, so
    ``education_details()`` skipped it and the profile resolved ``not_found``. The assertion
    that matters is the last one: the coverage report's own reader now sees ``found``.
    """
    store, duncan, _renata = household

    _map(
        store,
        duncan,
        _run(
            duncan,
            [_claim(RunId("run-duncan"), "duncan-harvard", education=_education())],
            anchors=DUNCAN_ANCHORS,
        ),
    )

    (record,) = store.evidence_records_for(HH, category=ClaimCategory.education)
    assert isinstance(record.detail, EducationRecordDetail)
    assert record.detail.institution_name == "Harvard College"
    # Derived, never supplied: a hand-set key is how Harvard College becomes Harvard
    # University.
    assert record.detail.institution_key == "harvard-college"
    assert record.detail.degree_level is DegreeLevel.bachelor
    assert record.person_id == duncan.person_id
    assert record.subject_attribution is EvidenceSubjectAttribution.primary_person
    assert record.attachment_reason == "category_has_no_canonical_slot"
    # Nothing about education reaches a score. #259 is still the only gate (ADR-0022 §7).
    assert record.scoring_eligibility is EvidenceScoringEligibility.non_scoring
    assert record.candidate_slot is None

    assert education_details((record,)) == (record.detail,)
    outcome = ProfileEducationOutcome(
        household_id=HH,
        person_id=duncan.person_id,
        footprint=FootprintVerdict.substantial,
        execution_route=execution_route_of("local", "medium"),
        search_backend="unknown",
        records=(record,),
    )
    assert outcome.outcome is EducationOutcome.found


def test_the_record_states_no_effective_interval_and_the_years_stay_in_the_payload(
    household,
) -> None:
    """Ground Rule 4, end to end rather than at the contract alone.

    The payload carries years and the record carries dates. A producer that stated a
    graduation year must not cause an ``effective_from`` to appear, because a day no source
    gave reads as the source's words rather than as a reader's rounding.
    """
    store, duncan, _renata = household

    _map(
        store,
        duncan,
        _run(
            duncan,
            [_claim(RunId("run-duncan"), "duncan-harvard", education=_education())],
            anchors=DUNCAN_ANCHORS,
        ),
    )

    (record,) = store.evidence_records_for(HH, category=ClaimCategory.education)
    assert record.effective_from is None
    assert record.effective_to is None
    assert isinstance(record.detail, EducationRecordDetail)
    assert record.detail.graduation_year == 1998
    # A stated graduation year is stated. Nothing projected an attendance span from it, and
    # there is no function in the system that would.
    assert record.detail.attendance_start_year is None
    assert record.detail.attendance_end_year is None
    assert record.detail.date_basis is EducationDateBasis.stated


# --- 2. the refusal is durable and countable ---------------------------------------------


def test_an_anchor_belonging_to_the_other_profiled_adult_is_a_refusal_not_a_not_found(
    household,
) -> None:
    """§3.2's mapper half, with a producer at last (#320's "hard one", #321's second half).

    A firm bio that ties a degree to Tamarack Capital anchors Renata's profile and says
    nothing whatever about Duncan's. Before this the judgment was never *made* — not merely
    unpersisted — so ``identity_refusals`` could only ever be zero, and a zero meaning "we
    did not look" would have printed exactly where a zero meaning "no refusals happened"
    prints.
    """
    store, duncan, _renata = household
    renatas_degree = _education(
        institution_name="Bucknell University",
        identity_anchor=EducationIdentityAnchor(
            kind=EducationAnchorKind.employer,
            value="the Tamarack Capital team page carrying this degree names Renata Rutledge",
        ),
    )

    _map(
        store,
        duncan,
        _run(
            duncan,
            [_claim(RunId("run-duncan"), "duncan-sees-renata", education=renatas_degree)],
            anchors=DUNCAN_ANCHORS,
        ),
    )

    (record,) = store.evidence_records_for(HH, category=ClaimCategory.education)
    assert record.attachment_reason == "education_identity_not_anchored_to_profile"
    # Retained, never discarded: real sourced evidence about somebody this household holds.
    assert record.claim
    assert record.source_url
    # And never silently accepted onto the profile being mapped.
    assert record.detail is None
    assert record.person_id is None
    assert record.subject_attribution is EvidenceSubjectAttribution.other

    # The refusal is attributable to the profile that refused it without a new column: the
    # record names the run, and a profile pass's run names the profile.
    assert record.run_id == RunId("run-duncan")
    run = store.get_run(record.run_id)
    assert run is not None and run.person_id == duncan.person_id

    outcome = ProfileEducationOutcome(
        household_id=HH,
        person_id=duncan.person_id,
        footprint=FootprintVerdict.substantial,
        execution_route=execution_route_of("local", "medium"),
        search_backend="unknown",
        identity_refusals=1,
    )
    assert outcome.outcome is EducationOutcome.refused_identity_not_anchored
    assert outcome.outcome is not EducationOutcome.not_found


def test_the_same_degree_lands_on_the_profile_whose_anchor_actually_names_it(
    household,
) -> None:
    """The refusal is a split, not a loss: Renata's degree attaches to Renata's own profile.

    This is the pair that makes the previous test a *rail* rather than a rejection rate. If
    the anchoring test refused everything, coverage would read zero for a different reason
    and nobody would see the difference in the report.
    """
    store, _duncan, renata = household
    renatas_degree = _education(
        institution_name="Bucknell University",
        identity_anchor=EducationIdentityAnchor(
            kind=EducationAnchorKind.employer,
            value="the Tamarack Capital team page carrying this degree names Renata Rutledge",
        ),
    )

    _map(
        store,
        renata,
        _run(
            renata,
            [_claim(RunId("run-renata"), "renata-bucknell", education=renatas_degree)],
            anchors=RENATA_ANCHORS,
        ),
    )

    (record,) = store.evidence_records_for(HH, category=ClaimCategory.education)
    assert isinstance(record.detail, EducationRecordDetail)
    assert record.detail.institution_key == "bucknell-university"
    assert record.person_id == renata.person_id


def test_a_spouse_anchor_anchors_the_subject_because_that_is_what_a_spouse_anchor_is(
    household,
) -> None:
    """``EducationAnchorKind.spouse`` is a legitimate anchor and must not be refused.

    "The Brackett Mountain profile of Duncan Rutledge, husband of Renata Rutledge, says he studied
    at Harvard" ties the schooling to *Duncan* through his spouse. Refusing it would make the
    anchoring rule reject the second of the seven kinds the vocabulary offers, and coverage
    would understate in exactly the direction #261's gate must not be misled in.
    """
    store, duncan, _renata = household
    via_spouse = _education(
        identity_anchor=EducationIdentityAnchor(
            kind=EducationAnchorKind.spouse,
            value="the profile names Duncan Rutledge, husband of Renata Rutledge",
        ),
    )

    _map(
        store,
        duncan,
        _run(
            duncan,
            [_claim(RunId("run-duncan"), "duncan-via-spouse", education=via_spouse)],
            anchors=DUNCAN_ANCHORS,
        ),
    )

    (record,) = store.evidence_records_for(HH, category=ClaimCategory.education)
    assert isinstance(record.detail, EducationRecordDetail)
    assert record.person_id == duncan.person_id


# --- 3. nothing the producer did not say ------------------------------------------------


def test_a_claim_with_no_education_object_maps_exactly_as_it_did_before(household) -> None:
    """Every run cached under `12-v2.3` and earlier maps byte-for-byte (#321).

    The prompt bump is forward-only and a remap of an older run must not start inventing a
    payload the producer never returned. What lands is what always landed: the
    category-level record with its source, its attribution and its attachment reason.
    """
    store, duncan, _renata = household

    _map(
        store,
        duncan,
        _run(
            duncan,
            [_claim(RunId("run-duncan"), "duncan-untyped")],
            anchors=DUNCAN_ANCHORS,
            prompt_version="12-v2.3",
        ),
    )

    (record,) = store.evidence_records_for(HH, category=ClaimCategory.education)
    assert record.detail is None
    assert record.attachment_reason == "category_has_no_canonical_slot"
    # Not a refusal. Nothing was refused, because nothing was typed — and counting it as one
    # would put "we never captured it" in the refusal column, which is the exact conflation
    # this issue exists to remove.
    assert record.attachment_reason != "education_identity_not_anchored_to_profile"


def test_a_household_scoped_pass_types_no_schooling_and_records_no_refusal(household) -> None:
    """No profile means no anchor set, so §3.2 has nothing to test against.

    An education payload names the profiled adult whose schooling it is (#256 §2.3), and a
    household pass has no such adult. It writes the record it always wrote. Deliberately
    **not** a refusal: an absence of measurement counted as a refusal would overstate how
    often the anchoring rule is doing work, which is the number §5.2 exists to expose.
    """
    store, _duncan, _renata = household
    run = ResearchRunRecord(
        run_id=RunId("run-household"),
        household_id=HH,
        call_site=CallSite.R2,
        prompt_version="12-v2.4",
        identity_status=IdentityStatus.CONFIRMED,
        identity_anchors_used=DUNCAN_ANCHORS,
        outcome=RunOutcome.completed,
        claims=[_claim(RunId("run-household"), "hh-harvard", education=_education())],
        claims_returned=1,
        cache_key="hh|r2",
    )

    plan = plan_mapping(run, snapshot=store.snapshot(HH), facts=store.facts_for(HH), config=CONFIG)
    plan.commit(store)

    (record,) = store.evidence_records_for(HH, category=ClaimCategory.education)
    assert record.detail is None
    assert record.person_id is None
    assert record.attachment_reason == "category_has_no_canonical_slot"


def test_a_payload_the_contract_refuses_is_quarantined_rather_than_repaired(
    household,
) -> None:
    """An honorary degree recorded at a studied level is a producer error, not a fact.

    The mapper does not correct it — correcting a payload here would make this module the
    author of a statement about somebody's schooling, exactly as ``named_slot_rejects_
    category`` refuses to correct a mislabelled slot to a sibling. The reason is countable,
    which keeps a typing failure distinguishable from a subject the web never wrote about.
    """
    store, duncan, _renata = household
    contradictory = _education(
        subtype=EducationRecordSubtype.honorary_degree,
        degree_level=DegreeLevel.doctorate,
    )

    run = _run(
        duncan,
        [_claim(RunId("run-duncan"), "duncan-honorary", education=contradictory)],
        anchors=DUNCAN_ANCHORS,
    )
    plan = plan_profile_mapping(
        run,
        profile=duncan,
        profile_slots=store.slots_for_profile(HH, duncan.person_id),
        snapshot=store.snapshot(HH),
        facts=store.facts_for(HH),
        config=CONFIG,
    )

    assert plan.quarantined == [(ClaimId("duncan-honorary"), EDUCATION_PAYLOAD_NOT_CONSTRUCTIBLE)]
    assert plan.attached_evidence == []
    assert EDUCATION_PAYLOAD_NOT_CONSTRUCTIBLE in QUARANTINE_REASONS


def test_the_mapper_parses_nothing_out_of_the_claim_sentence(household) -> None:
    """The institution comes from the producer's object or from nowhere at all.

    A claim whose text names Harvard and whose payload names Bucknell stores Bucknell.
    That looks perverse and is the point: the moment the mapper prefers the sentence it has
    become a producer of education facts by regex, which is the manufactured statement #256
    exists to refuse.
    """
    store, duncan, _renata = household
    disagreeing = _education(
        institution_name="Bucknell University",
        identity_anchor=EducationIdentityAnchor(
            kind=EducationAnchorKind.employer,
            value="the Halyard Robotics leadership bio carrying this degree names Duncan Rutledge",
        ),
    )

    _map(
        store,
        duncan,
        _run(
            duncan,
            [_claim(RunId("run-duncan"), "duncan-mismatch", education=disagreeing)],
            anchors=DUNCAN_ANCHORS,
        ),
    )

    (record,) = store.evidence_records_for(HH, category=ClaimCategory.education)
    assert isinstance(record.detail, EducationRecordDetail)
    assert record.detail.institution_name == "Bucknell University"
    assert "Harvard College" in record.claim


# --- the anchor set itself ---------------------------------------------------------------


def test_the_profile_anchor_set_is_the_run_and_the_profile_and_never_the_claim(
    household,
) -> None:
    """A claim may not vouch for itself (#321).

    ``profile_anchor_values`` is what ``profile_attachment_refusal`` compares against, and
    including ``claim.anchors`` would make the anchoring test pass for every claim that
    asserted it had passed — the whole of what §3.2 exists to prevent.
    """
    _store, duncan, _renata = household
    claim = _claim(RunId("run-duncan"), "duncan-harvard", education=_education())
    run = _run(duncan, [claim], anchors=DUNCAN_ANCHORS)

    values = profile_anchor_values(run, duncan)

    assert values == ("Duncan Rutledge", *DUNCAN_ANCHORS)
    assert "name+employer" not in values
    for anchor in claim.anchors:
        assert anchor not in values
