from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from mip_contracts.first_party import (
    AgeEligibility,
    CanonicalCRMLead,
    CanonicalEventRevision,
    CanonicalPOSCustomer,
    FirstPartyProvenance,
    FirstPartySubjectNode,
    OriginClass,
)
from mip_contracts.identity_linking import (
    IdentityLinkBatchKey,
    IdentityLinkEvidenceClass,
    IdentityLinkOutcomeState,
    IdentityLinkStrength,
    IdentityLinkToken,
    IdentityLinkTokenKind,
    build_identity_link_record,
    build_identity_link_resolution,
    identity_link_checksum,
)
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.testing import InMemoryStore
from mip_ingest.identity_linking import IdentityLinkBatchRunner, calculate_identity_link_metrics
from mip_ingest.synthetic_identity_linking import (
    SYNTHETIC_AT,
    SYNTHETIC_LEFT_SOURCE,
    SYNTHETIC_RIGHT_SOURCE,
    adversarial_synthetic_identity_corpus,
)

CHECKSUM = "a" * 64
POLICY_CHECKSUM = "b" * 64


def _install_canonical_records(store: InMemoryStore, records) -> None:
    store._first_party_state()
    for ordinal, record in enumerate(records):
        subject = FirstPartySubjectNode(
            subject_node_id=record.subject_node_id,
            source_id=record.source_id,
            evidence_scope=record.evidence_scope,
            origin_class=record.origin_class,
            source_subject_key=f"subject-key-{ordinal}",
            provisional_person_id=record.provisional_person_id,
            provisional_household_id=record.provisional_household_id,
            created_at=record.observed_at,
        )
        body = (
            CanonicalCRMLead(
                logical_source_event_key=f"event-{ordinal}",
                effective_at=record.effective_at,
                subject_node_id=record.subject_node_id,
                lead_key=f"lead-{ordinal}",
                received_at=record.observed_at,
            )
            if record.source_class == "crm"
            else CanonicalPOSCustomer(
                logical_source_event_key=f"event-{ordinal}",
                effective_at=record.effective_at,
                subject_node_id=record.subject_node_id,
                customer_key=f"customer-{ordinal}",
                age_eligibility=AgeEligibility.adult,
            )
        )
        provenance = FirstPartyProvenance(
            source_id=record.source_id,
            evidence_scope=record.evidence_scope,
            origin_class=record.origin_class,
            replay_id=f"replay-{ordinal}",
            observation_id=f"observation-{ordinal}",
            artifact_checksum=CHECKSUM,
            row_ordinal=ordinal,
            source_record_id=f"source-record-{ordinal}",
            mapping_id=f"mapping-{ordinal}",
            mapping_version="v1",
            approved_mapping_checksum=CHECKSUM,
            binding_id=f"binding-{ordinal}",
            binding_version="v1",
            binding_checksum=CHECKSUM,
            canonical_schema_version="v1",
            history_complete=True,
            mapping_approved_at=record.observed_at,
            binding_approved_at=record.observed_at,
            observed_at=record.observed_at,
            effective_at=record.effective_at,
            applied_at=record.observed_at,
            content_checksum=CHECKSUM,
        )
        store._first_party_subjects[record.subject_node_id] = subject
        store._canonical_revisions[record.canonical_revision_id] = CanonicalEventRevision(
            revision_id=record.canonical_revision_id,
            event_id=f"canonical-event-{ordinal}",
            body=body,
            provenance=provenance,
            effective_at=record.effective_at,
            observed_at=record.observed_at,
            applied_at=record.observed_at,
            content_checksum=CHECKSUM,
        )
    store.put_identity_link_records(tuple(records))


def _key(store: InMemoryStore, *, cutoff: datetime = SYNTHETIC_AT + timedelta(days=1)):
    provisional = IdentityLinkBatchKey(
        left_source_id=SYNTHETIC_LEFT_SOURCE,
        right_source_id=SYNTHETIC_RIGHT_SOURCE,
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        cutoff=cutoff,
        policy_checksum=POLICY_CHECKSUM,
        input_snapshot_checksum="0" * 64,
    )
    return provisional.model_copy(
        update={"input_snapshot_checksum": store.identity_link_snapshot_checksum(provisional)}
    )


def _run_corpus():
    store = InMemoryStore()
    corpus = adversarial_synthetic_identity_corpus()
    _install_canonical_records(store, corpus.records)
    runner = IdentityLinkBatchRunner(store)
    receipt = runner.new_receipt(_key(store), page_size=3, candidate_limit=8, claim_token="c" * 64)
    complete = runner.run(receipt)
    assert complete is not None
    return store, corpus, complete


