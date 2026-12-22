"""Issue #616 S8: source-backed held-claim recovery."""

from __future__ import annotations

from datetime import UTC, date, datetime

from mip_contracts.domain import Person
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    PersonKind,
    ResearchClaimState,
    ReviewState,
    RunOutcome,
)
from mip_contracts.evidence import EvidenceSubjectAttribution
from mip_contracts.ids import ClaimId, EvidenceRecordId, PersonId, RunId
from mip_contracts.relationships import RelationshipType
from mip_contracts.research import ResearchClaim, ResearchRelationship, ResearchRunRecord
from mip_contracts.slot_semantics import RemapBasis
from mip_contracts.testing.golden import HH_JORDAN
from mip_research import ResearchPass, mvp_research_config, plan_mapping
from mip_research.mapper import AttachEvidence

NOW = datetime(2026, 9, 8, 18, 0, tzinfo=UTC)


def _add_subject(store) -> None:
    store.add_person(
        Person(
            person_id=PersonId("person-held-subject"),
            household_id=HH_JORDAN,
            full_name="Jane Doe",
            spouse_name="John Doe",
            kind=PersonKind.candidate,
        )
    )


def _claim(
    claim_id: str,
    text: str,
    category: ClaimCategory,
    *,
    slot: str | None = None,
    quarantine: str | None = None,
    family: ResearchRelationship | None = None,
) -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId(claim_id),
        run_id=RunId("run-held-recovery"),
        category=category,
        state=ResearchClaimState.CONFIRMED,
        claim=text,
        source_url=f"https://example.org/{claim_id}",
        source_date=date(2026, 8, 1),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot=slot,
        quarantine_reason=quarantine,
        family=family,
    )


def _run(claims: list[ResearchClaim], **updates: object) -> ResearchRunRecord:
    values: dict[str, object] = {
        "run_id": RunId("run-held-recovery"),
        "household_id": HH_JORDAN,
        "call_site": CallSite.R2,
        "prompt_version": "12-v2.9",
        "identity_status": IdentityStatus.CONFIRMED,
        "identity_anchors_used": ["name+employer", "name+geography"],
        "outcome": RunOutcome.completed,
        "review_state": ReviewState.passed,
        "cache_key": "held-recovery",
        "claims": claims,
        "claims_returned": len(claims),
        "started_at": NOW,
        "completed_at": NOW,
    }
    values.update(updates)
    return ResearchRunRecord.model_validate(values)


def test_recovery_preserves_source_claims_and_supersedes_relative_attribution(store) -> None:
    relationship = _claim(
        "held-relationship",
        "The profile identifies John Doe as Jane Doe's spouse.",
        ClaimCategory.family,
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
    )
    relative = _claim(
        "held-relative",
        "John Doe founded the cited investment firm.",
        ClaimCategory.career,
        slot="exec_or_founder_role",
    )
    contact = _claim(
        "held-contact",
        "Jane Doe was promoted to chief executive; the directory lists +1 212 555 0100.",
        ClaimCategory.career,
        slot="recent_life_milestone",
        quarantine="contact_detail_present",
    )
    ambiguous = _claim(
        "held-ambiguous",
        "Jane Doe was promoted to chief executive of Beta Holdings.",
        ClaimCategory.career,
        quarantine="category_ambiguous_without_slot",
    )
    run = _run([relationship, relative, contact, ambiguous])
    current = plan_mapping(
        run,
        snapshot=store.snapshot(HH_JORDAN),
        facts=store.facts_for(HH_JORDAN),
        config=mvp_research_config(),
    )
    desired = next(
        operation.record
        for operation in current.operations
        if isinstance(operation, AttachEvidence) and operation.record.claim_id == relative.claim_id
    )
    old = desired.model_copy(update={"subject_attribution": EvidenceSubjectAttribution.other})
    store.persist(run)
    store.append_evidence_record(old)
    before_text = {claim.claim_id: claim.claim for claim in run.claims}
    pass_ = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=None,
        gates=None,
        config=mvp_research_config(),
    )

    first = pass_.recover_held_claims(
        run.run_id,
        decision_ref="held-evidence-checkpoint",
        recovered_at=NOW,
    )
    second = pass_.recover_held_claims(
        run.run_id,
        decision_ref="held-evidence-checkpoint",
        recovered_at=NOW,
    )

    assert {row.claim_id: row.disposition for row in first.rows} == {
        relative.claim_id: "recovered",
        contact.claim_id: "recovered",
        ambiguous.claim_id: "recovered",
    }, first.rows
    assert second.rows == first.rows
    stored = store.get_run(run.run_id)
    assert stored is not None
    assert {claim.claim_id: claim.claim for claim in stored.claims} == before_text
    evidence = store.evidence_records_for(HH_JORDAN)
    superseded = {row.supersedes_record_id for row in evidence if row.supersedes_record_id}
    effective = [
        row
        for row in evidence
        if row.claim_id == relative.claim_id and row.record_id not in superseded
    ]
    assert len(effective) == 1
    assert effective[0].subject_attribution is EvidenceSubjectAttribution.spouse
    assert len(store.research_relationships_for(HH_JORDAN)) == 1
    audits = store.claim_remap_records_for(run.run_id)
    assert len([row for row in audits if row.basis is RemapBasis.reprocess]) == 3
    assert all(row.rule_version == "e616-v1" for row in audits if row.basis is RemapBasis.reprocess)

    facts_before_repair = tuple(store.facts_for(HH_JORDAN))
    evidence_before_repair = tuple(store.evidence_records_for(HH_JORDAN))
    store._research_relationships.clear()
    repaired = pass_.recover_held_claims(
        run.run_id,
        decision_ref="held-evidence-checkpoint",
        recovered_at=NOW,
    )

    assert repaired.rows == first.rows
    assert len(store.research_relationships_for(HH_JORDAN)) == 1
    assert tuple(store.facts_for(HH_JORDAN)) == facts_before_repair
    assert tuple(store.evidence_records_for(HH_JORDAN)) == evidence_before_repair
    assert store.claim_remap_records_for(run.run_id) == audits


