"""The claim→slot mapper — the quarantine rule and corroboration counting (F3.17, Tech §2)."""

from __future__ import annotations

from datetime import date

import pytest
from research_doubles import serving

from mip_contracts.domain import Person
from mip_contracts.enums import (
    NON_SLOT_CLAIM_CATEGORIES,
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    PersonKind,
    ResearchClaimState,
    ResolvedBy,
    RunOutcome,
    SlotState,
    TaskKind,
)
from mip_contracts.evidence import (
    EvidenceScoringEligibility,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
)
from mip_contracts.ids import ClaimId, PersonId, RunId
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing import GOLDEN_MANUAL_SEED, GOLDEN_RESEARCH_RUNS
from mip_contracts.testing.golden import HH_JORDAN
from mip_research import (
    F3_17_CONDITIONS,
    QUARANTINE_REASONS,
    ResearchPass,
    build_seed,
    candidate_slots,
    mvp_research_config,
    plan_mapping,
)
from mip_research.mapper import (
    RELATIVE_NOT_SUBJECT,
    _joint_actor_identifies_subject,
    apply_plan_to_claims,
    check_category_maps_to_slot,
    check_date_present_or_undated,
    check_domain_not_blocklisted,
    check_identity_confirmed,
    check_named_slot_semantics,
    check_non_slot_category_names_no_slot,
    check_source_url_present,
    subject_and_relative_names,
)

CONFIG = mvp_research_config()
SEED = build_seed(GOLDEN_MANUAL_SEED)


def _claim(**overrides) -> ResearchClaim:
    fields = {
        "claim_id": ClaimId("claim-1"),
        "run_id": RunId("run-1"),
        "category": ClaimCategory.capacity,
        "state": ResearchClaimState.CONFIRMED,
        "claim": "Sold a payments company for a reported $180M.",
        "source_url": "https://www.sec.gov/Archives/edgar/data/1",
        "source_date": date(2024, 2, 20),
        "date_status": DateStatus.dated,
        "confidence": ClaimConfidence.high,
        # Producers name the slot from prompt 12-v1.1 onward; the default matches the
        # default category so a fixture that overrides one usually overrides both.
        "slot": "capacity_band",
    }
    fields.update(overrides)
    return ResearchClaim(**fields)


def _run(claims: list[ResearchClaim], **overrides) -> ResearchRunRecord:
    fields = {
        "run_id": RunId("run-1"),
        "household_id": HH_JORDAN,
        "call_site": CallSite.R2,
        "prompt_version": "12-v1",
        "identity_status": IdentityStatus.CONFIRMED,
        "outcome": RunOutcome.completed,
        "cache_key": "mapper-test",
        "claims": claims,
        "claims_returned": len(claims),
    }
    fields.update(overrides)
    return ResearchRunRecord(**fields)


def _plan(store, run):
    return plan_mapping(
        run, snapshot=store.snapshot(HH_JORDAN), facts=store.facts_for(HH_JORDAN), config=CONFIG
    )


# --- the five conditions -----------------------------------------------------------------


def test_f3_17_names_exactly_four_conditions() -> None:
    assert len(F3_17_CONDITIONS) == 4


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ("identity CONFIRMED", "identity_not_confirmed"),
        ("source URL present", "claim_missing_source_url"),
        ("category maps to a defined slot", "category_maps_to_no_slot"),
        ("date present or explicitly undated", "claim_missing_date_field"),
    ],
)
def test_each_of_the_four_conditions_quarantines_with_its_own_reason(
    store, condition: str, expected: str
) -> None:
    """A claim failing any one test stays narrative and never moves a score."""
    assert condition in F3_17_CONDITIONS
    assert expected in QUARANTINE_REASONS

    if condition == "identity CONFIRMED":
        run = _run(
            [_claim()],
            identity_status=IdentityStatus.AMBIGUOUS,
            ambiguous_candidates=["A", "B"],
        )
    elif condition == "source URL present":
        run = _run([_claim(source_url="")])
    elif condition == "category maps to a defined slot":
        run = _run([_claim(category=ClaimCategory.capacity)])
    else:
        run = _run([_claim(quarantine_reason="claim_missing_date_field")])

    config = CONFIG
    if condition == "category maps to a defined slot":
        # An inventory in which no slot accepts this category is a config edit, not code.
        config = CONFIG.model_copy(
            update={
                "slot_inventory": [
                    spec
                    for spec in DEFAULT_SLOT_INVENTORY
                    if ClaimCategory.capacity not in spec.research_categories
                ]
            }
        )

    plan = plan_mapping(
        run,
        snapshot=store.snapshot(HH_JORDAN),
        facts=store.facts_for(HH_JORDAN),
        config=config,
    )
    assert plan.operations == []
    assert [reason for _, reason in plan.quarantined] == [expected]


def test_the_conditions_are_individually_callable_pure_functions() -> None:
    """The mapper, the tests and (later) the bench read the same four rules."""
    claim = _claim()
    assert check_identity_confirmed(_run([claim])) is None
    assert check_source_url_present(claim) is None
    assert check_category_maps_to_slot(claim, DEFAULT_SLOT_INVENTORY) is None
    assert check_domain_not_blocklisted(claim, CONFIG.compliance.no_scrape_blocklist) is None
    assert check_date_present_or_undated(claim) is None


def test_a_refused_run_is_rejected_on_outcome_before_identity_is_ever_read() -> None:
    run = _run([], identity_status=IdentityStatus.NOT_FOUND, outcome=RunOutcome.refused)
    assert check_identity_confirmed(run) == "run_outcome_not_evidential"


# --- routing a claim to a slot -----------------------------------------------------------


def test_a_category_routes_to_its_most_specific_slot_first() -> None:
    career = [
        spec.slot_name for spec in candidate_slots(ClaimCategory.career, DEFAULT_SLOT_INVENTORY)
    ]
    assert career[0] == "exec_or_founder_role", "the slot that accepts only career wins"
    assert "liquidity_event" in career


def test_two_claims_in_one_category_take_the_two_slots_they_name(store) -> None:
    """Two capacity claims about genuinely different things still resolve two slots — but
    because the producer said which, not because the mapper found two empty bins."""
    run = _run(
        [
            _claim(
                claim_id=ClaimId("c1"),
                claim="Company acquired for a reported $180M.",
                slot="capacity_band",
            ),
            _claim(
                claim_id=ClaimId("c2"),
                claim="Gave $10,000 to a federal committee in 2022.",
                slot="philanthropic_capacity",
            ),
        ]
    )
    plan = _plan(store, run)

    assert sorted(plan.slots_resolved) == ["capacity_band", "philanthropic_capacity"]


