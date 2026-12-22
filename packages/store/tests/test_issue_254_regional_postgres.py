"""Issue #254 — the regional query column and its rails, in Postgres.

Migration 0065 added one query column and three CHECKs; migration 0011 (ADR-0029) dropped
the no-address CHECK, because a street address is admissible content now. The checks below
are the ones the contract cannot make on its own: they hold against raw SQL that goes past
the API, which is where an ownership record would eventually lose the names its whole
meaning rests on.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mip_contracts.domain import Person
from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    PersonKind,
    ResearchClaimState,
)
from mip_contracts.evidence import EvidenceRecord, EvidenceSubjectAttribution, new_evidence_record
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.regional import RegionalTieBasis, RegionalTieSubtype, regional_tie_detail
from mip_contracts.regional_projection import (
    candidate_slot_for_tie,
    embeddedness_events,
    profiles_grounded_by,
    regional_ties,
)
from mip_contracts.roles import RoleRecordSubtype, role_detail

HH = HouseholdId("hh-issue-254")
RUN = RunId("run-issue-254")
FREDERICK = PersonId("person-254-frederick")
NELL = PersonId("person-254-nell")

CLAIM = (
    "Larkspur County's 2022 tentative assessment roll lists Osgood Frederick and "
    "Osgood Nell as co-owners of a one-family residence in Alderbrook."
)
ROLL = "https://example.org/source-6c7204b0"


def _seed(store) -> None:
    store.create_household(
        HH,
        "Regional tie household",
        people=[
            Person(
                person_id=FREDERICK,
                household_id=HH,
                full_name="Frederick Osgood",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=NELL,
                household_id=HH,
                full_name="Nell Osgood",
                kind=PersonKind.household_member,
            ),
        ],
    )


def _parcel_detail(
    *,
    subtype: RegionalTieSubtype = RegionalTieSubtype.owned_residential_property,
    region_label: str = "Alderbrook, NY",
    in_target: bool = True,
    basis: RegionalTieBasis = RegionalTieBasis.public_instrument,
    holders: tuple[str, ...] = ("Osgood Frederick", "Osgood Nell"),
    parcel_identifier: str | None = "150.00-1-23",
):
    return regional_tie_detail(
        subtype=subtype,
        region_label=region_label,
        in_target_region=in_target,
        tie_basis=basis,
        parcel_identifier=parcel_identifier,
        ownership_named_holders=holders,
    )


def _record(
    claim_id: str,
    *,
    detail=None,
    attribution: EvidenceSubjectAttribution = EvidenceSubjectAttribution.household,
    person_id: PersonId | None = None,
    event_key: str | None = None,
    claim: str = CLAIM,
) -> EvidenceRecord:
    record = new_evidence_record(
        household_id=HH,
        run_id=RUN,
        claim_id=ClaimId(claim_id),
        category=ClaimCategory.regional,
        claim=claim,
        source_url=ROLL,
        source_date=date(2026, 4, 1),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.medium,
        candidate_slot="regional_property_tie",
        attachment_reason="named_slot_semantic_mismatch",
        subject_attribution=attribution,
        person_id=person_id,
        detail=_parcel_detail() if detail is None else detail,
    )
    return record.model_copy(update={"underlying_event_key": event_key})


def _insert(raw_conn, record: EvidenceRecord, *, region_key: str | None, document) -> None:
    raw_conn.execute(
        """
        INSERT INTO research_evidence_record (
            record_id, household_id, category, run_id, claim_id, record_kind,
            record_subtype, region_key, temporal_status, subject_attribution,
            scoring_eligibility, resolution_state, recorded_at, document
        ) VALUES (
            %s, %s, 'regional'::claim_category, %s, %s, 'assertion', %s, %s, %s,
            %s, 'non_scoring', 'unresolved', %s, %s
        )
        """,
        (
            record.record_id,
            HH,
            RUN,
            record.claim_id,
            document.get("detail", {}).get("subtype") if document.get("detail") else None,
            region_key,
            record.temporal_status.value,
            record.subject_attribution.value,
            datetime.now(UTC),
            Jsonb(document),
        ),
    )


def test_a_regional_record_persists_its_region_and_reads_back_whole(pg_store) -> None:
    _seed(pg_store)
    record = _record("claim-parcel", event_key="event-alderbrook-residence-2026")
    pg_store.append_evidence_record(record)

    [stored] = pg_store.evidence_records_for(HH)
    assert stored.detail == record.detail, "the regional payload did not round-trip"
    assert stored.person_id is None, "a joint instrument attaches to the household"
    assert stored.subject_attribution is EvidenceSubjectAttribution.household

    row = pg_store._conn.execute(
        "SELECT record_subtype, region_key FROM research_evidence_record WHERE record_id = %s",
        (record.record_id,),
    ).fetchone()
    assert row["record_subtype"] == "owned_residential_property"
    assert row["region_key"] == "alderbrook-ny", "the query column mirrors the document"

    # And the read-side projection works over what came out of the database, not only over
    # what went in: the joint deed grounds each named holder's profile, once.
    stored_records = pg_store.evidence_records_for(HH)
    assert profiles_grounded_by(stored, {FREDERICK: "Frederick Osgood", NELL: "Nell Osgood"}) == (
        FREDERICK,
        NELL,
    )
    assert embeddedness_events(stored_records) == ("event-alderbrook-residence-2026",)
    [entry] = regional_ties(stored_records)
    assert entry.candidate_slot == "regional_property_tie"
    assert entry.region_key == "alderbrook-ny"


def test_a_role_record_leaves_the_region_column_null(pg_store) -> None:
    """The two domains share one union and one row, and neither claims the other's column."""
    _seed(pg_store)
    role = _record(
        "claim-role",
        claim="Hadley Paperworks's site lists him as Executive Chairman.",
        attribution=EvidenceSubjectAttribution.primary_person,
        person_id=FREDERICK,
        detail=role_detail(
            subtype=RoleRecordSubtype.executive_role,
            organization_name="Hadley Paperworks",
            role_title="Executive Chairman",
        ),
    )
    pg_store.append_evidence_record(role)
    row = pg_store._conn.execute(
        "SELECT record_subtype, region_key FROM research_evidence_record WHERE record_id = %s",
        (role.record_id,),
    ).fetchone()
    assert row["record_subtype"] == "executive_role"
    assert row["region_key"] is None


