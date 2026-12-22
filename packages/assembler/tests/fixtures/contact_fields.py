"""Typed contact fields used by the render-policy handoff tests."""

from __future__ import annotations

from datetime import UTC, date, datetime

from mip_contracts.contact import (
    ContactField,
    ContactKind,
    ContactRecordDetail,
    ContactSourceKind,
    contact_fields_for,
    normalize_contact,
)
from mip_contracts.domain import Person
from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    PersonKind,
    ResearchClaimState,
)
from mip_contracts.evidence import EvidenceSubjectAttribution, new_evidence_record
from mip_contracts.ids import ClaimId, EvidenceRecordId, HouseholdId, PersonId, RunId

HOUSEHOLD = HouseholdId("household-render-contact")
PERSON = PersonId("person-render-contact")
SPOUSE = PersonId("person-render-spouse")
RECORDED_AT = datetime(2026, 9, 1, 12, tzinfo=UTC)


def _field(
    kind: ContactKind,
    value: str,
    *,
    source_ref: str,
    label: str,
    attribution: EvidenceSubjectAttribution = EvidenceSubjectAttribution.primary_person,
    person_id: PersonId = PERSON,
) -> ContactField:
    return ContactField(
        kind=kind,
        value=value,
        value_norm=normalize_contact(kind, value),
        label=label,
        person_id=person_id,
        household_id=HOUSEHOLD,
        source_kind=ContactSourceKind.research,
        source_ref=source_ref,
        source_url=f"https://example.org/{source_ref}",
        source_date=date(2026, 8, 31),
        attribution=attribution,
        recorded_at=RECORDED_AT,
    )


SOURCED_PHONE = _field(
    ContactKind.phone,
    "202-555-0142",
    source_ref="claim-phone",
    label="office",
)
SOURCED_EMAIL = _field(
    ContactKind.email,
    "dana@example.org",
    source_ref="claim-email",
    label="work",
)
SUPERSEDED_EMAIL = _field(
    ContactKind.email,
    "old@example.org",
    source_ref="claim-email-superseded",
    label="former work",
)
REPLACEMENT_EMAIL = _field(
    ContactKind.email,
    "new@example.org",
    source_ref="claim-email-replacement",
    label="current work",
)
SPOUSE_PHONE = _field(
    ContactKind.phone,
    "212-555-0188",
    source_ref="claim-spouse-phone",
    label="spouse",
    attribution=EvidenceSubjectAttribution.spouse,
    person_id=SPOUSE,
)


def _contact_record(
    claim_id: str,
    value: str,
    *,
    supersedes_record_id: EvidenceRecordId | None = None,
):
    record = new_evidence_record(
        household_id=HOUSEHOLD,
        person_id=PERSON,
        run_id=RunId(f"run-{claim_id}"),
        claim_id=ClaimId(claim_id),
        category=ClaimCategory.contact,
        claim=f"The firm directory lists {value}.",
        source_url=f"https://example.org/{claim_id}",
        source_date=date(2026, 8, 31),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        attachment_reason="no_open_slot_for_category",
        subject_attribution=EvidenceSubjectAttribution.primary_person,
        detail=ContactRecordDetail(
            kind=ContactKind.email,
            value=value,
            value_norm=normalize_contact(ContactKind.email, value),
            label="work",
        ),
        recorded_at=RECORDED_AT,
    )
    if supersedes_record_id is not None:
        record = record.model_copy(update={"supersedes_record_id": supersedes_record_id})
    return record


SUPERSEDED_EMAIL_RECORD = _contact_record("claim-email-old", SUPERSEDED_EMAIL.value)
REPLACEMENT_EMAIL_RECORD = _contact_record(
    "claim-email-replacement",
    REPLACEMENT_EMAIL.value,
    supersedes_record_id=SUPERSEDED_EMAIL_RECORD.record_id,
)
CONTACT_SOURCE_RECORDS = (SUPERSEDED_EMAIL_RECORD, REPLACEMENT_EMAIL_RECORD)
CONTACT_FIELDS = (SOURCED_PHONE, SOURCED_EMAIL, REPLACEMENT_EMAIL, SPOUSE_PHONE)


def effective_contact_fields_from_fixture() -> tuple[ContactField, ...]:
    people = (
        Person(
            person_id=PERSON,
            household_id=HOUSEHOLD,
            full_name="Dana Vale",
            kind=PersonKind.candidate,
        ),
        Person(
            person_id=SPOUSE,
            household_id=HOUSEHOLD,
            full_name="Morgan Vale",
            kind=PersonKind.household_member,
        ),
    )
    return contact_fields_for(people, [], CONTACT_SOURCE_RECORDS)


__all__ = [
    "CONTACT_FIELDS",
    "HOUSEHOLD",
    "PERSON",
    "REPLACEMENT_EMAIL",
    "REPLACEMENT_EMAIL_RECORD",
    "SOURCED_EMAIL",
    "SOURCED_PHONE",
    "SPOUSE_PHONE",
    "SUPERSEDED_EMAIL",
    "SUPERSEDED_EMAIL_RECORD",
    "CONTACT_SOURCE_RECORDS",
    "SPOUSE",
    "effective_contact_fields_from_fixture",
]