def test_a_claim_that_names_no_slot_in_an_ambiguous_category_stays_narrative(store) -> None:
    """The F3.17 defect this mapper was rewritten to remove.

    ``life_stage`` accepts three slots. The old mapper took whichever was empty, so a claim
    that Phil had taken up beekeeping resolved ``household_has_children`` — a true, sourced
    claim asserting a proposition about a family that nothing supported. Quarantine is the
    right answer: the dossier may still quote the claim, with attribution.
    """
    run = _run([_claim(category=ClaimCategory.life_stage, slot=None)])
    plan = _plan(store, run)

    assert plan.operations == []
    assert [reason for _, reason in plan.quarantined] == ["category_ambiguous_without_slot"]


def test_a_claim_naming_a_slot_that_rejects_its_category_is_not_corrected(store) -> None:
    """A producer that mislabelled its slot has told us nothing reliable about which
    proposition it found, so the mapper does not quietly move the claim to a sibling."""
    run = _run([_claim(category=ClaimCategory.capacity, slot="public_profile_prominence")])
    plan = _plan(store, run)

    assert plan.operations == []
    assert [reason for _, reason in plan.quarantined] == ["named_slot_rejects_category"]


def test_a_claim_naming_a_slot_that_does_not_exist_stays_narrative(store) -> None:
    """Slots are config. A producer may name one, never invent one."""
    run = _run([_claim(slot="net_worth_estimate")])
    plan = _plan(store, run)

    assert [reason for _, reason in plan.quarantined] == ["named_slot_not_in_inventory"]


def test_an_unambiguous_category_still_maps_without_a_named_slot(store) -> None:
    """Runs cached under prompt 12-v1 carry no slot. Where the inventory leaves exactly one
    candidate there is no choice to make, so those claims still resolve — which is what
    keeps an older cached run partially useful instead of wholly inert."""
    run = _run([_claim(category=ClaimCategory.affiliation, slot=None)])
    plan = _plan(store, run)

    assert plan.slots_resolved == ["club_or_membership_affiliation"]


def test_a_contradicted_claim_resolves_its_slot_contradicted(store) -> None:
    run = _run([_claim(state=ResearchClaimState.CONTRADICTED)])
    plan = _plan(store, run)

    resolves = [op for op in plan.operations if hasattr(op, "state")]
    assert [op.state for op in resolves] == [SlotState.CONTRADICTED]


def test_a_claim_whose_slots_are_all_taken_is_retained_as_evidence(store) -> None:
    """The mapper still never overwrites a resolved slot — and no longer discards the claim.

    This is the ADR-0021 behaviour change (#250). The rail it protects is unchanged and
    asserted below: no fact is written and no slot moves, so the standing judgment is
    exactly where it was. What changed is the disposition of the evidence — 47 of the 101
    Issue #239 unmapped claims arrived here, 44 of them CONFIRMED, and quarantining them
    made "unmapped" look like "unsupported".
    """
    store.resolve(
        HH_JORDAN,
        "club_or_membership_affiliation",
        SlotState.CONTRADICTED,
        None,
        ResolvedBy.deterministic,
    )
    run = _run([_claim(category=ClaimCategory.affiliation, slot="club_or_membership_affiliation")])

    plan = _plan(store, run)

    assert [type(op).__name__ for op in plan.operations] == ["AttachEvidence"]
    assert plan.slots_resolved == [], "retaining evidence must not resolve anything"
    assert plan.quarantined == []
    assert plan.mapped_claims == []
    assert plan.report().claims_mapped == 0, (
        "a retained claim is not a mapped claim; folding the two together would read a "
        "retention improvement as a mapping improvement"
    )

    record = plan.operations[0].record
    assert record.candidate_slot == "club_or_membership_affiliation"
    assert record.attachment_reason == "no_open_slot_for_category"
    assert record.scoring_eligibility is EvidenceScoringEligibility.non_scoring
    assert record.subject_attribution is EvidenceSubjectAttribution.other, (
        "the mapper has a category and a sentence; deciding a claim is about the subject "
        "rather than his firm or his spouse is #252-#254's work"
    )
    assert record.temporal_status is not EvidenceTemporalStatus.current

    (claim,) = apply_plan_to_claims(run, plan)
    assert claim.evidence_record_id == record.record_id
    assert claim.mapped_slot is None
    assert claim.quarantine_reason is None
    assert store.snapshot(HH_JORDAN).slot("club_or_membership_affiliation").state is (
        SlotState.CONTRADICTED
    )


def test_committing_a_retained_claim_writes_a_record_and_no_fact(store) -> None:
    """End to end through the store: the record lands, the slot and facts do not move."""
    store.resolve(
        HH_JORDAN,
        "club_or_membership_affiliation",
        SlotState.CONTRADICTED,
        None,
        ResolvedBy.deterministic,
    )
    facts_before = len(store.facts_for(HH_JORDAN))
    run = _run([_claim(category=ClaimCategory.affiliation, slot="club_or_membership_affiliation")])

    report = _plan(store, run).commit(store)

    (record,) = store.evidence_records_for(HH_JORDAN, category=ClaimCategory.affiliation)
    assert report.evidence_attached == [(ClaimId("claim-1"), record.record_id)]
    assert report.claims_mapped == 0
    assert report.slots_resolved == []
    assert len(store.facts_for(HH_JORDAN)) == facts_before, (
        "retaining evidence must not append a fact; a fact is what resolves a slot"
    )
    assert store.snapshot(HH_JORDAN).slot("club_or_membership_affiliation").state is (
        SlotState.CONTRADICTED
    )
    assert record.recorded_at is not None, "the store stamps the append"


def test_a_claim_that_names_no_slot_in_an_ambiguous_category_is_still_quarantined(store) -> None:
    """The retention path is narrow on purpose (ADR-0021).

    ``category_ambiguous_without_slot`` is a different defect: the producer did not say
    which proposition it found, so there is nothing to retain *about*. Routing it into
    evidence would preserve the F3.17 guess the slot field exists to remove.
    """
    run = _run([_claim(category=ClaimCategory.life_stage, slot=None)])

    plan = _plan(store, run)

    assert plan.operations == []
    assert [reason for _, reason in plan.quarantined] == ["category_ambiguous_without_slot"]


# --- corroboration ------------------------------------------------------------------------