def test_identity_ambiguous_run_is_unsupported_and_writes_nothing(store) -> None:
    claim = _claim(
        "held-identity-ambiguous",
        "Jane Doe founded Acme; call +1 212 555 0100.",
        ClaimCategory.career,
        slot="exec_or_founder_role",
        quarantine="contact_detail_present",
    )
    run = _run(
        [claim],
        run_id=RunId("run-held-identity-ambiguous"),
        identity_status=IdentityStatus.AMBIGUOUS,
        ambiguous_candidates=["Jane Doe at Acme", "Jane Doe at Beta"],
        cache_key="held-identity-ambiguous",
    )
    claim = claim.model_copy(update={"run_id": run.run_id})
    run = run.model_copy(update={"claims": [claim]})
    store.persist(run)
    before = store.snapshot(HH_JORDAN)

    result = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=None,
        gates=None,
        config=mvp_research_config(),
    ).recover_held_claims(
        run.run_id,
        decision_ref="held-evidence-checkpoint",
        recovered_at=NOW,
    )

    assert [(row.disposition, row.reason) for row in result.rows] == [
        ("unsupported", "identity_not_confirmed")
    ]
    assert store.snapshot(HH_JORDAN) == before
    assert store.claim_remap_records_for(run.run_id) == ()


def test_recovery_reports_current_mapper_refusals_without_writing(store) -> None:
    _add_subject(store)
    contact_still_ambiguous = _claim(
        "held-contact-still-ambiguous",
        "Jane Doe holds an executive role; call +1 212 555 0100.",
        ClaimCategory.career,
        quarantine="contact_detail_present",
    )
    semantic_rule_refused = _claim(
        "held-semantic-rule-refused",
        "Alex Smith announced his promotion at the cited company.",
        ClaimCategory.career,
        quarantine="category_ambiguous_without_slot",
    )
    run = _run([contact_still_ambiguous, semantic_rule_refused])
    store.persist(run)
    before = store.snapshot(HH_JORDAN)

    result = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=None,
        gates=None,
        config=mvp_research_config(),
    ).recover_held_claims(
        run.run_id,
        decision_ref="held-evidence-checkpoint",
        recovered_at=NOW,
    )

    assert [(row.population, row.disposition, row.reason) for row in result.rows] == [
        ("contact_claim", "unchanged", "category_ambiguous_without_slot"),
        ("ambiguous_claim", "unsupported", "named_slot_semantic_mismatch"),
    ]
    assert store.snapshot(HH_JORDAN) == before
    assert store.claim_remap_records_for(run.run_id) == ()


