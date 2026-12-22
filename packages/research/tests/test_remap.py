"""Phase 4.0 repair of claims mapped by the pre-slot-faithful mapper."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from research_doubles import RecordingTransactionalStore

from mip_contracts.domain import NewFact, Person
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    PersonKind,
    ResearchClaimState,
    ResolvedBy,
    ReviewState,
    RunOutcome,
    SlotState,
    SourceKind,
)
from mip_contracts.evidence import EvidenceSubjectAttribution
from mip_contracts.ids import ClaimId, HouseholdId, ModelRef, PersonId, RunId
from mip_contracts.relationships import RelationshipType
from mip_contracts.research import (
    ResearchClaim,
    ResearchContact,
    ResearchRelationship,
    ResearchRunRecord,
)
from mip_contracts.slot_semantics import RemapBasis
from mip_contracts.testing import InMemoryStore
from mip_research.service import ResearchPass, SlotReplacement

HH = HouseholdId("hh-remap")


def _prepared(
    *,
    category: ClaimCategory,
    text: str,
    old_slot: str,
    producer_slot: str | None = None,
    store: InMemoryStore | None = None,
) -> tuple[InMemoryStore, ResearchRunRecord]:
    store = store or InMemoryStore()
    store.create_household(HH, "Synthetic Remap Household")
    run_id = RunId(f"run-{old_slot}")
    claim = ResearchClaim(
        claim_id=ClaimId(f"{run_id}-c1"),
        run_id=run_id,
        category=category,
        state=ResearchClaimState.CONFIRMED,
        claim=text,
        source_url="https://example.org/synthetic-remap",
        source_date=date(2024, 1, 2),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot=producer_slot,
        mapped_slot=old_slot,
    )
    run = ResearchRunRecord(
        run_id=run_id,
        household_id=HH,
        call_site=CallSite.R2,
        prompt_version="12-v1",
        model=ModelRef("fixture/legacy-producer"),
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        claims=[claim],
        claims_returned=1,
        claims_mapped=1,
        review_state=ReviewState.passed,
        cache_key=f"{run_id}:legacy",
    )
    store.persist(run)
    fact_id = store.append(
        NewFact(
            household_id=HH,
            category=old_slot,
            body={"claim": text},
            source_kind=SourceKind.llm_research,
            source_url=claim.source_url,
            source_date=claim.source_date,
            research_run_id=run_id,
            created_by="research",
        )
    )
    store.resolve(HH, old_slot, SlotState.CONFIRMED, fact_id, ResolvedBy.research)
    return store, run


@pytest.mark.parametrize(
    ("category", "text", "old_slot"),
    [
        (ClaimCategory.life_stage, "A successor became CIO.", "household_has_children"),
        (ClaimCategory.career, "The filing describes a Form N-2 role.", "liquidity_event"),
        (ClaimCategory.regional, "The executive received a promotion.", "relocation_signal"),
        (ClaimCategory.career, "The executive joined the firm in 2016.", "recent_life_milestone"),
    ],
)
def test_remap_of_each_of_the_four_live_misfile_shapes_vacates_the_corrupted_slot(
    category: ClaimCategory, text: str, old_slot: str
) -> None:
    store, run = _prepared(category=category, text=text, old_slot=old_slot)

    outcome = ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    assert store.snapshot(HH).slot(old_slot).state is SlotState.UNKNOWN
    assert outcome.run.claims[0].mapped_slot is None
    assert outcome.run.claims[0].quarantine_reason == "category_ambiguous_without_slot"
    assert len(outcome.remap_records) == 1
    assert outcome.remap_records[0].basis is RemapBasis.operator_remap
    assert outcome.remap_records[0].from_disposition == old_slot

    replay = ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)
    assert replay.remap_records == ()
    assert store.claim_remap_records_for(run.run_id) == outcome.remap_records


def test_remap_leaves_a_correctly_mapped_run_untouched() -> None:
    store, run = _prepared(
        category=ClaimCategory.career,
        text="The executive founded the company.",
        old_slot="exec_or_founder_role",
        producer_slot="exec_or_founder_role",
    )
    before = list(store.fact_history(HH))

    outcome = ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    assert outcome.changes == ()
    assert store.snapshot(HH).slot("exec_or_founder_role").state is SlotState.CONFIRMED
    assert store.fact_history(HH) == before


def test_remap_reconsiders_a_valid_claim_starved_by_the_corrected_claim() -> None:
    store, run = _prepared(
        category=ClaimCategory.family,
        text="The source identifies Nadia as the subject's partner.",
        old_slot="household_has_children",
    )
    children = ResearchClaim(
        claim_id=ClaimId(f"{run.run_id}-c2"),
        run_id=run.run_id,
        category=ClaimCategory.family,
        state=ResearchClaimState.CONFIRMED,
        claim="The source states that the household has three children.",
        source_url="https://example.org/synthetic-remap",
        source_date=date(2024, 1, 2),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot="household_has_children",
        quarantine_reason="no_open_slot_for_category",
    )
    run = run.model_copy(
        update={
            "claims": [*run.claims, children],
            "claims_returned": 2,
        }
    )
    store.persist(run)

    outcome = ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    by_id = {claim.claim_id: claim for claim in outcome.run.claims}
    assert by_id[run.claims[0].claim_id].quarantine_reason == "named_slot_semantic_mismatch"
    assert by_id[children.claim_id].mapped_slot == "household_has_children"
    assert store.snapshot(HH).slot("household_has_children").state is SlotState.CONFIRMED
    assert {change.claim_id for change in outcome.changes} == {
        str(run.claims[0].claim_id),
        str(children.claim_id),
    }


def test_remap_never_clears_a_gate_owned_claim_quarantine() -> None:
    store, run = _prepared(
        category=ClaimCategory.family,
        text="The source identifies Nadia as the subject's partner.",
        old_slot="household_has_children",
    )
    excluded = ResearchClaim(
        claim_id=ClaimId(f"{run.run_id}-excluded"),
        run_id=run.run_id,
        category=ClaimCategory.family,
        state=ResearchClaimState.CONFIRMED,
        claim="The subject's son Ben attends Dalton.",
        source_url="https://example.org/excluded",
        source_date=date(2024, 1, 2),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot="household_has_children",
        quarantine_reason="excluded_category_content",
    )
    run = run.model_copy(update={"claims": [*run.claims, excluded], "claims_returned": 2})
    store.persist(run)

    outcome = ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    persisted = next(claim for claim in outcome.run.claims if claim.claim_id == excluded.claim_id)
    assert persisted.mapped_slot is None
    assert persisted.quarantine_reason == "excluded_category_content"


def test_remap_never_clears_the_connector_owned_broken_date_quarantine() -> None:
    store, run = _prepared(
        category=ClaimCategory.career,
        text="The executive founded the company.",
        old_slot="exec_or_founder_role",
        producer_slot="exec_or_founder_role",
    )
    broken = run.claims[0].model_copy(
        update={
            "source_date": None,
            "date_status": DateStatus.undated,
            "quarantine_reason": "claim_missing_date_field",
        }
    )
    store.persist(run.model_copy(update={"claims": [broken]}))

    outcome = ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    assert outcome.run.claims[0].mapped_slot is None
    assert outcome.run.claims[0].quarantine_reason == "claim_missing_date_field"
    assert store.snapshot(HH).slot("exec_or_founder_role").state is SlotState.UNKNOWN


def _typed_relative_remap_store(
    store: InMemoryStore | None = None,
) -> tuple[InMemoryStore, ResearchRunRecord, ResearchClaim]:
    store = store or InMemoryStore()
    store.create_household(HH, "Jane Doe household")
    store.add_person(
        Person(
            person_id=PersonId("jane-doe"),
            household_id=HH,
            full_name="Jane Doe",
            kind=PersonKind.candidate,
        )
    )
    run_id = RunId("run-typed-relative-remap")
    relationship = ResearchClaim(
        claim_id=ClaimId("typed-spouse"),
        run_id=run_id,
        category=ClaimCategory.family,
        state=ResearchClaimState.CONFIRMED,
        claim="The profile identifies John Doe as Jane Doe's spouse.",
        source_url="https://example.org/household-profile",
        source_date=date(2024, 1, 2),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
    )
    contact = ResearchClaim(
        claim_id=ClaimId("typed-spouse-contact"),
        run_id=run_id,
        category=ClaimCategory.contact,
        state=ResearchClaimState.CONFIRMED,
        claim="John Doe is listed at john@example.org.",
        source_url="https://example.org/directory",
        source_date=date(2024, 2, 3),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        quarantine_reason="contact_detail_present",
        contact=ResearchContact(kind="email", value="john@example.org"),
    )
    run = ResearchRunRecord(
        run_id=run_id,
        household_id=HH,
        call_site=CallSite.R2,
        prompt_version="12-v2.9",
        model=ModelRef("fixture/typed-relative-remap"),
        identity_status=IdentityStatus.CONFIRMED,
        identity_anchors_used=["name+employer", "name+geography"],
        outcome=RunOutcome.completed,
        claims=[relationship, contact],
        claims_returned=2,
        review_state=ReviewState.passed,
        cache_key="typed-relative-remap",
        started_at=datetime(2024, 2, 4, tzinfo=UTC),
        completed_at=datetime(2024, 2, 4, 1, tzinfo=UTC),
    )
    store.persist(run)
    return store, run, contact


def test_remap_keeps_unchanged_typed_relationship_context_for_changed_relative_evidence() -> None:
    store, run, contact = _typed_relative_remap_store()

    outcome = ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    persisted_contact = next(
        claim for claim in outcome.run.claims if claim.claim_id == contact.claim_id
    )
    assert persisted_contact.quarantine_reason is None
    assert persisted_contact.evidence_record_id is not None
    evidence = store.evidence_records_for(HH)
    assert len(evidence) == 1
    assert evidence[0].claim_id == contact.claim_id
    assert evidence[0].subject_attribution is EvidenceSubjectAttribution.spouse
    assert len(store.research_relationships_for(HH, include_superseded=True)) == 1


def test_remap_rolls_back_relative_evidence_when_relationship_append_fails(monkeypatch) -> None:
    store, run, contact = _typed_relative_remap_store()

    def sabotage(_relationship):
        raise RuntimeError("sabotage relationship append")

    monkeypatch.setattr(store, "append_research_relationship", sabotage)
    with pytest.raises(RuntimeError, match="sabotage relationship append"):
        ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    assert store.evidence_records_for(HH) == ()
    persisted_contact = next(
        claim for claim in store.get_run(run.run_id).claims if claim.claim_id == contact.claim_id
    )
    assert persisted_contact.quarantine_reason == "contact_detail_present"


# --------------------------------------------------------------------------------------
# Issue #280 — vacate-and-replay must not silently change who owns a slot
# --------------------------------------------------------------------------------------


def _castellan_store() -> InMemoryStore:
    """The #280 household: one candidate, one spouse name, no spouse person row."""
    store = InMemoryStore()
    store.create_household(HH, "Synthetic Remap Household")
    store.add_person(
        Person(
            person_id=PersonId("marina"),
            household_id=HH,
            full_name="Marina Castellan",
            spouse_name="Victor Lindahl",
            kind=PersonKind.candidate,
        )
    )
    return store