def test_corroboration_is_counted_not_merged(store, gates) -> None:
    """Two runs landing the same claim from the same URL increment a counter on one fact
    rather than creating two (Tech §2) — the cheapest confidence signal the pass produces."""
    first = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=serving("confirmed_substantial"),
        gates=gates,
        config=CONFIG,
    )
    first.research(SEED, CallSite.R2, "2026-H2")
    facts_after_first = store.facts_for(HH_JORDAN)

    second = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=serving("confirmed_substantial"),
        gates=gates,
        config=CONFIG,
    )
    second_run = second.research(SEED, CallSite.R2, "2027-H1")

    facts_after_second = store.facts_for(HH_JORDAN)
    assert len(facts_after_second) == len(facts_after_first), "counted, not merged, not doubled"
    assert all(fact.corroborating_runs == 1 for fact in facts_after_second)
    assert second.last_report is not None
    assert second.last_report.claims_mapped == second_run.claims_returned
    assert second.last_report.slots_resolved == [], "corroboration resolves nothing new"


def test_a_three_member_corroborated_claim_lands_fact_corroborating_runs_of_two(
    store, gates
) -> None:
    """A panel's three agreeing members mean two confirmations beyond its first fact."""
    claim = _claim(corroborating_models=3)
    run = _run([claim])
    store.persist(run)

    pass_ = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=serving("confirmed_substantial"),
        gates=gates,
        config=CONFIG,
    )
    pass_.apply_persisted_run(run.run_id)

    (fact,) = [fact for fact in store.facts_for(HH_JORDAN) if fact.body["claim"] == claim.claim]
    assert fact.corroborating_runs == 2
    assert pass_.transactional is True, "the real gate-to-mapper transaction committed the fact"


def test_a_run_never_corroborates_itself(store) -> None:
    """A run agreeing with itself is not evidence of anything."""
    golden = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    plan = _plan(store, _run(list(golden.claims), run_id=golden.run_id))

    assert plan.corroborated == []
    assert len(plan.slots_resolved) == len(golden.claims)


# --- what a quarantined claim keeps --------------------------------------------------------


def test_a_quarantined_claim_is_persisted_with_its_reason_not_dropped(store, gates) -> None:
    """Quarantined claims remain narrative the dossier may quote *with attribution*, and
    they are the reviewer loop's raw material (F3.17, F8.6)."""
    llm = serving("confirmed_substantial")
    llm.responses[TaskKind.research_r2]["claims"][0]["source_url"] = ""

    pass_ = ResearchPass(household=HH_JORDAN, store=store, llm=llm, gates=gates, config=CONFIG)
    run = pass_.research(SEED, CallSite.R2, "2026-H2")

    blocked = run.claims[0]
    assert blocked.quarantine_reason == "claim_missing_source_url"
    assert blocked.claim, "the claim text survives quarantine"
    assert run.claims_mapped == run.claims_returned - 1


def test_the_thornbury_regression_a_succession_claim_never_asserts_a_family(store) -> None:
    """The defect this rewrite exists for, pinned as an invented fixture.

    Phil Thornbury's run produced a true, sourced, gate-passing claim that another executive
    had taken over his role. The producer filed it ``life_stage``; the mapper needed a
    life-stage slot, found ``household_has_children`` first among the three that accept the
    category, and resolved it CONFIRMED. The dossier then rendered a claim about a corporate
    succession under Life-stage, completeness counted a slot that nothing had established,
    and the Tier-A breadth gate — which counts *families* — got a family for free.

    Nothing in the claim's text or category could have told the old mapper it was wrong.
    That is why the producer names the slot now, and why naming none quarantines.
    """
    succession = (
        "Larkmoor Packaging Corp.'s Q3 2024 results state that, effective 9 September 2024, "
        "Peter Example took over the Chief Operating Officer role."
    )
    run = _run([_claim(category=ClaimCategory.life_stage, claim=succession, slot=None)])
    plan = _plan(store, run)

    assert plan.slots_resolved == []
    assert "household_has_children" not in plan.slots_resolved
    assert [reason for _, reason in plan.quarantined] == ["category_ambiguous_without_slot"]


def test_a_producer_that_names_the_children_slot_for_a_career_claim_is_refused(store) -> None:
    """And if a producer names it anyway, the category check catches it: ``career`` is not
    among the categories ``household_has_children`` declares."""
    run = _run([_claim(category=ClaimCategory.career, slot="household_has_children")])
    plan = _plan(store, run)

    assert plan.slots_resolved == []
    assert [reason for _, reason in plan.quarantined] == ["named_slot_rejects_category"]


@pytest.mark.parametrize(
    ("category", "claim", "slot"),
    [
        (
            ClaimCategory.family,
            "The source identifies Nadia Ferrante as Duncan Rutledge's cousin.",
            None,
        ),
        (
            ClaimCategory.life_stage,
            "Duncan Rutledge serves on the board of Children's Lantern Guild.",
            "household_has_children",
        ),
    ],
)
def test_children_slot_label_cannot_substitute_for_a_children_proposition(
    store, category: ClaimCategory, claim: str, slot: str | None
) -> None:
    run = _run(
        [
            _claim(
                category=category,
                claim=claim,
                slot=slot,
            )
        ]
    )

    plan = _plan(store, run)

    assert plan.slots_resolved == []
    assert [reason for _, reason in plan.quarantined] == ["named_slot_semantic_mismatch"]


def test_aggregate_children_proposition_still_maps_to_children_slot(store) -> None:
    run = _run(
        [
            _claim(
                category=ClaimCategory.life_stage,
                claim="The household has two children.",
                slot="household_has_children",
            )
        ]
    )

    assert _plan(store, run).slots_resolved == ["household_has_children"]


def test_subject_lineage_cannot_assert_that_the_subject_household_has_children(store) -> None:
    run = _run(
        [
            _claim(
                category=ClaimCategory.family,
                claim="The release identified Phil as a child of Stanley and Miriam Thornbury.",
                slot="household_has_children",
            )
        ]
    )

    plan = _plan(store, run)

    assert plan.slots_resolved == []
    assert [reason for _, reason in plan.quarantined] == ["named_slot_semantic_mismatch"]


def test_reported_pronoun_lineage_cannot_assert_household_has_children(store) -> None:
    """Wave 3 regression: the example Prentiss phrasing names ancestry, not offspring."""
    run = _run(
        [
            _claim(
                category=ClaimCategory.family,
                claim=(
                    "The village almanac describes her as the daughter of retired "
                    "postmaster Gideon Haldane."
                ),
                slot=None,
            )
        ]
    )

    plan = _plan(store, run)

    assert plan.slots_resolved == []
    assert [reason for _, reason in plan.quarantined] == ["named_slot_semantic_mismatch"]


