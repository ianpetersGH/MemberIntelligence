"""Deterministic adversarial Phase 8.15 fixture corpus.

Raw values in this module are synthetic generator inputs only.  Returned records contain hashes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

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
    IdentityLinkEvidenceClass,
    IdentityLinkRecord,
    IdentityLinkToken,
    IdentityLinkTokenKind,
    SyntheticIdentityTruth,
    build_identity_link_record,
    identity_link_checksum,
)
from mip_contracts.source_chassis import EvidenceScope

SYNTHETIC_LEFT_SOURCE = "synthetic-crm"
SYNTHETIC_RIGHT_SOURCE = "synthetic-retail"
SYNTHETIC_AT = datetime(2026, 8, 8, 12, tzinfo=UTC)


@dataclass(frozen=True)
class SyntheticIdentityLinkCorpus:
    records: tuple[IdentityLinkRecord, ...]
    truth: tuple[SyntheticIdentityTruth, ...]
    scenario_names: tuple[str, ...]


def _hash(kind: IdentityLinkTokenKind, value: str) -> str:
    return identity_link_checksum(["phase815-synthetic", kind.value, value])


def _tokens(**values: str) -> tuple[IdentityLinkToken, ...]:
    rows: list[IdentityLinkToken] = []
    for raw_kind, value in values.items():
        kind = IdentityLinkTokenKind(raw_kind)
        rows.append(
            IdentityLinkToken(
                kind=kind,
                token_hash=_hash(kind, value),
                authoritative=kind is IdentityLinkTokenKind.stable_shared_key,
                authority_ref=(
                    "synthetic-authority:shared-member-id:v1"
                    if kind is IdentityLinkTokenKind.stable_shared_key
                    else None
                ),
            )
        )
    return tuple(sorted(rows, key=lambda row: (row.kind.value, row.token_hash)))


def _record(
    source: str,
    label: str,
    *,
    source_class: str,
    tokens: tuple[IdentityLinkToken, ...],
) -> IdentityLinkRecord:
    return build_identity_link_record(
        source_id=source,
        source_class=source_class,
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        subject_node_id=f"synthetic-subject-{source}-{label}",
        canonical_revision_id=f"synthetic-revision-{source}-{label}",
        provisional_person_id=f"synthetic-person-{source}-{label}",
        provisional_household_id=f"synthetic-household-{source}-{label}",
        effective_at=SYNTHETIC_AT,
        observed_at=SYNTHETIC_AT,
        tokens=tokens,
    )


def adversarial_synthetic_identity_corpus() -> SyntheticIdentityLinkCorpus:
    """Return all predicted failure shapes plus one uniquely authoritative control."""
    definitions = (
        (
            "stable-control",
            "truth-stable",
            IdentityLinkEvidenceClass.stable_shared_key,
            _tokens(stable_shared_key="member-100", name="stable person"),
            _tokens(stable_shared_key="member-100", name="stable person"),
            "truth-stable",
        ),
        (
            "seasonal-id-remint",
            "truth-seasonal",
            IdentityLinkEvidenceClass.seasonal_remint,
            _tokens(name="seasonal guest", email="seasonal@example.test", season="2025"),
            _tokens(name="seasonal guest", email="seasonal@example.test", season="2026"),
            "truth-seasonal",
        ),
        (
            "email-churn",
            "truth-email-churn",
            IdentityLinkEvidenceClass.exact_contact,
            _tokens(
                name="email churn",
                phone="5550001",
                household="household-email-churn",
                email="old@example.test",
            ),
            _tokens(
                name="email churn",
                phone="5550001",
                household="household-email-churn",
                email="new@example.test",
            ),
            "truth-email-churn",
        ),
        (
            "marriage-name-change",
            "truth-marriage",
            IdentityLinkEvidenceClass.name_change_household,
            _tokens(name="alex old", phone="5550002", household="household-marriage"),
            _tokens(name="alex new", phone="5550002", household="household-marriage"),
            "truth-marriage",
        ),
        (
            "household-reshuffle",
            "truth-reshuffle",
            IdentityLinkEvidenceClass.household_reshuffle,
            _tokens(name="casey reshape", phone="5550003", household="household-old"),
            _tokens(name="casey reshape", phone="5550003", household="household-new"),
            "truth-reshuffle",
        ),
        (
            "comp-employee-account",
            "truth-comp-left",
            IdentityLinkEvidenceClass.exact_contact,
            _tokens(name="comp account", email="comp@example.test", phone="5550004"),
            _tokens(name="comp account", email="comp@example.test", phone="5550004"),
            "truth-employee-right",
        ),
        (
            "shared-family-email",
            "truth-family-left",
            IdentityLinkEvidenceClass.shared_family_contact,
            _tokens(name="family one", email="family@example.test", household="family-one"),
            _tokens(name="family two", email="family@example.test", household="family-two"),
            "truth-family-right",
        ),
        (
            "same-name-catchment",
            "truth-same-name-left",
            IdentityLinkEvidenceClass.same_name_catchment,
            _tokens(name="sam common", municipality="alderbrook", household="sam-one"),
            _tokens(name="sam common", municipality="alderbrook", household="sam-two"),
            "truth-same-name-right",
        ),
    )
    records: list[IdentityLinkRecord] = []
    truth: list[SyntheticIdentityTruth] = []
    scenarios: list[str] = []
    for label, left_truth, expected, left_tokens, right_tokens, right_truth in definitions:
        left = _record(
            SYNTHETIC_LEFT_SOURCE,
            label,
            source_class="crm",
            tokens=left_tokens,
        )
        right = _record(
            SYNTHETIC_RIGHT_SOURCE,
            label,
            source_class="pos",
            tokens=right_tokens,
        )
        records.extend((left, right))
        truth.extend(
            (
                SyntheticIdentityTruth(
                    record_id=left.record_id,
                    truth_entity_id=left_truth,
                    expected_class=expected,
                ),
                SyntheticIdentityTruth(record_id=right.record_id, truth_entity_id=right_truth),
            )
        )
        scenarios.append(label)

    # Duplicate guest records deliberately collide on the stable authority token.  Neither
    # may link automatically even though one is the true entity.
    duplicate_left = _record(
        SYNTHETIC_LEFT_SOURCE,
        "duplicate-guest",
        source_class="crm",
        tokens=_tokens(stable_shared_key="member-duplicate", name="duplicate guest"),
    )
    duplicate_right = _record(
        SYNTHETIC_RIGHT_SOURCE,
        "duplicate-guest-a",
        source_class="pos",
        tokens=_tokens(stable_shared_key="member-duplicate", name="duplicate guest"),
    )
    duplicate_other = _record(
        SYNTHETIC_RIGHT_SOURCE,
        "duplicate-guest-b",
        source_class="pos",
        tokens=_tokens(stable_shared_key="member-duplicate", name="duplicate guest"),
    )
    records.extend((duplicate_left, duplicate_right, duplicate_other))
    truth.extend(
        (
            SyntheticIdentityTruth(
                record_id=duplicate_left.record_id,
                truth_entity_id="truth-duplicate",
                expected_class=IdentityLinkEvidenceClass.duplicate_guest,
            ),
            SyntheticIdentityTruth(
                record_id=duplicate_right.record_id, truth_entity_id="truth-duplicate"
            ),
            SyntheticIdentityTruth(
                record_id=duplicate_other.record_id, truth_entity_id="truth-unrelated-duplicate"
            ),
        )
    )
    scenarios.append("duplicate-guest-records")
    return SyntheticIdentityLinkCorpus(tuple(records), tuple(truth), tuple(scenarios))


def install_adversarial_synthetic_corpus(
    store: object, corpus: SyntheticIdentityLinkCorpus
) -> None:
    """Install fixture provenance into an in-memory store for a mechanics report."""
    state = getattr(store, "_first_party_state", None)
    if state is None:
        raise ValueError("the synthetic mechanics corpus is in-memory fixture evidence only")
    state()
    for ordinal, record in enumerate(corpus.records):
        subject = FirstPartySubjectNode(
            subject_node_id=record.subject_node_id,
            source_id=record.source_id,
            evidence_scope=record.evidence_scope,
            origin_class=record.origin_class,
            source_subject_key=f"phase815-subject-{ordinal}",
            provisional_person_id=record.provisional_person_id,
            provisional_household_id=record.provisional_household_id,
            created_at=record.observed_at,
        )
        body = (
            CanonicalCRMLead(
                logical_source_event_key=f"phase815-event-{ordinal}",
                effective_at=record.effective_at,
                subject_node_id=record.subject_node_id,
                lead_key=f"phase815-lead-{ordinal}",
                received_at=record.observed_at,
            )
            if record.source_class == "crm"
            else CanonicalPOSCustomer(
                logical_source_event_key=f"phase815-event-{ordinal}",
                effective_at=record.effective_at,
                subject_node_id=record.subject_node_id,
                customer_key=f"phase815-customer-{ordinal}",
                age_eligibility=AgeEligibility.adult,
            )
        )
        provenance = FirstPartyProvenance(
            source_id=record.source_id,
            evidence_scope=record.evidence_scope,
            origin_class=record.origin_class,
            replay_id=f"phase815-replay-{ordinal}",
            observation_id=f"phase815-observation-{ordinal}",
            artifact_checksum="a" * 64,
            row_ordinal=ordinal,
            source_record_id=f"phase815-source-record-{ordinal}",
            mapping_id=f"phase815-mapping-{ordinal}",
            mapping_version="v1",
            approved_mapping_checksum="a" * 64,
            binding_id=f"phase815-binding-{ordinal}",
            binding_version="v1",
            binding_checksum="a" * 64,
            canonical_schema_version="v1",
            history_complete=True,
            mapping_approved_at=record.observed_at,
            binding_approved_at=record.observed_at,
            observed_at=record.observed_at,
            effective_at=record.effective_at,
            applied_at=record.observed_at,
            content_checksum="a" * 64,
        )
        store._first_party_subjects[record.subject_node_id] = subject
        store._canonical_revisions[record.canonical_revision_id] = CanonicalEventRevision(
            revision_id=record.canonical_revision_id,
            event_id=f"phase815-canonical-event-{ordinal}",
            body=body,
            provenance=provenance,
            effective_at=record.effective_at,
            observed_at=record.observed_at,
            applied_at=record.observed_at,
            content_checksum="a" * 64,
        )
    store.put_identity_link_records(corpus.records)


__all__ = [
    "SYNTHETIC_AT",
    "SYNTHETIC_LEFT_SOURCE",
    "SYNTHETIC_RIGHT_SOURCE",
    "SyntheticIdentityLinkCorpus",
    "adversarial_synthetic_identity_corpus",
    "install_adversarial_synthetic_corpus",
]