def _claim_on(
    run_id: RunId,
    suffix: str,
    *,
    text: str,
    slot: str,
    category: ClaimCategory,
    mapped_slot: str | None = None,
    quarantine_reason: str | None = None,
) -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId(f"{run_id}-{suffix}"),
        run_id=run_id,
        category=category,
        state=ResearchClaimState.CONFIRMED,
        claim=text,
        source_url=f"https://example.org/{suffix}",
        source_date=date(2024, 1, 2),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot=slot,
        mapped_slot=mapped_slot,
        quarantine_reason=quarantine_reason,
    )


def _persist_with_incumbent(
    store: InMemoryStore, run_id: RunId, claims: list[ResearchClaim], *, incumbent: ResearchClaim
) -> ResearchRunRecord:
    """Persist a run whose ``incumbent`` claim already resolves its slot, as the original
    mapping left it: the challenger came first in claim order and lost the singleton slot."""
    run = ResearchRunRecord(
        run_id=run_id,
        household_id=HH,
        call_site=CallSite.R2,
        prompt_version="12-v1",
        model=ModelRef("fixture/legacy-producer"),
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        claims=claims,
        claims_returned=len(claims),
        claims_mapped=1,
        review_state=ReviewState.passed,
        cache_key=f"{run_id}:legacy",
    )
    store.persist(run)
    fact_id = store.append(
        NewFact(
            household_id=HH,
            category=str(incumbent.mapped_slot),
            body={"claim": incumbent.claim},
            source_kind=SourceKind.llm_research,
            source_url=incumbent.source_url,
            source_date=incumbent.source_date,
            research_run_id=run_id,
            created_by="research",
        )
    )
    store.resolve(HH, str(incumbent.mapped_slot), SlotState.CONFIRMED, fact_id, ResolvedBy.research)
    return run