def test_regional_tie_must_identify_the_household_not_only_third_parties() -> None:
    claim = _claim(
        category=ClaimCategory.regional,
        claim="The town listed Stanley and Miriam Thornbury in an Alderbrook subdivision matter.",
        slot="regional_property_tie",
    )

    assert check_named_slot_semantics(
        claim, subject_names=("Phil Thornbury", "Tess Thornbury")
    ) == ("named_slot_semantic_mismatch")


def test_mapper_projects_candidate_and_spouse_names_into_regional_semantics(store) -> None:
    run = _run(
        [
            _claim(
                category=ClaimCategory.regional,
                claim="The town listed Stanley and Miriam Thornbury in an Alderbrook subdivision matter.",
                slot="regional_property_tie",
            )
        ]
    )
    snapshot = store.snapshot(HH_JORDAN).model_copy(
        update={
            "people": [
                Person(
                    person_id=PersonId("phil"),
                    household_id=HH_JORDAN,
                    full_name="Phil Thornbury",
                    spouse_name="Tess Thornbury",
                    kind=PersonKind.candidate,
                )
            ]
        }
    )

    plan = plan_mapping(run, snapshot=snapshot, facts=store.facts_for(HH_JORDAN), config=CONFIG)

    assert plan.slots_resolved == []
    assert [reason for _, reason in plan.quarantined] == ["named_slot_semantic_mismatch"]


def test_regional_tie_can_name_the_candidate_or_explicit_household() -> None:
    named = _claim(
        category=ClaimCategory.regional,
        claim="The filing lists Phil Thornbury in an Alderbrook subdivision matter.",
        slot="regional_property_tie",
    )
    relational = named.model_copy(
        update={"claim": "The subject's parents appear in an Alderbrook subdivision matter."}
    )

    assert check_named_slot_semantics(named, subject_names=("Phil Thornbury",)) is None
    assert check_named_slot_semantics(relational, subject_names=("Phil Thornbury",)) is None


# --- co-ownership: the subject named *alongside* a spouse (ADR-0021 §7, ADR-0022 §3) -----

OSGOOD = ("Frederick Osgood", "Nell Osgood")

#: The joint-instrument sentences that must now identify the subject. Every one names the
#: subject himself on the instrument; the slot any of them resolves is grounded on his own
#: presence, never on his wife's (ADR-0022 §3).
CO_OWNERSHIP_IDENTIFIES_SUBJECT = [
    # run-d5e43c4b38b9-c1 / -c3, verbatim. The assessment roll writes the
    # surname first, which is why the walk cannot assume given-name-then-surname order.
    (
        "Larkspur County's 2022 tentative assessment roll lists Osgood Frederick and "
        "Osgood Nell as co-owners of a one-family residence in Alderbrook.",
        "regional_property_tie",
        ClaimCategory.regional,
        OSGOOD,
    ),
    (
        "The tentative assessment roll lists Osgood Frederick and Osgood Nell as "
        "co-owners of a separate 6-acre rural-vacant parcel in Alderbrook.",
        "regional_property_tie",
        ClaimCategory.regional,
        OSGOOD,
    ),
    # The shared surname elided onto the second party. Posed against the candidate's name
    # alone, so the spouse's own full name cannot carry the identification instead.
    (
        "The deed records Frederick and Nell Osgood as joint owners of the parcel.",
        "regional_property_tie",
        ClaimCategory.regional,
        ("Frederick Osgood",),
    ),
    # A joint act rather than a joint instrument — still the subject, co-named.
    (
        "The gala programme lists Frederick and Nell Osgood as co-chairs of the benefit.",
        "recent_life_milestone",
        ClaimCategory.life_stage,
        ("Frederick Osgood",),
    ),
    # The relational construction, which carries no cue word of its own, with the elision
    # running the other way.
    (
        "The deed lists Nell Osgood and her husband Frederick as owners of the parcel.",
        "regional_property_tie",
        ClaimCategory.regional,
        ("Frederick Osgood",),
    ),
    # The bounded given-name variant survives inside the span, exactly as outside it.
    (
        "The deed records Philip and Tess Thornbury as joint owners of the parcel.",
        "regional_property_tie",
        ClaimCategory.regional,
        ("Phil Thornbury",),
    ),
]


@pytest.mark.parametrize(("text", "slot", "category", "names"), CO_OWNERSHIP_IDENTIFIES_SUBJECT)
def test_co_ownership_naming_the_subject_and_a_spouse_identifies_the_subject(
    text: str, slot: str, category: ClaimCategory, names: tuple[str, ...]
) -> None:
    claim = _claim(category=category, claim=text, slot=slot)

    assert check_named_slot_semantics(claim, subject_names=names) is None
    assert _joint_actor_identifies_subject(text, names) is True, (
        "the co-ownership walk must be what carries this sentence — a fixture the older "
        "single-name walk already accepted would prove nothing"
    )


JOINT_DEED = (
    "Larkspur County's 2022 tentative assessment roll lists Osgood Frederick and "
    "Osgood Nell as co-owners of a one-family residence in Alderbrook."
)


def _osgood_snapshot(store):
    return store.snapshot(HH_JORDAN).model_copy(
        update={
            "people": [
                Person(
                    person_id=PersonId("frederick"),
                    household_id=HH_JORDAN,
                    full_name="Frederick Osgood",
                    spouse_name="Nell Osgood",
                    kind=PersonKind.candidate,
                )
            ]
        }
    )


def test_joint_deed_resolves_its_named_slot_when_the_slot_is_open(store) -> None:
    """Every other F3.17 condition already held; the semantic check was the only refusal."""
    run = _run(
        [
            _claim(
                category=ClaimCategory.regional,
                claim=JOINT_DEED,
                slot="regional_property_tie",
            )
        ]
    )

    plan = plan_mapping(
        run, snapshot=_osgood_snapshot(store), facts=store.facts_for(HH_JORDAN), config=CONFIG
    )

    assert plan.quarantined == []
    assert plan.slots_resolved == ["regional_property_tie"]


