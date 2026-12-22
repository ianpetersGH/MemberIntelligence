"""Issue #253 — the financial amount surface, in Postgres.

Migration 0066 widened `research_evidence_record` with two columns and three CHECKs. The
assertions below are the ones the contract cannot make on its own: that the query columns
mirror the stored document, and that the ADR-0022 §7 boundary holds against raw SQL past
the API — an entity-attributed record asserting a personal bridge, and a qualifier
asserting the thing it disclaims, are both refused by the table and not only by a
validator.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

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
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceSubjectAttribution,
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
    distinct_financial_events,
    may_be_considered_for_personal_capacity,
    qualifiers_for,
    stated_amounts,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId

HH = HouseholdId("hh-issue-253")
RUN = RunId("run-issue-253")


def _seed(store) -> tuple[PersonId, PersonId]:
    store.create_household(
        HH,
        "Financial evidence household",
        people=[
            Person(
                person_id=PersonId("person-253-a"),
                household_id=HH,
                full_name="Marina Castellan",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=PersonId("person-253-b"),
                household_id=HH,
                full_name="Victor Lindahl",
                kind=PersonKind.household_member,
            ),
        ],
    )
    return PersonId("person-253-a"), PersonId("person-253-b")


def _record(
    claim_id: str,
    *,
    detail: FinancialRecordDetail,
    claim: str = "A trade newsletter reported the firm's assets under management at $310 million.",
    attribution: EvidenceSubjectAttribution = EvidenceSubjectAttribution.firm,
    person_id: PersonId | None = None,
    event_key: str | None = None,
) -> EvidenceRecord:
    record = new_evidence_record(
        household_id=HH,
        run_id=RUN,
        claim_id=ClaimId(claim_id),
        category=ClaimCategory.capacity,
        claim=claim,
        source_url="https://example.org/source-1ca62df2",
        source_date=date(2024, 2, 29),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        candidate_slot="liquidity_event",
        attachment_reason="no_open_slot_for_category",
        subject_attribution=attribution,
        person_id=person_id,
        detail=detail,
        effective_from=detail.period_start,
        effective_to=detail.period_end,
    )
    return record.model_copy(update={"underlying_event_key": event_key})


AUM = financial_detail(
    subtype=FinancialRecordSubtype.assets_under_management,
    entity_name="Tamarack Capital",
    amount_kind=AmountKind.firm,
    amount_precision=AmountPrecision.reported_estimate,
    amount_minor_units=31_000_000_000,
    currency="USD",
)


def test_a_financial_record_persists_its_amount_kind_and_bridge(pg_store) -> None:
    _seed(pg_store)
    record = _record("claim-aum", detail=AUM)
    pg_store.append_evidence_record(record)

    [stored] = pg_store.evidence_records_for(HH)
    assert stored.detail == AUM
    assert isinstance(stored.detail, FinancialRecordDetail)
    assert stored.detail.amount_minor_units == 31_000_000_000

    row = pg_store._conn.execute(
        """SELECT record_subtype, amount_kind, personal_bridge_supported
             FROM research_evidence_record WHERE record_id = %s""",
        (record.record_id,),
    ).fetchone()
    assert row["record_subtype"] == "assets_under_management"
    assert row["amount_kind"] == "firm", "the query column mirrors the document"
    assert row["personal_bridge_supported"] is False


def test_a_quantity_and_a_band_survive_the_json_round_trip_exactly(pg_store) -> None:
    """A share count is a Decimal and a band is a pair; neither may drift through JSONB."""
    castellan, _ = _seed(pg_store)
    shares = _record(
        "claim-shares",
        claim="A 2012 registration statement listed him as beneficially owning 41,000 shares.",
        attribution=EvidenceSubjectAttribution.primary_person,
        person_id=castellan,
        detail=financial_detail(
            subtype=FinancialRecordSubtype.personal_ownership_interest,
            entity_name="Harborlight Exchange Holdings",
            amount_kind=AmountKind.personal,
            quantity=Decimal(41_000),
            quantity_unit="shares",
            personal_bridge_supported=True,
            personal_bridge_basis="listed as beneficially owning 41,000 common shares",
        ),
    )
    band = _record(
        "claim-band",
        claim="Reading Lamp Project's annual report lists her in its $300-$799 supporter tier.",
        attribution=EvidenceSubjectAttribution.primary_person,
        person_id=castellan,
        detail=financial_detail(
            subtype=FinancialRecordSubtype.donor_band,
            entity_name="Reading Lamp Project",
            amount_kind=AmountKind.personal,
            amount_precision=AmountPrecision.band,
            band_low=30_000,
            band_high=79_900,
            currency="USD",
        ),
    )
    for record in (shares, band):
        pg_store.append_evidence_record(record)

    stored = {record.claim_id: record for record in pg_store.evidence_records_for(HH)}
    kept = stored["claim-shares"].detail
    assert isinstance(kept, FinancialRecordDetail)
    assert kept.quantity == Decimal(41_000)
    assert kept.states_an_amount is False, "a share count never becomes money in transit"
    assert stored["claim-band"].detail == band.detail

    amounts = stated_amounts(stored.values())
    assert [(amount.band_low, amount.band_high) for amount in amounts] == [(30_000, 79_900)]

    row = pg_store._conn.execute(
        """SELECT personal_bridge_supported FROM research_evidence_record
             WHERE record_id = %s""",
        (shares.record_id,),
    ).fetchone()
    assert row["personal_bridge_supported"] is True
    assert may_be_considered_for_personal_capacity(stored["claim-shares"]) is True


def test_raw_sql_cannot_drift_the_amount_columns_from_the_document(pg_store, raw_conn) -> None:
    _seed(pg_store)
    record = _record("claim-drift", detail=AUM)
    with pytest.raises(psycopg.errors.CheckViolation, match="amount_agrees"):
        raw_conn.execute(
            """
            INSERT INTO research_evidence_record (
                record_id, household_id, category, run_id, claim_id, record_kind,
                record_subtype, amount_kind, personal_bridge_supported, temporal_status,
                subject_attribution, scoring_eligibility, resolution_state, recorded_at,
                document
            ) VALUES (
                %s, %s, 'capacity'::claim_category, %s, %s, 'assertion',
                'assets_under_management', 'personal', FALSE, %s, 'firm', 'non_scoring',
                'unresolved', %s, %s
            )
            """,
            (
                record.record_id,
                HH,
                RUN,
                record.claim_id,
                record.temporal_status.value,
                datetime.now(UTC),
                Jsonb(record.model_dump(mode="json")),
            ),
        )


def test_raw_sql_cannot_give_an_entity_attributed_record_a_personal_bridge(
    pg_store, raw_conn
) -> None:
    """ADR-0022 §7 past the API: firm, fund and foundation scale is never personal capacity."""
    _seed(pg_store)
    bridged = financial_detail(
        subtype=FinancialRecordSubtype.personal_ownership_interest,
        entity_name="Tamarack Capital",
        amount_kind=AmountKind.personal,
        personal_bridge_supported=True,
        personal_bridge_basis="she founded the firm",
    )
    document = _record(
        "claim-bridge",
        detail=bridged,
        attribution=EvidenceSubjectAttribution.primary_person,
    ).model_dump(mode="json")
    for index, attribution in enumerate(
        ("firm", "fund", "foundation", "other", "parent", "adult_child")
    ):
        document["subject_attribution"] = attribution
        record_id = str(evidence_record_id(HH, RUN, ClaimId(f"claim-bridge-{attribution}-{index}")))
        document["record_id"] = record_id
        with pytest.raises(psycopg.errors.CheckViolation, match="bridge_needs_a_person"):
            raw_conn.execute(
                """
                INSERT INTO research_evidence_record (
                    record_id, household_id, category, run_id, claim_id, record_kind,
                    record_subtype, amount_kind, personal_bridge_supported, temporal_status,
                    subject_attribution, scoring_eligibility, resolution_state, recorded_at,
                    document
                ) VALUES (
                    %s, %s, 'capacity'::claim_category, %s, %s, 'assertion',
                    'personal_ownership_interest', 'personal', TRUE, 'unknown',
                    %s, 'non_scoring', 'unresolved', %s, %s
                )
                """,
                (
                    record_id,
                    HH,
                    RUN,
                    document["claim_id"],
                    attribution,
                    datetime.now(UTC),
                    Jsonb(document),
                ),
            )


def test_raw_sql_cannot_let_a_qualifier_assert_the_bridge_it_disclaims(pg_store, raw_conn) -> None:
    """#253 §2.4, at the table: a disclaimer cannot establish what it disclaims."""
    castellan, _ = _seed(pg_store)
    target = _record(
        "claim-holding",
        detail=AUM,
        attribution=EvidenceSubjectAttribution.firm,
        event_key="event-ledgershare-merger",
    )
    pg_store.append_evidence_record(target)
    document = _record(
        "claim-disclaimer",
        claim="The filing states that she disclaims beneficial ownership of the shares.",
        attribution=EvidenceSubjectAttribution.primary_person,
        person_id=castellan,
        detail=financial_detail(
            subtype=FinancialRecordSubtype.personal_ownership_interest,
            entity_name="Ledgershare",
            amount_kind=AmountKind.personal,
            personal_bridge_supported=True,
            personal_bridge_basis="she holds voting and dispositive power",
        ),
    ).model_dump(mode="json")
    # The document is the record and the columns mirror it, so the qualifier framing has to
    # be in both halves — otherwise 0058's document-agreement CHECK refuses the row first
    # and this test would prove the wrong rail.
    document["record_kind"] = "qualifier"
    document["qualifies_record_id"] = str(target.record_id)
    with pytest.raises(psycopg.errors.CheckViolation, match="qualifier_asserts_no_bridge"):
        raw_conn.execute(
            """
            INSERT INTO research_evidence_record (
                record_id, household_id, person_id, category, run_id, claim_id, record_kind,
                record_subtype, amount_kind, personal_bridge_supported, temporal_status,
                subject_attribution, scoring_eligibility, resolution_state,
                qualifies_record_id, recorded_at, document
            ) VALUES (
                %s, %s, %s, 'capacity'::claim_category, %s, %s, 'qualifier',
                'personal_ownership_interest', 'personal', TRUE, 'unknown',
                'primary_person', 'non_scoring', 'unresolved', %s, %s, %s
            )
            """,
            (
                document["record_id"],
                HH,
                castellan,
                RUN,
                document["claim_id"],
                target.record_id,
                datetime.now(UTC),
                Jsonb(document),
            ),
        )


