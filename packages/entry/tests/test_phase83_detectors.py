from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from mip_contracts.first_party import (
    AgeEligibility,
    CanonicalBookingPartyObservation,
    CanonicalCRMLead,
    CanonicalCRMPipelineEvent,
    CanonicalEventKind,
    CanonicalEventRevision,
    CanonicalPOSCustomer,
    CanonicalPOSLineItem,
    CanonicalPOSReversal,
    CanonicalPOSTransaction,
    CanonicalRosterEvent,
    CanonicalStay,
    DetectorDecisionState,
    DetectorKind,
    DetectorPolicyVersion,
    DetectorRule,
    FirstPartyProvenance,
    LifeStatus,
    OriginClass,
    PartyRole,
    PipelineClass,
    ProductClass,
    ReversalKind,
    RoomClass,
    RosterClass,
    RosterStatus,
    StayState,
    TransactionState,
    canonical_json,
    detector_policy_checksum,
)
from mip_contracts.source_chassis import EvidenceScope
from mip_entry.first_party import FirstPartyDetectorEngine

NOW = datetime(2026, 8, 8, 12, tzinfo=UTC)


def _revision(
    body,
    key: str,
    *,
    at: datetime = NOW,
    scope: EvidenceScope = EvidenceScope.fixture,
    origin: OriginClass = OriginClass.synthetic,
) -> CanonicalEventRevision:
    event_id = f"event-{key}"
    checksum = (
        __import__("hashlib")
        .sha256(canonical_json(body.model_dump(mode="json")).encode())
        .hexdigest()
    )
    provenance = FirstPartyProvenance(
        source_id="fixture-source",
        evidence_scope=scope,
        origin_class=origin,
        replay_id="replay-1",
        observation_id=f"observation-{key}",
        artifact_checksum="a" * 64,
        row_ordinal=0,
        source_record_id=f"record-{key}",
        mapping_id="mapping-1",
        mapping_version="v1",
        approved_mapping_checksum="b" * 64,
        binding_id="binding",
        binding_version="v1",
        binding_checksum="c" * 64,
        canonical_schema_version="v1",
        history_complete=True,
        mapping_approved_at=NOW,
        binding_approved_at=NOW,
        observed_at=at,
        effective_at=body.effective_at,
        applied_at=at,
        content_checksum="d" * 64,
    )
    return CanonicalEventRevision(
        revision_id=f"revision-{key}",
        event_id=event_id,
        body=body,
        provenance=provenance,
        effective_at=body.effective_at,
        observed_at=at,
        applied_at=at,
        content_checksum=checksum,
    )


def _rule(
    detector: DetectorKind, *, threshold: int | None = None, minimum: int = 1
) -> DetectorPolicyVersion:
    required = {
        DetectorKind.inbound_lead: (CanonicalEventKind.crm_lead,),
        DetectorKind.tied_passholder: (
            CanonicalEventKind.pos_customer,
            CanonicalEventKind.pos_transaction,
            CanonicalEventKind.pos_line_item,
            CanonicalEventKind.pos_reversal,
            CanonicalEventKind.booking_party,
            CanonicalEventKind.crm_roster,
        ),
        DetectorKind.premium_ticket: (
            CanonicalEventKind.pos_transaction,
            CanonicalEventKind.pos_line_item,
            CanonicalEventKind.pos_reversal,
        ),
        DetectorKind.season_pass: (
            CanonicalEventKind.pos_transaction,
            CanonicalEventKind.pos_line_item,
            CanonicalEventKind.pos_reversal,
        ),
        DetectorKind.lodging: (
            CanonicalEventKind.stay,
            CanonicalEventKind.booking_party,
        ),
        DetectorKind.lapsed_reactivated: (
            CanonicalEventKind.crm_pipeline,
            CanonicalEventKind.pos_transaction,
            CanonicalEventKind.pos_line_item,
            CanonicalEventKind.pos_reversal,
            CanonicalEventKind.stay,
        ),
    }[detector]
    policy = DetectorPolicyVersion(
        version=f"{detector.value}-v1",
        policy_checksum="0" * 64,
        applied_config_checksum="f" * 64,
        rules=(
            DetectorRule(
                detector=detector,
                required_event_kinds=required,
                approved_binding_ids=("binding",),
                history_window_days=365,
                complete_history_required=detector is DetectorKind.season_pass,
                entry_strength=0.5,
                cooldown_seconds=86400,
                admitted_product_classes=(ProductClass.premium_ticket, ProductClass.season_pass),
                admitted_pipeline_classes=(PipelineClass.lapsed,),
                threshold_minor_units=threshold,
                minimum_cadence_days=0 if detector is DetectorKind.season_pass else None,
                lapse_interval_days=365 if detector is DetectorKind.lapsed_reactivated else None,
                currency="USD" if threshold is not None else None,
                minimum_count=minimum,
                normalization_rule="none",
            ),
        ),
        stronger_entry_order=(detector,),
        created_at=NOW,
    )
    return policy.model_copy(update={"policy_checksum": detector_policy_checksum(policy)})