def test_joint_deed_flows_to_evidence_retention_when_the_slot_is_filled(store) -> None:
    """The already-built ADR-0021 path, reached rather than rebuilt: a recovered claim whose
    slot is answered is retained, not quarantined and not scored."""
    store.resolve(
        HH_JORDAN,
        "regional_property_tie",
        SlotState.CONTRADICTED,
        None,
        ResolvedBy.deterministic,
    )
    run = _run(
        [
            _claim(
                category=ClaimCategory.regional,
                claim=JOINT_DEED,
                slot="regional_property_tie",
            )
        ]
    )

    plan = plan_mapping(
        run, snapshot=_osgood_snapshot(store), facts=store.facts_for(HH_JORDAN), config=CONFIG
    )

    assert plan.quarantined == []
    assert plan.slots_resolved == []
    assert [type(op).__name__ for op in plan.operations] == ["AttachEvidence"]
    record = plan.operations[0].record
    assert record.attachment_reason == "no_open_slot_for_category"
    assert record.scoring_eligibility is EvidenceScoringEligibility.non_scoring
    assert record.subject_attribution is EvidenceSubjectAttribution.other, (
        "attribution promotion is ADR-0022's, and is not implemented: the mapper still "
        "writes the conservative floor for a joint deed as for everything else"
    )


#: The adversarial half. Each of these is a joint-instrument sentence too — the cue is
#: present and the coordination is there — and each must still be refused, because none of
#: the *given* subject names is one of the named parties. Names are per-case: the mapper
#: projects the spouse's name into ``subject_names`` too (that is pre-existing and is not
#: what is under test here), so a spouse-only adversarial has to be posed against the
#: candidate's name alone to mean anything.
CO_OWNERSHIP_STILL_REFUSED = [
    # Only the spouse, co-named with a stranger.
    (
        "The roll lists Nell Osgood and Jane Doe as co-owners of an Alderbrook parcel.",
        ("Frederick Osgood",),
    ),
    # A different couple who happen to share the subject's surname. Issue #251
    # run-59c163556380-c22 is exactly this shape: the parents' own parcel.
    (
        "The 2012 assessment roll lists Stanley and Miriam V. Thornbury as owners of a "
        "6-acre parcel in Alderbrook.",
        ("Phil Thornbury", "Tess Thornbury"),
    ),
    # Surnames alone are not names: one shared token can never carry an identification.
    (
        "The roll lists Osgood and Castellan as co-owners of the boathouse parcel.",
        ("Frederick Osgood", "Nell Osgood"),
    ),
    # A longer surname token is a different surname, inside the span as well as outside it.
    (
        "The roll lists Osgoodson Frederick and Osgoodson Nell as co-owners of a residence.",
        ("Frederick Osgood", "Nell Osgood"),
    ),
    # A relative co-named with another relative under a household-shaped cue.
    (
        "The 2012 assessment roll lists Stanley Thornbury and his wife Miriam as joint "
        "owners of the parcel.",
        ("Phil Thornbury", "Tess Thornbury"),
    ),
]


@pytest.mark.parametrize(("text", "names"), CO_OWNERSHIP_STILL_REFUSED)
def test_co_ownership_never_lets_a_sentence_naming_only_relatives_pass(
    text: str, names: tuple[str, ...]
) -> None:
    claim = _claim(category=ClaimCategory.regional, claim=text, slot="regional_property_tie")

    assert _joint_actor_identifies_subject(text, names) is False
    assert check_named_slot_semantics(claim, subject_names=names) == (
        "named_slot_semantic_mismatch"
    )


def test_co_ownership_does_not_widen_the_name_rules_it_matches_under() -> None:
    """Freddie is not Frederick. The widening is about *who else* the sentence names, not
    about how loosely a name matches: the bounded given-name variant (Phil/Philip) is the
    only inexactness allowed, inside the joint span exactly as outside it."""
    roll = _claim(
        category=ClaimCategory.regional,
        claim=(
            "Larkspur County's 2022 tentative assessment roll lists Osgood Frederick and "
            "Osgood Nell as co-owners of a one-family residence in Alderbrook."
        ),
        slot="regional_property_tie",
    )

    assert check_named_slot_semantics(roll, subject_names=("Freddie Osgood",)) == (
        "named_slot_semantic_mismatch"
    )
    assert check_named_slot_semantics(roll, subject_names=("Frederick Osgood",)) is None


def test_co_ownership_widening_is_inert_without_a_joint_actor_cue() -> None:
    """The coordination alone is not a joint instrument. Issue #251's parents-parcel and
    subdivision sentences differ from the Osgood rolls in exactly one respect — the
    subject is not on the instrument — and the cue requirement is the second lock."""
    claim = _claim(
        category=ClaimCategory.regional,
        claim="The town listed Rondell Osgood and Jane Doe in an Alderbrook subdivision matter.",
        slot="regional_property_tie",
    )

    assert check_named_slot_semantics(claim, subject_names=OSGOOD) == (
        "named_slot_semantic_mismatch"
    )


@pytest.mark.parametrize(
    ("text", "names"),
    [
        (
            "The filing lists Phil Thornbury in an Alderbrook subdivision matter.",
            ("Phil Thornbury",),
        ),
        ("The subject's parents appear in an Alderbrook subdivision matter.", ("Phil Thornbury",)),
        ("Philip Thornbury founded Halcyon Partners.", ("Phil Thornbury",)),
        ("Stanley Thornbury founded the firm.", ("Phil Thornbury",)),
        ("The Phil Thornbury Foundation reported $3.1 million in net assets.", ("Phil Thornbury",)),
        ("Phil Thornburyson announced a new professional chapter.", ("Phil Thornbury",)),
        ("Briarholt announced its launch as a regional bus company.", ("Phil Thornbury",)),
        ("Co-founder and CEO of Vale Payments, a New York payments company.", ("Casey Example",)),
        (
            "The town listed Stanley and Miriam Thornbury in an Alderbrook subdivision matter.",
            ("Phil Thornbury", "Tess Thornbury"),
        ),
    ],
)
def test_single_name_identification_is_untouched_by_the_co_ownership_walk(
    text: str, names: tuple[str, ...]
) -> None:
    """Regression lock. Every verdict above is decided before the new walk runs, and the
    walk itself declines each of these sentences — so the existing behaviour cannot have
    moved through it."""
    assert _joint_actor_identifies_subject(text, names) is False


def test_unnamed_family_venture_cannot_become_the_candidates_executive_role() -> None:
    claim = _claim(
        category=ClaimCategory.career,
        claim="The Osgood family founded a chess magazine.",
        slot="exec_or_founder_role",
    )

    assert check_named_slot_semantics(claim, subject_names=("Freddie Osgood",)) == (
        "named_slot_semantic_mismatch"
    )