def test_a_qualifier_and_its_target_round_trip_together_through_the_store(pg_store) -> None:
    """One transaction, one event key, and a figure that never reads unqualified."""
    _seed(pg_store)
    valuation = _record(
        "claim-valuation",
        claim="A trade newsletter reported a $58 million acquisition price attributed to a source.",
        detail=financial_detail(
            subtype=FinancialRecordSubtype.entity_transaction,
            entity_name="Lanternbook",
            amount_kind=AmountKind.transaction,
            amount_precision=AmountPrecision.reported_estimate,
            amount_minor_units=5_800_000_000,
            currency="USD",
        ),
        event_key="event-lanternbook-acquisition",
    )
    pg_store.append_evidence_record(valuation)
    qualifier = EvidenceRecord.model_validate(
        {
            **_record(
                "claim-undisclosed",
                claim="The announcement said the transaction's terms were not disclosed.",
                detail=financial_detail(
                    subtype=FinancialRecordSubtype.entity_transaction, entity_name="Lanternbook"
                ),
                event_key="event-lanternbook-acquisition",
            ).model_dump(mode="json"),
            "record_kind": EvidenceRecordKind.qualifier.value,
            "qualifies_record_id": str(valuation.record_id),
        }
    )
    pg_store.append_evidence_record(qualifier)

    records = pg_store.evidence_records_for(HH)
    assert len(records) == 2
    stored_valuation = next(r for r in records if r.claim_id == "claim-valuation")
    assert [r.claim_id for r in qualifiers_for(stored_valuation, records)] == ["claim-undisclosed"]
    assert distinct_financial_events(records) == ("event-lanternbook-acquisition",)

    row = pg_store._conn.execute(
        "SELECT amount_kind FROM research_evidence_record WHERE record_id = %s",
        (qualifier.record_id,),
    ).fetchone()
    assert row["amount_kind"] is None, "a qualifier states no amount"
