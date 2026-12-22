from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from mip_contracts.contact import (
    ContactAnchor,
    ContactKind,
    ContactRecordDetail,
    ContactSourceKind,
    contact_fields_for,
    normalize_contact,
)
from mip_contracts.domain import Fact, Person
from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    PersonKind,
    ResearchClaimState,
    SourceKind,
)
from mip_contracts.evidence import (
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    new_evidence_record,
)
from mip_contracts.ids import ClaimId, FactId, HouseholdId, PersonId, RunId
from mip_contracts.seed_identity import project_seed_identity_attributes

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
HH = HouseholdId("hh-contact")
PERSON = PersonId("person-contact")


def _person(person_id: PersonId = PERSON, household_id: HouseholdId = HH) -> Person:
    return Person(
        person_id=person_id,
        household_id=household_id,
        full_name="Dana Vale",
        kind=PersonKind.candidate,
    )


def _fact(**changes: object) -> Fact:
    values: dict[str, object] = {
        "fact_id": FactId("fact-contact"),
        "person_id": PERSON,
        "household_id": HH,
        "category": "identity.email",
        "body": {"value": "Dana@Example.org", "label": "work"},
        "source_kind": SourceKind.operator_seed,
        "source_ref": "seed:person.yaml",
        "source_date": date(2026, 9, 1),
        "date_status": DateStatus.dated,
        "created_by": "operator",
        "valid_from": NOW,
        "retrieved_at": NOW,
    }
    values.update(changes)
    return Fact.model_validate(values)


def _record(**changes: object):
    values: dict[str, object] = {
        "household_id": HH,
        "person_id": PERSON,
        "run_id": RunId("run-contact"),
        "claim_id": ClaimId("claim-contact"),
        "category": ClaimCategory.contact,
        "claim": "The firm bio lists 202-555-0142.",
        "source_url": "https://example.org/bio",
        "source_date": date(2026, 8, 1),
        "date_status": DateStatus.dated,
        "state": ResearchClaimState.CONFIRMED,
        "confidence": ClaimConfidence.high,
        "attachment_reason": "no_open_slot_for_category",
        "subject_attribution": EvidenceSubjectAttribution.primary_person,
        "detail": ContactRecordDetail(
            kind=ContactKind.phone,
            value="202-555-0142",
            value_norm="+12025550142",
            label="office",
        ),
        "recorded_at": NOW,
    }
    values.update(changes)
    return new_evidence_record(**values)


def test_contact_fixture_typing_round_trip() -> None:
    fixture = json.loads((Path(__file__).parent / "fixtures" / "contact_points.json").read_text())
    for row in fixture:
        if row["types_as"] is None:
            with pytest.raises(ValueError):
                normalize_contact(ContactKind(row["kind"]), row["value"])
        else:
            assert normalize_contact(ContactKind(row["kind"]), row["value"]) == row["types_as"]


def test_contact_record_detail_requires_detector_shape_and_normalization() -> None:
    assert (
        ContactRecordDetail(
            kind=ContactKind.email,
            value="Dana@Example.org",
            value_norm="dana@example.org",
        ).value_norm
        == "dana@example.org"
    )
    with pytest.raises(ValidationError, match="recognized email"):
        ContactRecordDetail(kind="email", value="dana at example dot org", value_norm="x")


def test_contact_fields_union_effective_facts_and_evidence_in_stable_order() -> None:
    superseded = _fact(fact_id=FactId("fact-old"), valid_to=NOW)
    rows = contact_fields_for([_person()], [superseded, _fact()], [_record()])
    assert [(row.kind, row.source_kind) for row in rows] == [
        (ContactKind.email, ContactSourceKind.operator_seed),
        (ContactKind.phone, ContactSourceKind.research),
    ]
    assert rows == contact_fields_for([_person()], [_fact(), superseded], [_record()])


def test_contact_projection_refuses_cross_subject_and_unprovenanced_rows() -> None:
    other_hh = HouseholdId("hh-other")
    other_person = PersonId("person-other")
    unrelated = _fact(person_id=other_person, household_id=other_hh)
    missing_provenance = _fact(source_ref=None)
    unrelated_record = _record(household_id=other_hh, person_id=other_person)
    assert (
        contact_fields_for([_person()], [unrelated, missing_provenance], [unrelated_record]) == ()
    )


def test_contact_projection_checks_exact_person_household_ownership() -> None:
    other_hh = HouseholdId("hh-other")
    other_person = PersonId("person-other")
    people = [_person(), _person(other_person, other_hh)]
    cross_attached = _record(household_id=other_hh, person_id=PERSON)
    assert contact_fields_for(people, [], [cross_attached]) == ()


def test_unrelated_superseder_cannot_hide_an_effective_contact() -> None:
    other_hh = HouseholdId("hh-other")
    other_person = PersonId("person-other")
    current = _record()
    unrelated_superseder = _record(
        household_id=other_hh,
        person_id=other_person,
        run_id=RunId("run-other"),
        claim_id=ClaimId("claim-other"),
    ).model_copy(update={"supersedes_record_id": current.record_id})
    rows = contact_fields_for(
        [_person(), _person(other_person, other_hh)], [], [current, unrelated_superseder]
    )
    assert {row.source_ref for row in rows} == {"claim-contact", "claim-other"}


def test_current_contact_projection_omits_contradicted_disputed_and_historical_records() -> None:
    contradicted = _record(
        run_id=RunId("run-contradicted"),
        claim_id=ClaimId("claim-contradicted"),
        state=ResearchClaimState.CONTRADICTED,
        temporal_status=EvidenceTemporalStatus.contradicted,
    )
    disputed = _record(run_id=RunId("run-disputed"), claim_id=ClaimId("claim-disputed")).model_copy(
        update={"disputed_field": "value"}
    )
    historical = _record(
        run_id=RunId("run-historical"),
        claim_id=ClaimId("claim-historical"),
        temporal_status=EvidenceTemporalStatus.historical,
    )
    assert contact_fields_for([_person()], [], [contradicted, disputed, historical]) == ()


def test_seed_phone_projection_round_trips_into_a_contact_anchor() -> None:
    fact = _fact(category="identity.phone", body={"value": "(202) 555-0142"})
    projected = project_seed_identity_attributes([_person()], [fact])
    anchor = ContactAnchor(ContactKind.phone, projected["phone"])
    assert normalize_contact(anchor.kind, anchor.value) == "+12025550142"


def test_contact_category_record_requires_typed_detail() -> None:
    with pytest.raises(ValidationError, match="ContactRecordDetail"):
        _record(detail=None)