def test_pretyped_relative_evidence_stays_other_and_unchanged(store) -> None:
    _add_subject(store)
    relative = _claim(
        "held-relative-untyped",
        "John Doe founded the cited investment firm.",
        ClaimCategory.career,
        slot="exec_or_founder_role",
    )
    run = _run([relative], prompt_version="12-v2.8")
    plan = plan_mapping(
        run,
        snapshot=store.snapshot(HH_JORDAN),
        facts=store.facts_for(HH_JORDAN),
        config=mvp_research_config(),
    )
    old = next(
        operation.record for operation in plan.operations if isinstance(operation, AttachEvidence)
    )
    assert old.subject_attribution is EvidenceSubjectAttribution.other
    store.persist(run)
    store.append_evidence_record(old)

    result = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=None,
        gates=None,
        config=mvp_research_config(),
    ).recover_held_claims(
        run.run_id,
        decision_ref="held-evidence-checkpoint",
        recovered_at=NOW,
    )

    assert [(row.disposition, row.reason) for row in result.rows] == [
        ("unchanged", "typed_family_context_unavailable")
    ]
    stored = store.evidence_records_for(HH_JORDAN)
    assert len(stored) == 1
    assert stored[0].record_id == old.record_id
    assert stored[0].subject_attribution is EvidenceSubjectAttribution.other
    assert store.claim_remap_records_for(run.run_id) == ()


def test_recovery_refuses_to_normalize_changed_source_under_same_evidence_id(store) -> None:
    relationship = _claim(
        "held-conflict-relationship",
        "The profile identifies John Doe as Jane Doe's spouse.",
        ClaimCategory.family,
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
    )
    relative = _claim(
        "held-conflict-relative",
        "John Doe founded the cited investment firm.",
        ClaimCategory.career,
        slot="exec_or_founder_role",
    )
    run = _run([relationship, relative])
    plan = plan_mapping(
        run,
        snapshot=store.snapshot(HH_JORDAN),
        facts=store.facts_for(HH_JORDAN),
        config=mvp_research_config(),
    )
    desired = next(
        operation.record
        for operation in plan.operations
        if isinstance(operation, AttachEvidence) and operation.record.claim_id == relative.claim_id
    )
    conflicting = desired.model_copy(
        update={
            "source_url": "https://different-source.example/conflict",
            "subject_attribution": EvidenceSubjectAttribution.other,
        }
    )
    store.persist(run)
    store.append_evidence_record(conflicting)

    result = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=None,
        gates=None,
        config=mvp_research_config(),
    ).recover_held_claims(
        run.run_id,
        decision_ref="held-evidence-checkpoint",
        recovered_at=NOW,
    )

    assert [(row.disposition, row.reason) for row in result.rows] == [
        ("unsupported", "immutable_evidence_lineage_conflict")
    ]
    assert len(store.evidence_records_for(HH_JORDAN)) == 1
    assert store.research_relationships_for(HH_JORDAN) == ()
    assert store.claim_remap_records_for(run.run_id) == ()


def test_already_superseded_relative_history_is_not_resurrected(store) -> None:
    relationship = _claim(
        "held-superseded-relationship",
        "The profile identifies John Doe as Jane Doe's spouse.",
        ClaimCategory.family,
        family=ResearchRelationship(
            related_person_name="John Doe",
            relationship_type=RelationshipType.SPOUSE,
            direction="related_is",
        ),
    )
    relative = _claim(
        "held-superseded-relative",
        "John Doe founded the cited investment firm.",
        ClaimCategory.career,
        slot="exec_or_founder_role",
    )
    run = _run([relationship, relative])
    plan = plan_mapping(
        run,
        snapshot=store.snapshot(HH_JORDAN),
        facts=store.facts_for(HH_JORDAN),
        config=mvp_research_config(),
    )
    desired = next(
        operation.record
        for operation in plan.operations
        if isinstance(operation, AttachEvidence) and operation.record.claim_id == relative.claim_id
    )
    old = desired.model_copy(update={"subject_attribution": EvidenceSubjectAttribution.other})
    successor = desired.model_copy(
        update={
            "record_id": EvidenceRecordId(f"evidence-{'b' * 64}"),
            "supersedes_record_id": old.record_id,
        }
    )
    store.persist(run)
    store.append_evidence_record(old)
    store.append_evidence_record(successor)

    result = ResearchPass(
        household=HH_JORDAN,
        store=store,
        llm=None,
        gates=None,
        config=mvp_research_config(),
    ).recover_held_claims(
        run.run_id,
        decision_ref="held-evidence-checkpoint",
        recovered_at=NOW,
    )

    assert result.rows == ()
    assert {row.record_id for row in store.evidence_records_for(HH_JORDAN)} == {
        old.record_id,
        successor.record_id,
    }
    assert store.claim_remap_records_for(run.run_id) == ()