@pytest.mark.parametrize(
    ("slot", "claim"),
    [
        (
            "recent_life_milestone",
            "Briarholt announced its launch as a regional bus company.",
        ),
        (
            "recent_life_milestone",
            "The Abernathy family and a neighbouring family opened a bicycle repair school.",
        ),
        (
            "philanthropic_capacity",
            "The Thornbury Family Foundation reported $3.1 million in net assets.",
        ),
    ],
)
def test_subject_specific_slots_refuse_organization_or_family_only_claims(
    slot: str, claim: str
) -> None:
    row = _claim(category=ClaimCategory.life_stage, claim=claim, slot=slot)
    if slot == "philanthropic_capacity":
        row = row.model_copy(update={"category": ClaimCategory.capacity})

    assert check_named_slot_semantics(row, subject_names=("Phil Thornbury", "Tess Thornbury")) == (
        "named_slot_semantic_mismatch"
    )


def test_subject_specific_slot_accepts_named_candidate_or_explicit_household() -> None:
    named = _claim(
        category=ClaimCategory.life_stage,
        claim="Briarholt announced Phil Thornbury's launch of a regional bus company.",
        slot="recent_life_milestone",
    )
    household = named.model_copy(
        update={"claim": "The household announced the launch of a regional bus company."}
    )

    assert check_named_slot_semantics(named, subject_names=("Phil Thornbury",)) is None
    assert check_named_slot_semantics(household, subject_names=("Phil Thornbury",)) is None


def test_subject_specific_slot_accepts_a_bounded_common_given_name_variant() -> None:
    claim = _claim(
        category=ClaimCategory.career,
        claim="Philip Thornbury founded Halcyon Partners and serves as managing partner.",
        slot="exec_or_founder_role",
    )

    assert check_named_slot_semantics(claim, subject_names=("Phil Thornbury",)) is None


def test_subject_alias_does_not_degrade_to_surname_only_matching() -> None:
    claim = _claim(
        category=ClaimCategory.career,
        claim="Stanley Thornbury founded the firm.",
        slot="exec_or_founder_role",
    )

    assert check_named_slot_semantics(claim, subject_names=("Phil Thornbury",)) == (
        "named_slot_semantic_mismatch"
    )


def test_context_bound_elliptical_claim_does_not_need_to_repeat_the_seed_name() -> None:
    career = _claim(
        category=ClaimCategory.career,
        claim="Co-founder and CEO of Vale Payments, a New York payments company.",
        slot="exec_or_founder_role",
    )
    regional = _claim(
        category=ClaimCategory.regional,
        claim="Purchased a property in Alderbrook, Larkspur County NY, per county deed records.",
        slot="regional_property_tie",
    )

    assert check_named_slot_semantics(career, subject_names=("Casey Example",)) is None
    assert check_named_slot_semantics(regional, subject_names=("Casey Example",)) is None


def test_subject_name_inside_an_organization_does_not_identify_the_subject() -> None:
    claim = _claim(
        category=ClaimCategory.capacity,
        claim="The Phil Thornbury Foundation reported $3.1 million in net assets.",
        slot="philanthropic_capacity",
    )

    assert check_named_slot_semantics(claim, subject_names=("Phil Thornbury",)) == (
        "named_slot_semantic_mismatch"
    )


@pytest.mark.parametrize(
    "claim",
    [
        "The Phil Thornbury Foundation has $3.1 million in assets.",
        "The Phil Thornbury Foundation gave $35,000 to public charities.",
    ],
)
def test_organization_actor_is_detected_independently_of_its_verb(claim: str) -> None:
    row = _claim(
        category=ClaimCategory.capacity,
        claim=claim,
        slot="philanthropic_capacity",
    )

    assert check_named_slot_semantics(row, subject_names=("Phil Thornbury",)) == (
        "named_slot_semantic_mismatch"
    )


def test_organization_source_can_still_state_a_proposition_about_the_subject() -> None:
    claim = _claim(
        category=ClaimCategory.career,
        claim="The Thornbury Company identifies Phil Thornbury as its founder.",
        slot="exec_or_founder_role",
    )

    assert check_named_slot_semantics(claim, subject_names=("Phil Thornbury",)) is None


def test_bounded_subject_name_accepts_the_person_but_not_a_longer_token() -> None:
    person = _claim(
        category=ClaimCategory.life_stage,
        claim="Phil Thornbury announced a new professional chapter.",
        slot="recent_life_milestone",
    )
    longer = person.model_copy(
        update={"claim": "Phil Thornburyson announced a new professional chapter."}
    )

    assert check_named_slot_semantics(person, subject_names=("Phil Thornbury",)) is None
    assert check_named_slot_semantics(longer, subject_names=("Phil Thornbury",)) == (
        "named_slot_semantic_mismatch"
    )


def test_subject_specific_slot_fails_closed_when_snapshot_has_no_people() -> None:
    claim = _claim(
        category=ClaimCategory.life_stage,
        claim="Briarholt announced its launch as a regional bus company.",
        slot="recent_life_milestone",
    )

    assert (
        check_named_slot_semantics(claim, subject_names=(), require_subject_identity=True)
        == "named_slot_semantic_mismatch"
    )


def test_new_prompt_mapper_fails_closed_when_snapshot_has_no_people(store) -> None:
    run = _run(
        [
            _claim(
                category=ClaimCategory.life_stage,
                claim="Briarholt announced its launch as a regional bus company.",
                slot="recent_life_milestone",
            )
        ],
        prompt_version="12-v2.1",
    )

    plan = _plan(store, run)

    assert plan.slots_resolved == []
    assert [reason for _, reason in plan.quarantined] == ["named_slot_semantic_mismatch"]


def test_cousin_claim_cannot_starve_later_children_evidence_from_the_slot(store) -> None:
    run = _run(
        [
            _claim(
                claim_id=ClaimId("cousin"),
                category=ClaimCategory.family,
                claim="The source identifies Nadia Ferrante as Duncan Rutledge's cousin.",
                slot=None,
            ),
            _claim(
                claim_id=ClaimId("children"),
                category=ClaimCategory.family,
                claim="The same source states that the household has three children.",
                slot="household_has_children",
            ),
        ]
    )

    plan = _plan(store, run)

    assert plan.mapped_claims == [(ClaimId("children"), "household_has_children")]
    assert plan.quarantined == [(ClaimId("cousin"), "named_slot_semantic_mismatch")]


# --------------------------------------------------------------------------------------
# Issue #280 — the subject's names are the subject's, and a spouse's are not
# --------------------------------------------------------------------------------------