def _roster(
    subject: str,
    key: str,
    *,
    roster_class=RosterClass.prospect,
    age=AgeEligibility.adult,
    life=LifeStatus.living,
):
    return _revision(
        CanonicalRosterEvent(
            logical_source_event_key=key,
            effective_at=NOW,
            subject_node_id=subject,
            roster_class=roster_class,
            roster_status=RosterStatus.active,
            age_eligibility=age,
            life_status=life,
        ),
        key,
    )


def _lead(subject: str = "prospect"):
    return _revision(
        CanonicalCRMLead(
            logical_source_event_key="lead",
            effective_at=NOW,
            subject_node_id=subject,
            lead_key="lead",
            received_at=NOW,
        ),
        "lead",
    )


@pytest.mark.parametrize(
    "roster",
    (
        _roster("prospect", "member", roster_class=RosterClass.member),
        _roster("prospect", "staff", roster_class=RosterClass.staff),
        _roster("prospect", "minor", age=AgeEligibility.minor),
        _roster("prospect", "deceased", life=LifeStatus.deceased),
    ),
)
def test_member_staff_minor_and_deceased_do_not_gate_entry(roster) -> None:
    decisions, admissions = FirstPartyDetectorEngine(_rule(DetectorKind.inbound_lead)).evaluate(
        (_lead(), roster),
        cutoff=NOW,
        decided_at=NOW,
    )
    assert decisions[0].state is DetectorDecisionState.eligible
    assert roster.revision_id in decisions[0].reason_inputs.revision_ids
    assert admissions == ()


def test_inbound_lead_unknown_age_is_eligible() -> None:
    unknown_age = _roster("prospect", "unknown-age", age=AgeEligibility.unknown)
    decision = FirstPartyDetectorEngine(_rule(DetectorKind.inbound_lead)).evaluate(
        (_lead(), unknown_age),
        cutoff=NOW,
        decided_at=NOW,
    )[0][0]
    assert decision.state is DetectorDecisionState.eligible


def test_refund_void_and_reversal_cannot_remain_a_positive_purchase_signal() -> None:
    roster = _roster("buyer", "buyer-roster")
    tx = _revision(
        CanonicalPOSTransaction(
            logical_source_event_key="tx",
            effective_at=NOW,
            purchaser_subject_node_id="buyer",
            transaction_key="tx",
            transaction_state=TransactionState.settled,
            occurred_at=NOW,
            currency="USD",
            gross_minor_units=1000,
            party_size=1,
        ),
        "tx",
    )
    line = _revision(
        CanonicalPOSLineItem(
            logical_source_event_key="line",
            effective_at=NOW,
            transaction_event_id=tx.event_id,
            line_item_key="line",
            beneficiary_subject_node_id="buyer",
            product_class=ProductClass.premium_ticket,
            quantity=1,
            net_minor_units=1000,
            currency="USD",
        ),
        "line",
    )
    engine = FirstPartyDetectorEngine(_rule(DetectorKind.premium_ticket, threshold=500))
    eligible = engine.evaluate((roster, tx, line), cutoff=NOW, decided_at=NOW)[0][0]
    assert eligible.state is DetectorDecisionState.eligible
    reversal = _revision(
        CanonicalPOSReversal(
            logical_source_event_key="refund",
            effective_at=NOW + timedelta(minutes=1),
            reversal_key="refund",
            target_line_item_event_id=line.event_id,
            reversal_kind=ReversalKind.refund,
            reversed_minor_units=1000,
            currency="USD",
            occurred_at=NOW + timedelta(minutes=1),
        ),
        "refund",
        at=NOW + timedelta(minutes=1),
    )
    withdrawn = engine.evaluate(
        (roster, tx, line, reversal),
        cutoff=NOW + timedelta(minutes=1),
        decided_at=NOW + timedelta(minutes=1),
        prior_decisions=(eligible,),
    )[0][0]
    assert withdrawn.state is DetectorDecisionState.withdrawn
    assert withdrawn.prior_decision_id == eligible.decision_id
    assert withdrawn.reason_inputs.net_minor_units == 0