def test_remap_keeps_the_incumbent_when_an_earlier_claim_would_take_its_slot() -> None:
    """Issue #280's liquidity inversion. Both claims map to ``liquidity_event`` under
    today's rules; the spouse's firm's fund close merely comes earlier in claim order, and
    vacate-and-replay handed it the slot the subject's own fund close held."""
    store = _castellan_store()
    run_id = RunId("run-38665bf8b341")
    challenger = _claim_on(
        run_id,
        "c1",
        text=(
            "Example News reported that Fernwood Freight Partners closed its second $640 million "
            "port-improvement fund."
        ),
        slot="liquidity_event",
        category=ClaimCategory.capacity,
        quarantine_reason="no_open_slot_for_category",
    )
    incumbent = _claim_on(
        run_id,
        "c2",
        text="Tamarack Capital closed its first fund at $48 million.",
        slot="liquidity_event",
        category=ClaimCategory.capacity,
        mapped_slot="liquidity_event",
    )
    run = _persist_with_incumbent(store, run_id, [challenger, incumbent], incumbent=incumbent)

    outcome = ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    by_id = {claim.claim_id: claim for claim in outcome.run.claims}
    assert by_id[incumbent.claim_id].mapped_slot == "liquidity_event"
    assert by_id[challenger.claim_id].mapped_slot is None
    assert by_id[challenger.claim_id].quarantine_reason is None
    assert by_id[challenger.claim_id].evidence_record_id is not None, (
        "the challenger is not lost — it flows to the ADR-0021 retention path"
    )
    assert outcome.replacements == ()
    assert store.snapshot(HH).slot("liquidity_event").state is SlotState.CONFIRMED