def test_cross_source_link_requires_stable_key_or_operator_decision_never_fuzzy_merge() -> None:
    store, _corpus, receipt = _run_corpus()
    proposals = store.identity_link_proposals(receipt.batch_id)
    automatic = [row for row in proposals if row.state is IdentityLinkOutcomeState.linked]
    assert len(automatic) == 1
    assert automatic[0].evidence.evidence_class is IdentityLinkEvidenceClass.stable_shared_key
    assert all(
        row.state is IdentityLinkOutcomeState.held for row in proposals if row not in automatic
    )
    seasonal = next(
        hold
        for hold in store.open_identity_link_holds()
        if hold.evidence_class is IdentityLinkEvidenceClass.seasonal_remint
    )
    resolution = build_identity_link_resolution(
        hold_id=seasonal.hold_id,
        decision="same_person",
        authority="operator",
        decided_by="operator-reviewer",
        reason="fixture truth review",
        decided_at=datetime.now(tz=UTC),
    )
    assert store.resolve_identity_link_hold(resolution) == resolution
    with pytest.raises(ValidationError, match="non-whitespace"):
        build_identity_link_resolution(
            hold_id=seasonal.hold_id,
            decision="same_person",
            decided_by="operator-reviewer",
            reason="   ",
            decided_at=datetime.now(tz=UTC),
        )


def test_batch_linking_is_resumable_idempotent_and_bounded_in_memory() -> None:
    store = InMemoryStore()
    records = []
    now = datetime.now(tz=UTC) - timedelta(hours=1)
    for index in range(10_000):
        token_hash = identity_link_checksum(["bounded", index])
        for source_id, source_class in (
            (SYNTHETIC_LEFT_SOURCE, "crm"),
            (SYNTHETIC_RIGHT_SOURCE, "pos"),
        ):
            records.append(
                build_identity_link_record(
                    source_id=source_id,
                    source_class=source_class,
                    evidence_scope=EvidenceScope.fixture,
                    origin_class=OriginClass.synthetic,
                    subject_node_id=f"subject-{source_id}-{index}",
                    canonical_revision_id=f"revision-{source_id}-{index}",
                    provisional_person_id=f"person-{source_id}-{index}",
                    provisional_household_id=f"household-{source_id}-{index}",
                    effective_at=now,
                    observed_at=now,
                    tokens=(
                        IdentityLinkToken(
                            kind=IdentityLinkTokenKind.stable_shared_key,
                            token_hash=token_hash,
                            authoritative=True,
                            authority_ref="synthetic-authority:bounded:v1",
                        ),
                    ),
                )
            )
    _install_canonical_records(store, records)
    key = _key(store, cutoff=now + timedelta(hours=2))

    def expired_clock() -> datetime:
        return now

    partial_runner = IdentityLinkBatchRunner(store, clock=expired_clock, lease_seconds=1)
    first = partial_runner.new_receipt(key, page_size=127, candidate_limit=4, claim_token="d" * 64)
    partial = partial_runner.run(first, max_pages=3)
    assert partial is not None and partial.processed_count == 381
    resumed_runner = IdentityLinkBatchRunner(store)
    resumed_claim = resumed_runner.new_receipt(
        key, page_size=127, candidate_limit=4, claim_token="e" * 64
    )
    complete = resumed_runner.run(resumed_claim)
    assert complete is not None and complete.processed_count == 10_000
    assert complete.linked_count == 10_000
    assert complete.peak_page_records <= 127
    assert complete.peak_candidates_per_record <= 5
    proposal_count = len(store.identity_link_proposals(complete.batch_id))
    replay = resumed_runner.run(resumed_claim)
    assert replay == complete
    assert len(store.identity_link_proposals(complete.batch_id)) == proposal_count


def test_seasonal_id_remint_yields_holds_not_duplicate_households_or_silent_merges() -> None:
    store = InMemoryStore()
    corpus = adversarial_synthetic_identity_corpus()
    _install_canonical_records(store, corpus.records)
    households_before = dict(store.households)
    runner = IdentityLinkBatchRunner(store)
    receipt = runner.run(
        runner.new_receipt(_key(store), page_size=20, candidate_limit=8, claim_token="f" * 64)
    )
    assert receipt is not None
    seasonal = [
        row
        for row in store.identity_link_proposals(receipt.batch_id)
        if row.evidence.evidence_class is IdentityLinkEvidenceClass.seasonal_remint
    ]
    assert seasonal and all(row.state is IdentityLinkOutcomeState.held for row in seasonal)
    assert store.households == households_before


def test_name_change_and_household_reshuffle_produce_evidence_backed_candidates() -> None:
    store, _corpus, receipt = _run_corpus()
    proposals = store.identity_link_proposals(receipt.batch_id)
    classes = {row.evidence.evidence_class for row in proposals}
    assert IdentityLinkEvidenceClass.name_change_household in classes
    assert IdentityLinkEvidenceClass.household_reshuffle in classes
    for row in proposals:
        if row.evidence.evidence_class in {
            IdentityLinkEvidenceClass.name_change_household,
            IdentityLinkEvidenceClass.household_reshuffle,
        }:
            assert row.evidence.matched_tokens
            assert all(len(token.token_hash) == 64 for token in row.evidence.matched_tokens)


def test_ambiguous_hold_classes_cannot_be_bulk_resolved() -> None:
    store, _corpus, _receipt = _run_corpus()
    with pytest.raises(ValueError, match="cannot be bulk-resolved"):
        store.bulk_resolve_identity_link_holds(
            IdentityLinkEvidenceClass.same_name_catchment,
            decision="same_person",
            actor="operator",
        )