def test_partial_refund_recomputes_net_signal_and_full_refund_withdraws_queue_effect() -> None:
    roster = _roster("buyer", "buyer-roster")
    tx = _revision(
        CanonicalPOSTransaction(
            logical_source_event_key="tx",
            effective_at=NOW,
            purchaser_subject_node_id="buyer",
            transaction_key="tx",
            transaction_state=TransactionState.partially_refunded,
            occurred_at=NOW,
            currency="USD",
            gross_minor_units=1000,
            party_size=1,
        ),
        "tx",
    )
    line = _revision(
        CanonicalPOSLineItem(
            logical_source_event_key="line",
            effective_at=NOW,
            transaction_event_id=tx.event_id,
            line_item_key="line",
            beneficiary_subject_node_id="buyer",
            product_class=ProductClass.premium_ticket,
            quantity=1,
            net_minor_units=1000,
            currency="USD",
        ),
        "line",
    )
    partial = _revision(
        CanonicalPOSReversal(
            logical_source_event_key="partial",
            effective_at=NOW,
            reversal_key="partial",
            target_transaction_event_id=tx.event_id,
            reversal_kind=ReversalKind.refund,
            reversed_minor_units=400,
            currency="USD",
            occurred_at=NOW,
        ),
        "partial",
    )
    decision = FirstPartyDetectorEngine(_rule(DetectorKind.premium_ticket, threshold=500)).evaluate(
        (roster, tx, line, partial),
        cutoff=NOW,
        decided_at=NOW,
    )[0][0]
    assert decision.state is DetectorDecisionState.eligible
    assert decision.reason_inputs.net_minor_units == 600


def test_full_refund_emits_an_exact_production_queue_withdrawal() -> None:
    roster_body = CanonicalRosterEvent(
        logical_source_event_key="roster-production",
        effective_at=NOW,
        subject_node_id="buyer",
        roster_class=RosterClass.prospect,
        roster_status=RosterStatus.active,
        age_eligibility=AgeEligibility.adult,
        life_status=LifeStatus.living,
    )
    roster = _revision(
        roster_body,
        "roster-production",
        scope=EvidenceScope.production,
        origin=OriginClass.live,
    )
    tx = _revision(
        CanonicalPOSTransaction(
            logical_source_event_key="tx-production",
            effective_at=NOW,
            purchaser_subject_node_id="buyer",
            transaction_key="tx-production",
            transaction_state=TransactionState.settled,
            occurred_at=NOW,
            currency="USD",
            gross_minor_units=1000,
            party_size=1,
        ),
        "tx-production",
        scope=EvidenceScope.production,
        origin=OriginClass.live,
    )
    line = _revision(
        CanonicalPOSLineItem(
            logical_source_event_key="line-production",
            effective_at=NOW,
            transaction_event_id=tx.event_id,
            line_item_key="line-production",
            beneficiary_subject_node_id="buyer",
            product_class=ProductClass.premium_ticket,
            quantity=1,
            net_minor_units=1000,
            currency="USD",
        ),
        "line-production",
        scope=EvidenceScope.production,
        origin=OriginClass.live,
    )
    engine = FirstPartyDetectorEngine(_rule(DetectorKind.premium_ticket, threshold=500))
    household = {"buyer": "first-party-household-buyer"}
    first_decisions, first_admissions = engine.evaluate(
        (roster, tx, line),
        cutoff=NOW,
        decided_at=NOW,
        provisional_households=household,
        admit_production=True,
    )
    assert len(first_admissions) == 1 and first_admissions[0].state == "eligible"
    reversal = _revision(
        CanonicalPOSReversal(
            logical_source_event_key="refund-production",
            effective_at=NOW + timedelta(minutes=1),
            reversal_key="refund-production",
            target_line_item_event_id=line.event_id,
            reversal_kind=ReversalKind.refund,
            reversed_minor_units=1000,
            currency="USD",
            occurred_at=NOW + timedelta(minutes=1),
        ),
        "refund-production",
        at=NOW + timedelta(minutes=1),
        scope=EvidenceScope.production,
        origin=OriginClass.live,
    )
    _, withdrawal = engine.evaluate(
        (roster, tx, line, reversal),
        cutoff=NOW + timedelta(minutes=1),
        decided_at=NOW + timedelta(minutes=1),
        prior_decisions=first_decisions,
        provisional_households=household,
        admit_production=True,
    )
    assert len(withdrawal) == 1 and withdrawal[0].state == "withdrawn"
    assert withdrawal[0].withdraws_effect_id == first_admissions[0].effect_id