def test_remap_keeps_the_incumbent_and_retains_the_spouse_claim_as_evidence() -> None:
    """The exec-slot half of #280, end to end: even before the incumbent rule, Fix 1 alone
    now refuses the spouse claim the slot — and remap says the resolution did not move."""
    store = _castellan_store()
    run_id = RunId("run-ee50a597a09c")
    spouse = _claim_on(
        run_id,
        "c2",
        text="Fernwood Freight Partners lists Victor Lindahl as Co-Head, Ports & Rail.",
        slot="exec_or_founder_role",
        category=ClaimCategory.career,
        quarantine_reason="no_open_slot_for_category",
    )
    incumbent = _claim_on(
        run_id,
        "c9",
        text="Marina Castellan founded Tamarack Capital and serves as managing partner.",
        slot="exec_or_founder_role",
        category=ClaimCategory.career,
        mapped_slot="exec_or_founder_role",
    )
    run = _persist_with_incumbent(store, run_id, [spouse, incumbent], incumbent=incumbent)

    outcome = ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    by_id = {claim.claim_id: claim for claim in outcome.run.claims}
    assert by_id[incumbent.claim_id].mapped_slot == "exec_or_founder_role"
    assert by_id[spouse.claim_id].mapped_slot is None
    assert by_id[spouse.claim_id].evidence_record_id is not None
    assert outcome.replacements == ()
    records = store.evidence_records_for(HH)
    assert [record.attachment_reason for record in records] == [
        "claim_attributes_to_relative_not_subject"
    ]
    assert records[0].subject_attribution is EvidenceSubjectAttribution.other
    assert store.snapshot(HH).slot("exec_or_founder_role").state is SlotState.CONFIRMED