def test_raw_sql_cannot_drift_the_region_column_from_the_document(pg_store, raw_conn) -> None:
    _seed(pg_store)
    record = _record("claim-drift")
    with pytest.raises(psycopg.errors.CheckViolation, match="region_agrees"):
        _insert(
            raw_conn,
            record,
            region_key="larkspur-county-ny",
            document=record.model_dump(mode="json"),
        )


def test_raw_sql_cannot_store_an_ownership_tie_with_no_named_holders(pg_store, raw_conn) -> None:
    """ADR-0022 §3: a deed whose holders were dropped cannot be asked whose it is."""
    _seed(pg_store)
    record = _record("claim-nameless")
    document = record.model_dump(mode="json")
    document["detail"]["ownership_named_holders"] = []
    with pytest.raises(psycopg.errors.CheckViolation, match="names_its_holders"):
        _insert(raw_conn, record, region_key="alderbrook-ny", document=document)


def test_the_scoring_column_still_refuses_the_one_scoring_marked_claim(pg_store, raw_conn) -> None:
    """Spec Ground Rule 8: `scoring_eligibility` keeps its 0058 CHECK; #259 is the gate."""
    _seed(pg_store)
    record = _record("claim-scoring")
    document = record.model_dump(mode="json")
    document["scoring_eligibility"] = "scoring_candidate"
    with pytest.raises(psycopg.errors.CheckViolation):
        raw_conn.execute(
            """
            INSERT INTO research_evidence_record (
                record_id, household_id, category, run_id, claim_id, record_kind,
                record_subtype, region_key, temporal_status, subject_attribution,
                scoring_eligibility, resolution_state, recorded_at, document
            ) VALUES (
                %s, %s, 'regional'::claim_category, %s, %s, 'assertion',
                'owned_residential_property', 'alderbrook-ny', %s, 'household',
                'scoring_candidate', 'unresolved', %s, %s
            )
            """,
            (
                record.record_id,
                HH,
                RUN,
                record.claim_id,
                record.temporal_status.value,
                datetime.now(UTC),
                Jsonb(document),
            ),
        )


def test_a_relatives_regional_record_attaches_to_no_profile(pg_store) -> None:
    """Spec §5.2 / §6.2 at the store boundary, under 0064's attachment CHECK."""
    _seed(pg_store)
    parents = _record(
        "claim-parents",
        claim=(
            "The 2012 Larkspur County assessment roll lists Stanley and Miriam V. Thornbury as "
            "owners of a 6-acre one-family residential parcel in Alderbrook."
        ),
        attribution=EvidenceSubjectAttribution.parent,
        detail=_parcel_detail(
            subtype=RegionalTieSubtype.relative_regional_connection,
            holders=("Stanley Thornbury", "Miriam V. Thornbury"),
            parcel_identifier=None,
        ),
    )
    pg_store.append_evidence_record(parents)
    [stored] = pg_store.evidence_records_for(HH)
    assert stored.person_id is None
    assert stored.subject_attribution is EvidenceSubjectAttribution.parent
    assert stored.detail is not None
    assert candidate_slot_for_tie(stored.detail) is None

    # And the profile attachment CHECK from 0064 covers this domain unchanged: a relative's
    # record cannot be pinned to an adult's profile even through the contract.
    with pytest.raises(ValueError, match="primary_person"):
        EvidenceRecord.model_validate({**parents.model_dump(), "person_id": FREDERICK})