def test_member_refresh_does_not_withdraw_an_eligible_effect() -> None:
    engine = FirstPartyDetectorEngine(_rule(DetectorKind.inbound_lead))
    eligible = engine.evaluate((_lead(),), cutoff=NOW, decided_at=NOW)[0][0]
    assert eligible.state is DetectorDecisionState.eligible
    refreshed = _roster("prospect", "became-member", roster_class=RosterClass.member)
    decisions, admissions = engine.evaluate(
        (_lead(), refreshed),
        cutoff=NOW + timedelta(minutes=1),
        decided_at=NOW + timedelta(minutes=1),
        prior_decisions=(eligible,),
    )
    assert decisions[0].state is DetectorDecisionState.eligible
    assert decisions[0].prior_decision_id is None
    assert admissions == ()


def test_each_non_rfid_detector_matches_its_hand_computed_parameterized_fixture() -> None:
    prospect = _roster("buyer", "buyer-roster")
    member = _roster("member", "member-roster", roster_class=RosterClass.member)
    customer = _revision(
        CanonicalPOSCustomer(
            logical_source_event_key="customer",
            effective_at=NOW,
            subject_node_id="buyer",
            customer_key="buyer",
            age_eligibility=AgeEligibility.adult,
        ),
        "customer",
    )
    tx = _revision(
        CanonicalPOSTransaction(
            logical_source_event_key="tx",
            effective_at=NOW + timedelta(days=2),
            purchaser_subject_node_id="buyer",
            transaction_key="tx",
            transaction_state=TransactionState.settled,
            occurred_at=NOW + timedelta(days=2),
            currency="USD",
            gross_minor_units=2500,
            party_size=1,
        ),
        "tx",
    )
    premium = _revision(
        CanonicalPOSLineItem(
            logical_source_event_key="premium",
            effective_at=NOW + timedelta(days=2),
            transaction_event_id=tx.event_id,
            line_item_key="premium",
            beneficiary_subject_node_id="buyer",
            product_class=ProductClass.premium_ticket,
            quantity=1,
            net_minor_units=1500,
            currency="USD",
        ),
        "premium",
    )
    season = _revision(
        CanonicalPOSLineItem(
            logical_source_event_key="season",
            effective_at=NOW + timedelta(days=2),
            transaction_event_id=tx.event_id,
            line_item_key="season",
            beneficiary_subject_node_id="buyer",
            product_class=ProductClass.season_pass,
            quantity=1,
            net_minor_units=1000,
            currency="USD",
        ),
        "season",
    )
    party = _revision(
        CanonicalBookingPartyObservation(
            logical_source_event_key="party",
            effective_at=NOW + timedelta(days=2),
            booking_key="booking",
            transaction_event_id=tx.event_id,
            subject_node_id="member",
            party_role=PartyRole.guest,
            party_member_key="member-party",
        ),
        "party",
    )
    stay = _revision(
        CanonicalStay(
            logical_source_event_key="stay",
            effective_at=NOW + timedelta(days=2),
            stay_key="stay",
            booker_subject_node_id="buyer",
            stay_state=StayState.completed,
            check_in_at=NOW + timedelta(days=2),
            check_out_at=NOW + timedelta(days=3),
            room_class=RoomClass.standard,
            net_minor_units=2000,
            currency="USD",
        ),
        "stay",
    )
    lapsed = _revision(
        CanonicalCRMPipelineEvent(
            logical_source_event_key="lapsed",
            effective_at=NOW,
            subject_node_id="buyer",
            lead_event_id="lead",
            pipeline_class=PipelineClass.lapsed,
            occurred_at=NOW,
        ),
        "lapsed",
    )
    all_rows = (prospect, member, customer, tx, premium, season, party, stay, lapsed)
    cases = (
        (DetectorKind.tied_passholder, None),
        (DetectorKind.premium_ticket, 1000),
        (DetectorKind.season_pass, None),
        (DetectorKind.lodging, 1000),
        (DetectorKind.lapsed_reactivated, None),
    )
    for detector, threshold in cases:
        decision = FirstPartyDetectorEngine(_rule(detector, threshold=threshold)).evaluate(
            all_rows,
            cutoff=NOW + timedelta(days=4),
            decided_at=NOW + timedelta(days=4),
        )[0][0]
        assert decision.state is DetectorDecisionState.eligible, detector