def test_link_metrics_report_per_class_precision_against_synthetic_truth() -> None:
    store, corpus, receipt = _run_corpus()
    metrics = calculate_identity_link_metrics(
        receipt,
        store.identity_link_proposals(receipt.batch_id),
        store.identity_link_records_for_batch(receipt.key),
        corpus.truth,
    )
    by_class = {row.evidence_class: row for row in metrics.per_class}
    assert metrics.total == 9
    assert metrics.linked == 1 and metrics.held == 8 and metrics.unlinkable == 0
    assert by_class[IdentityLinkEvidenceClass.stable_shared_key].precision == 1
    assert by_class[IdentityLinkEvidenceClass.exact_contact].precision == 0.5
    assert by_class[IdentityLinkEvidenceClass.duplicate_guest].precision == 0.5
    assert by_class[IdentityLinkEvidenceClass.same_name_catchment].precision == 0
    assert all(
        name in corpus.scenario_names
        for name in (
            "seasonal-id-remint",
            "email-churn",
            "marriage-name-change",
            "household-reshuffle",
            "comp-employee-account",
            "duplicate-guest-records",
            "shared-family-email",
            "same-name-catchment",
        )
    )


def test_proposal_rows_carry_tokenized_values_and_never_raw_identifiers() -> None:
    store, _corpus, receipt = _run_corpus()
    rendered = json.dumps(
        [row.model_dump(mode="json") for row in store.identity_link_proposals(receipt.batch_id)],
        sort_keys=True,
    )
    assert "@" not in rendered
    assert "+1" not in rendered
    assert all(
        len(token.token_hash) == 64
        for proposal in store.identity_link_proposals(receipt.batch_id)
        for token in proposal.evidence.matched_tokens
    )


def test_no_combination_of_weak_evidence_reaches_merge_authority() -> None:
    store, _corpus, receipt = _run_corpus()
    proposals = store.identity_link_proposals(receipt.batch_id)
    assert all(
        proposal.state is IdentityLinkOutcomeState.held and proposal.authority is None
        for proposal in proposals
        if proposal.evidence.evidence_class is not IdentityLinkEvidenceClass.stable_shared_key
    )


def test_shared_family_email_demotes_email_evidence_to_moderate() -> None:
    store, _corpus, receipt = _run_corpus()
    shared = [
        row
        for row in store.identity_link_proposals(receipt.batch_id)
        if row.evidence.evidence_class is IdentityLinkEvidenceClass.shared_family_contact
    ]
    assert shared
    assert all(row.evidence.strength is IdentityLinkStrength.moderate for row in shared)
    assert all(row.state is IdentityLinkOutcomeState.held for row in shared)


def test_same_name_pair_in_catchment_yields_ambiguous_never_a_candidate_merge() -> None:
    store, _corpus, receipt = _run_corpus()
    same_name = [
        row
        for row in store.identity_link_proposals(receipt.batch_id)
        if row.evidence.evidence_class is IdentityLinkEvidenceClass.same_name_catchment
    ]
    assert same_name
    assert all(row.evidence.strength is IdentityLinkStrength.ambiguous for row in same_name)
    assert all(row.state is IdentityLinkOutcomeState.held for row in same_name)


def test_exact_key_merge_requires_a_current_source_identity_decision_reference() -> None:
    with pytest.raises(ValidationError, match="explicit reviewed authority"):
        IdentityLinkToken(
            kind=IdentityLinkTokenKind.stable_shared_key,
            token_hash="1" * 64,
            authoritative=True,
        )
    with pytest.raises(ValidationError, match="explicit reviewed authority"):
        IdentityLinkToken(
            kind=IdentityLinkTokenKind.stable_shared_key,
            token_hash="1" * 64,
            authoritative=False,
            authority_ref="decision:retired",
        )


def test_fixture_and_shadow_proposals_cannot_touch_production_effects() -> None:
    store = InMemoryStore()
    corpus = adversarial_synthetic_identity_corpus()
    _install_canonical_records(store, corpus.records)
    effects_before = (
        dict(store.households),
        tuple(store.queue),
        dict(store.renders),
        dict(store.delivery_claims),
        tuple(store.scores),
    )
    runner = IdentityLinkBatchRunner(store)
    result = runner.run(
        runner.new_receipt(_key(store), page_size=3, candidate_limit=8, claim_token="7" * 64)
    )
    assert result is not None
    assert (
        dict(store.households),
        tuple(store.queue),
        dict(store.renders),
        dict(store.delivery_claims),
        tuple(store.scores),
    ) == effects_before


def test_identity_link_qa_sampling_is_repeatable_and_class_scoped() -> None:
    store, _corpus, _receipt = _run_corpus()
    first = store.sample_identity_link_holds(
        IdentityLinkEvidenceClass.exact_contact, seed="review-seed", limit=2
    )
    second = store.sample_identity_link_holds(
        IdentityLinkEvidenceClass.exact_contact, seed="review-seed", limit=2
    )
    assert first == second
    assert first
    assert all(row.evidence_class is IdentityLinkEvidenceClass.exact_contact for row in first)