def test_remap_reports_the_slot_when_an_invalid_incumbent_is_replaced() -> None:
    """A resolution may still change — but only when the incumbent no longer maps, and the
    outcome says which slot changed hands rather than leaving it inside ``corrections``."""
    store, run = _prepared(
        category=ClaimCategory.family,
        text="The source identifies Nadia as the subject's partner.",
        old_slot="household_has_children",
    )
    children = ResearchClaim(
        claim_id=ClaimId(f"{run.run_id}-c2"),
        run_id=run.run_id,
        category=ClaimCategory.family,
        state=ResearchClaimState.CONFIRMED,
        claim="The source states that the household has three children.",
        source_url="https://example.org/synthetic-remap",
        source_date=date(2024, 1, 2),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot="household_has_children",
        quarantine_reason="no_open_slot_for_category",
    )
    run = run.model_copy(update={"claims": [*run.claims, children], "claims_returned": 2})
    store.persist(run)

    outcome = ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    assert outcome.replacements == (
        SlotReplacement(
            slot="household_has_children",
            vacated_claim_id=str(run.claims[0].claim_id),
            taken_by_claim_id=str(children.claim_id),
        ),
    )


def test_remap_reports_a_vacated_slot_that_nothing_earns_back() -> None:
    store, run = _prepared(
        category=ClaimCategory.life_stage,
        text="A successor became CIO.",
        old_slot="household_has_children",
    )

    outcome = ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    assert outcome.replacements == (
        SlotReplacement(
            slot="household_has_children",
            vacated_claim_id=str(run.claims[0].claim_id),
            taken_by_claim_id=None,
        ),
    )


def test_remap_rolls_back_the_correction_when_rehoming_fails(monkeypatch) -> None:
    store = RecordingTransactionalStore()
    store, run = _prepared(
        category=ClaimCategory.career,
        text="The executive founded the company.",
        old_slot="recent_life_milestone",
        producer_slot="exec_or_founder_role",
        store=store,
    )
    old_fact = store.snapshot(HH).slot("recent_life_milestone").fact_ref

    def sabotage(_fact):
        raise RuntimeError("sabotage changed-plan commit")

    monkeypatch.setattr(store, "append", sabotage)
    with pytest.raises(RuntimeError, match="sabotage"):
        ResearchPass(household=HH, store=store, llm=None, gates=None).remap(run.run_id)

    slot = store.snapshot(HH).slot("recent_life_milestone")
    assert slot.state is SlotState.CONFIRMED
    assert slot.fact_ref == old_fact
    assert (
        next(fact for fact in store.fact_history(HH) if fact.fact_id == old_fact).valid_to is None
    )
    assert store.research_runs[run.run_id].claims[0].mapped_slot == "recent_life_milestone"