#: The live shape, verbatim from the attended sitting of 2026-08-14: a spouse's team-page
#: role, producer-slotted into the subject's ``exec_or_founder_role``. Before the fix
#: ``plan_mapping`` projected ``spouse_name`` into ``subject_names``, so this sentence
#: "identified" Marina Castellan and resolved her exec slot with Victor Lindahl's job.
CASTELLAN_SPOUSE_ROLE = "Fernwood Freight Partners lists Victor Lindahl as Co-Head, Ports & Rail."
CASTELLAN_OWN_ROLE = "Marina Castellan founded Tamarack Capital and serves as managing partner."


def _castellan_snapshot(store):
    return store.snapshot(HH_JORDAN).model_copy(
        update={
            "people": [
                Person(
                    person_id=PersonId("marina"),
                    household_id=HH_JORDAN,
                    full_name="Marina Castellan",
                    spouse_name="Victor Lindahl",
                    kind=PersonKind.candidate,
                )
            ]
        }
    )


def _castellan_claim(claim_id: str, text: str) -> ResearchClaim:
    return _claim(
        claim_id=ClaimId(claim_id),
        category=ClaimCategory.career,
        claim=text,
        slot="exec_or_founder_role",
    )


def test_subject_and_relative_names_never_puts_a_spouse_among_the_subjects(store) -> None:
    subjects, relatives = subject_and_relative_names(_castellan_snapshot(store))

    assert tuple(form.source for form in subjects) == ("Marina Castellan",)
    assert tuple(form.source for form in relatives) == ("Victor Lindahl",)


def test_a_second_household_person_is_a_relative_not_a_second_subject(store) -> None:
    """The research subject is the seed's subject, singular. Another person on the record
    is somebody whose facts are theirs (ADR-0022 §3)."""
    snapshot = store.snapshot(HH_JORDAN).model_copy(
        update={
            "people": [
                Person(
                    person_id=PersonId("marina"),
                    household_id=HH_JORDAN,
                    full_name="Marina Castellan",
                    kind=PersonKind.candidate,
                ),
                Person(
                    person_id=PersonId("victor"),
                    household_id=HH_JORDAN,
                    full_name="Victor Lindahl",
                    kind=PersonKind.household_member,
                ),
            ]
        }
    )

    subjects, relatives = subject_and_relative_names(snapshot)

    assert tuple(form.source for form in subjects) == ("Marina Castellan",)
    assert tuple(form.source for form in relatives) == ("Victor Lindahl",)


def test_a_spouse_only_claim_cannot_identify_the_subject_for_a_subject_specific_slot() -> None:
    claim = _castellan_claim("c2", CASTELLAN_SPOUSE_ROLE)

    assert (
        check_named_slot_semantics(
            claim, subject_names=("Marina Castellan",), relative_names=("Victor Lindahl",)
        )
        == RELATIVE_NOT_SUBJECT
    )


def test_a_claim_naming_the_spouse_and_a_third_party_is_still_not_the_subject() -> None:
    claim = _claim(
        category=ClaimCategory.career,
        claim="The programme lists Victor Lindahl and Jane Doe as co-founders of the venture.",
        slot="exec_or_founder_role",
    )

    assert (
        check_named_slot_semantics(
            claim, subject_names=("Marina Castellan",), relative_names=("Victor Lindahl",)
        )
        == RELATIVE_NOT_SUBJECT
    )


def test_a_sentence_naming_nobody_recognisable_is_still_plain_narrative() -> None:
    """The two dispositions stay distinguishable: a relative's sourced fact is retained,
    an unattributable one stays quarantined narrative."""
    claim = _claim(
        category=ClaimCategory.career,
        claim="Stanley Thornbury founded the firm.",
        slot="exec_or_founder_role",
    )

    assert (
        check_named_slot_semantics(
            claim, subject_names=("Marina Castellan",), relative_names=("Victor Lindahl",)
        )
        == "named_slot_semantic_mismatch"
    )


def test_the_subjects_own_claim_still_identifies_her() -> None:
    claim = _castellan_claim("c1", CASTELLAN_OWN_ROLE)

    assert (
        check_named_slot_semantics(
            claim, subject_names=("Marina Castellan",), relative_names=("Victor Lindahl",)
        )
        is None
    )


@pytest.mark.parametrize("spouse_first", [True, False])
def test_a_spouse_claim_never_resolves_the_subject_slot_in_any_claim_order(
    store, spouse_first: bool
) -> None:
    """The #280 regression, at fixture level. The singleton-slot guard used to be the only
    thing standing between a mis-slotted spouse claim and the subject's exec slot, so claim
    order decided who won. Now order decides nothing."""
    spouse = _castellan_claim("c2", CASTELLAN_SPOUSE_ROLE)
    subject = _castellan_claim("c1", CASTELLAN_OWN_ROLE)
    run = _run([spouse, subject] if spouse_first else [subject, spouse])

    plan = plan_mapping(
        run,
        snapshot=_castellan_snapshot(store),
        facts=store.facts_for(HH_JORDAN),
        config=CONFIG,
    )

    assert plan.mapped_claims == [(ClaimId("c1"), "exec_or_founder_role")]
    assert plan.quarantined == []
    assert [claim_id for claim_id, _ in plan.attached_evidence] == [ClaimId("c2")]
    record = next(
        operation.record
        for operation in plan.operations
        if type(operation).__name__ == "AttachEvidence"
    )
    assert record.attachment_reason == "claim_attributes_to_relative_not_subject"
    assert record.candidate_slot == "exec_or_founder_role"
    assert record.subject_attribution is EvidenceSubjectAttribution.other, (
        "promotion to `spouse` is #252–#254's promotion mechanics; the mapper still writes "
        "the conservative floor (ADR-0021 §4, ADR-0022 §2)"
    )
    assert record.scoring_eligibility is EvidenceScoringEligibility.non_scoring


def test_a_spouse_claim_alone_leaves_the_subject_slot_unknown(store) -> None:
    """Retention is not a back door: with no claim of the subject's own, the slot stays
    UNKNOWN rather than being filled by the nearest available person."""
    run = _run([_castellan_claim("c2", CASTELLAN_SPOUSE_ROLE)])

    plan = plan_mapping(
        run,
        snapshot=_castellan_snapshot(store),
        facts=store.facts_for(HH_JORDAN),
        config=CONFIG,
    )

    assert plan.slots_resolved == []
    assert plan.mapped_claims == []
    assert len(plan.attached_evidence) == 1


def test_a_joint_deed_naming_the_subject_and_the_spouse_still_resolves_after_the_split(
    store,
) -> None:
    """PR #274's widening is untouched by the split: the subject is a named party on the
    instrument, so the slot is grounded on her own presence (ADR-0022 §3)."""
    run = _run(
        [_claim(category=ClaimCategory.regional, claim=JOINT_DEED, slot="regional_property_tie")]
    )

    plan = plan_mapping(
        run, snapshot=_osgood_snapshot(store), facts=store.facts_for(HH_JORDAN), config=CONFIG
    )

    assert plan.mapped_claims == [(ClaimId("claim-1"), "regional_property_tie")]
    assert plan.quarantined == []


def test_a_deed_naming_only_the_spouse_is_retained_rather_than_resolving_the_property_slot(
    store,
) -> None:
    """ADR-0022 §7 bars spouse attribution from property as it does from capacity. The
    claim is not lost — it is the spouse's, and it is retained as such."""
    run = _run(
        [
            _claim(
                category=ClaimCategory.regional,
                claim=(
                    "Larkspur County's 2022 tentative assessment roll lists Osgood Nell "
                    "and Doe Jane as co-owners of a one-family residence in Alderbrook."
                ),
                slot="regional_property_tie",
            )
        ]
    )

    plan = plan_mapping(
        run, snapshot=_osgood_snapshot(store), facts=store.facts_for(HH_JORDAN), config=CONFIG
    )

    assert plan.slots_resolved == []
    assert plan.quarantined == []
    assert len(plan.attached_evidence) == 1


# --- issue #256: a category with no slot, by design ---------------------------------------


def test_an_education_claim_is_retained_rather_than_quarantined_for_having_no_slot(
    store,
) -> None:
    """#256 §2.1. The inventory offers education nothing, and that is the design.

    Condition 3 exists to catch a producer that labelled a claim with a category the
    inventory cannot route. Education is not that: it maps to no slot deliberately, because
    a slot would be a score only #259 may grant (ADR-0022 §7). Quarantining it here would
    discard sourced evidence for conforming to the design — the Issue #239 failure mode
    arriving through the condition meant to catch a mistake.
    """
    assert ClaimCategory.education in NON_SLOT_CLAIM_CATEGORIES
    assert candidate_slots(ClaimCategory.education, DEFAULT_SLOT_INVENTORY) == ()
    claim = _claim(
        claim_id=ClaimId("claim-education"),
        category=ClaimCategory.education,
        claim="The firm's partner page says she studied geology at Harvard College.",
        source_url="https://example.org/partners/whitmore",
        slot=None,
    )
    assert check_category_maps_to_slot(claim, DEFAULT_SLOT_INVENTORY) is None

    plan = _plan(store, _run([claim]))

    assert plan.quarantined == []
    assert plan.mapped_claims == []
    assert plan.slots_resolved == []
    assert [claim_id for claim_id, _ in plan.attached_evidence] == [ClaimId("claim-education")]
    (operation,) = plan.operations
    record = operation.record
    assert record.category is ClaimCategory.education
    assert record.attachment_reason == "category_has_no_canonical_slot"
    assert record.candidate_slot is None
    assert record.scoring_eligibility is EvidenceScoringEligibility.non_scoring
    # No producer writes an education payload yet, exactly as #252-#254 left theirs
    # unwritten: typing the schooling is a judgment the mapper has a sentence for and no
    # more. What lands is the category-level record with its source and its attribution.
    assert record.detail is None
    assert record.subject_attribution is EvidenceSubjectAttribution.other
    assert record.person_id is None


def test_an_education_claim_that_names_a_slot_is_refused_rather_than_stripped(store) -> None:
    """#256 §2.1. Stripping the label would hide a producer defect the loop should see."""
    claim = _claim(
        claim_id=ClaimId("claim-education-slot"),
        category=ClaimCategory.education,
        claim="The firm's partner page says she studied geology at Harvard College.",
        source_url="https://example.org/partners/whitmore",
        slot="philanthropic_capacity",
    )
    assert check_non_slot_category_names_no_slot(claim) == "named_slot_semantic_mismatch"

    plan = _plan(store, _run([claim]))

    assert plan.attached_evidence == []
    assert plan.quarantined == [(ClaimId("claim-education-slot"), "named_slot_semantic_mismatch")]


def test_contact_text_does_not_discard_a_sourced_education_claim(store) -> None:
    """A phone in prose does not erase otherwise valid typed schooling (#616)."""
    linkedin_claim = _claim(
        claim_id=ClaimId("claim-education-linkedin"),
        category=ClaimCategory.education,
        claim="A profile page lists a degree from Harvard College.",
        source_url="https://www.linkedin.com/in/example",
        slot=None,
    )
    contact = _claim(
        claim_id=ClaimId("claim-education-phone"),
        category=ClaimCategory.education,
        claim="The bio gives her college and her direct line, (202) 555-0142.",
        source_url="https://example.org/bio",
        slot=None,
    )
    plan = _plan(store, _run([linkedin_claim, contact]))

    assert [claim_id for claim_id, _ in plan.attached_evidence] == [
        ClaimId("claim-education-linkedin"),
        ClaimId("claim-education-phone"),
    ]
    assert plan.quarantined == []


def test_linkedin_and_zillow_sources_map_to_slots_when_other_rails_pass(store) -> None:
    """#465 (2026-08-29): Sources on LinkedIn, Zillow, and arbitrary domains map to slots."""
    linkedin_claim = _claim(
        claim_id=ClaimId("claim-career-linkedin"),
        category=ClaimCategory.career,
        claim="Managing partner at a private equity firm in Manhattan.",
        source_url="https://www.linkedin.com/in/example-exec",
        source_date=date(2025, 3, 4),
        slot="exec_or_founder_role",
    )
    zillow_claim = _claim(
        claim_id=ClaimId("claim-property-zillow"),
        category=ClaimCategory.regional,
        claim="Purchased a secondary residence in Alderbrook NY.",
        source_url="https://www.zillow.com/homedetails/123",
        source_date=date(2024, 6, 1),
        slot="regional_property_tie",
    )
    plan = _plan(store, _run([linkedin_claim, zillow_claim]))
    assert plan.quarantined == []
    assert plan.mapped_claims == [
        (ClaimId("claim-career-linkedin"), "exec_or_founder_role"),
        (ClaimId("claim-property-zillow"), "regional_property_tie"),
    ]
    assert len(plan.operations) == 4
