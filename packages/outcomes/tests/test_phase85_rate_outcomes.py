from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from mip_contracts.first_party import (
    AgeEligibility,
    CanonicalCRMLead,
    CanonicalCRMPipelineEvent,
    CanonicalEventRevision,
    CanonicalRosterEvent,
    FirstPartyProvenance,
    FirstPartySubjectAssignment,
    InquiryClass,
    LifeStatus,
    OriginClass,
    PipelineClass,
    RosterClass,
    RosterStatus,
)
from mip_contracts.ids import HouseholdId, RenderId
from mip_contracts.outcomes import (
    BehaviorClass,
    BehaviorMappingVersion,
    CoverageState,
    OutcomeAppearance,
    OutcomeAttributionState,
    RateDecisionState,
    RateProcessResult,
    behavior_mapping_checksum,
    safety_snapshot_checksum,
)
from mip_contracts.source_chassis import EvidenceScope, canonical_json
from mip_contracts.testing import InMemoryStore
from mip_outcomes import sync_outcomes
from mip_outcomes.phase85 import (
    RateOutcomeEngine,
    build_safety_reader,
    link_pretour_render,
    manual_pretour_request,
)

NOW = datetime(2026, 8, 8, 12, tzinfo=UTC)
SHA = "a" * 64


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _revision(
    body: CanonicalCRMLead | CanonicalCRMPipelineEvent | CanonicalRosterEvent,
    key: str,
    *,
    event_id: str | None = None,
    at: datetime = NOW,
    scope: EvidenceScope = EvidenceScope.fixture,
    origin: OriginClass = OriginClass.synthetic,
) -> CanonicalEventRevision:
    provenance = FirstPartyProvenance(
        source_id="crm",
        evidence_scope=scope,
        origin_class=origin,
        replay_id="replay",
        observation_id=f"observation-{key}",
        artifact_checksum="1" * 64,
        row_ordinal=0,
        source_record_id=f"record-{key}",
        mapping_id="canonical-map",
        mapping_version="v1",
        approved_mapping_checksum="2" * 64,
        binding_id="binding",
        binding_version="v1",
        binding_checksum="3" * 64,
        canonical_schema_version="v1",
        history_complete=True,
        mapping_approved_at=NOW - timedelta(days=1),
        binding_approved_at=NOW - timedelta(days=1),
        observed_at=at,
        effective_at=body.effective_at,
        applied_at=at,
        content_checksum="4" * 64,
    )
    return CanonicalEventRevision(
        revision_id=f"revision-{key}",
        event_id=event_id or f"event-{key}",
        body=body,
        provenance=provenance,
        effective_at=body.effective_at,
        observed_at=at,
        applied_at=at,
        content_checksum=_digest(body.model_dump(mode="json")),
    )


def _lead(*, scope: EvidenceScope = EvidenceScope.fixture) -> CanonicalEventRevision:
    origin = OriginClass.synthetic if scope is EvidenceScope.fixture else OriginClass.live
    return _revision(
        CanonicalCRMLead(
            logical_source_event_key="lead",
            effective_at=NOW,
            subject_node_id="subject",
            lead_key="lead",
            received_at=NOW,
            inquiry_class=InquiryClass.membership,
        ),
        "lead",
        scope=scope,
        origin=origin,
    )


def _roster(
    *,
    scope: EvidenceScope = EvidenceScope.fixture,
    roster_class: RosterClass = RosterClass.prospect,
    age_eligibility: AgeEligibility = AgeEligibility.adult,
    life_status: LifeStatus = LifeStatus.living,
) -> CanonicalEventRevision:
    origin = OriginClass.synthetic if scope is EvidenceScope.fixture else OriginClass.live
    return _revision(
        CanonicalRosterEvent(
            logical_source_event_key="roster",
            effective_at=NOW,
            subject_node_id="subject",
            roster_class=roster_class,
            roster_status=RosterStatus.active,
            age_eligibility=age_eligibility,
            life_status=life_status,
        ),
        "roster",
        scope=scope,
        origin=origin,
    )


def _pipeline(
    key: str,
    state: PipelineClass,
    *,
    event_id: str | None = None,
    occurred_at: datetime = NOW,
    applied_at: datetime = NOW,
    appearance: OutcomeAppearance | None = None,
    scope: EvidenceScope = EvidenceScope.fixture,
) -> CanonicalEventRevision:
    origin = OriginClass.synthetic if scope is EvidenceScope.fixture else OriginClass.live
    return _revision(
        CanonicalCRMPipelineEvent(
            logical_source_event_key=key,
            effective_at=occurred_at,
            subject_node_id="subject",
            lead_event_id="event-lead",
            pipeline_class=state,
            occurred_at=occurred_at,
            appearance_id=appearance.appearance_id if appearance else None,
            appearance_checksum=appearance.content_checksum if appearance else None,
        ),
        key,
        event_id=event_id,
        at=applied_at,
        scope=scope,
        origin=origin,
    )


def _mapping(*, omit: tuple[PipelineClass, ...] = ()) -> BehaviorMappingVersion:
    mapped = {
        PipelineClass.new_inquiry: BehaviorClass.new_lead,
        PipelineClass.contacted: BehaviorClass.contacted,
        PipelineClass.tour_scheduled: BehaviorClass.tour_scheduled,
        PipelineClass.tour_completed: BehaviorClass.tour_completed,
        PipelineClass.toured: BehaviorClass.tour_completed,
        PipelineClass.converted: BehaviorClass.converted,
        PipelineClass.declined: BehaviorClass.declined,
        PipelineClass.reopened: BehaviorClass.reopened,
    }
    for state in omit:
        mapped.pop(state, None)
    omissions = tuple(state for state in PipelineClass if state not in mapped)
    value = BehaviorMappingVersion(
        version="behavior-v1",
        mapping_checksum="0" * 64,
        admitted_binding_ids=("binding",),
        pipeline_map=mapped,
        omitted_pipeline_classes=omissions,
        created_at=NOW,
    )
    return value.model_copy(update={"mapping_checksum": behavior_mapping_checksum(value)})


def _assignment(scope: EvidenceScope) -> FirstPartySubjectAssignment:
    return FirstPartySubjectAssignment(
        assignment_id="assignment",
        subject_node_id="subject",
        assignment_method="fixture_manifest",
        product_person_id="person",
        product_household_id="household",
        evidence_scope=scope,
        evidence_ref="fixture",
        assigned_at=NOW,
    )


@dataclass
class Source:
    rows: tuple[CanonicalEventRevision, ...]
    source_id: str = "crm"
    evidence_scope: EvidenceScope = EvidenceScope.fixture
    origin_class: OriginClass = OriginClass.synthetic

    def read_canonical_crm_revisions(
        self, *, cutoff: datetime
    ) -> tuple[CanonicalEventRevision, ...]:
        return self.rows


class Processor:
    def __init__(self) -> None:
        self.calls = 0

    def process_rate_lead(
        self, household: HouseholdId, *, lead_revision_id: str
    ) -> RateProcessResult:
        self.calls += 1
        assert household == HouseholdId("household")
        assert lead_revision_id == "revision-lead"
        return RateProcessResult(
            score_id="score",
            model_version="rate-v1",
            reason_input_checksum="5" * 64,
        )


def _engine(
    rows: tuple[CanonicalEventRevision, ...],
    *,
    scope: EvidenceScope = EvidenceScope.fixture,
    store: InMemoryStore | None = None,
    processor: Processor | None = None,
    assigned: bool = True,
    delivery_authorizer=None,
) -> tuple[RateOutcomeEngine, InMemoryStore, Processor]:
    store = store or InMemoryStore()
    processor = processor or Processor()
    assignment = _assignment(scope)
    if assigned:
        store._first_party_assignments[assignment.assignment_id] = assignment
    source = Source(
        rows,
        evidence_scope=scope,
        origin_class=OriginClass.synthetic if scope is EvidenceScope.fixture else OriginClass.live,
    )
    reader = build_safety_reader(
        {"subject": assignment} if assigned else {},
        effect_authorizer=lambda _row: (True, "6" * 64),
        evaluated_at=NOW + timedelta(hours=1),
    )
    return (
        RateOutcomeEngine(
            _mapping(),
            store=store,
            source=source,
            rate_processor=processor,
            safety_reader=reader,
            delivery_authorizer=delivery_authorizer,
        ),
        store,
        processor,
    )


def test_active_member_roster_without_consent_surfaces() -> None:
    rows = (_lead(), _roster(roster_class=RosterClass.member))
    engine, store, processor = _engine(rows)
    first = engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW + timedelta(hours=1))
    second = engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW + timedelta(days=2))
    assert processor.calls == 1
    assert first == second
    assert first.rate_counts[RateDecisionState.surfaced] == 1
    assert store.rate_decisions()[0].production_effect is False


def test_minor_unknown_age_and_deceased_roster_values_do_not_hold_rate() -> None:
    roster_values = (
        _roster(age_eligibility=AgeEligibility.minor),
        _roster(age_eligibility=AgeEligibility.unknown),
        _roster(life_status=LifeStatus.deceased),
    )
    for roster in roster_values:
        engine, _, processor = _engine((_lead(), roster))
        baseline = engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)
        assert processor.calls == 1
        assert baseline.rate_counts[RateDecisionState.surfaced] == 1
        assert baseline.rate_counts[RateDecisionState.held] == 0


def test_source_neutral_sync_entrypoint_uses_injected_read_only_engine() -> None:
    engine, _, _ = _engine((_lead(), _roster()))
    baseline = sync_outcomes(engine=engine, cutoff=NOW + timedelta(days=1))
    assert baseline.lead_count == 1


def test_source_order_ties_use_event_then_revision_not_arrival() -> None:
    rows = (
        _lead(),
        _roster(),
        _pipeline("z", PipelineClass.declined),
        _pipeline("a", PipelineClass.contacted),
    )
    engine, store, _ = _engine(tuple(reversed(rows)))
    engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)
    assert [row.canonical_event_id for row in store.behavior_transitions()] == [
        "event-a",
        "event-z",
    ]
    assert store.folios()[0].current_behavior is BehaviorClass.declined


def test_replayed_outcome_events_are_idempotent_and_late_events_follow_source_order_rules() -> None:
    first = _pipeline("tour-old", PipelineClass.tour_scheduled, event_id="event-state")
    rows = (_lead(), _roster(), _pipeline("contact", PipelineClass.contacted), first)
    engine, store, processor = _engine(rows)
    engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)
    assert len(store.pretour_requests()) == 1
    correction = _pipeline(
        "tour-correction",
        PipelineClass.declined,
        event_id="event-state",
        occurred_at=NOW + timedelta(minutes=1),
        applied_at=NOW + timedelta(hours=2),
    )
    replacement, _, _ = _engine(rows + (correction,), store=store, processor=processor)
    replacement.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW + timedelta(hours=3))
    assert len(store._behavior_transition_rows) == 3
    assert [row.behavior_class for row in store.behavior_transitions()][
        -1
    ] is BehaviorClass.declined
    assert store.pretour_requests() == ()


def test_unrecognized_pipeline_state_quarantines_instead_of_guessing_an_outcome() -> None:
    rows = (_lead(), _roster(), _pipeline("active", PipelineClass.active))
    engine, store, processor = _engine(rows)
    engine.mapping = _mapping()
    baseline = engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)
    assert baseline.unrecognized_state_count == 1
    assert store.outcome_quarantines()[0].reason == "unrecognized_pipeline_state"
    assert processor.calls == 1


def test_outcome_attribution_uses_exact_appearance_not_household_time_heuristics() -> None:
    rows = (_lead(scope=EvidenceScope.production), _roster(scope=EvidenceScope.production))
    engine, store, _ = _engine(rows, scope=EvidenceScope.production)
    appearance = OutcomeAppearance(
        appearance_id="appearance",
        household_id=HouseholdId("household"),
        render_id=RenderId("render"),
        render_checksum="7" * 64,
        section="rated_inbound",
        row_ordinal=0,
        row_checksum="8" * 64,
        delivery_key="delivery",
        rate_decision_id="decision",
        lead_event_id="event-lead",
        lead_revision_id="revision-lead",
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        attribution_eligible=True,
        appeared_at=NOW - timedelta(minutes=1),
        content_checksum="9" * 64,
    )
    store.record_outcome_appearance(appearance)
    exact = _pipeline(
        "converted",
        PipelineClass.converted,
        appearance=appearance,
        scope=EvidenceScope.production,
    )
    engine.source.rows = rows + (exact,)
    engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)
    assert store.behavior_transitions()[0].attribution_state is OutcomeAttributionState.attributed
    missing = _pipeline("declined", PipelineClass.declined, scope=EvidenceScope.production)
    engine.source.rows += (missing,)
    engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)
    assert (
        store.behavior_transitions()[-1].attribution_state is OutcomeAttributionState.unattributed
    )


def test_tour_trigger_uses_internal_mapped_state_and_shadow_mode_cannot_deliver() -> None:
    rows = (
        _lead(scope=EvidenceScope.shadow),
        _roster(scope=EvidenceScope.shadow),
        _pipeline("contact", PipelineClass.contacted, scope=EvidenceScope.shadow),
        _pipeline(
            "tour",
            PipelineClass.tour_scheduled,
            occurred_at=NOW + timedelta(minutes=1),
            scope=EvidenceScope.shadow,
        ),
    )
    engine, store, _ = _engine(rows, scope=EvidenceScope.shadow)
    engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)
    request = store.pretour_requests()[0]
    assert request.state.value == "internal_only"
    assert request.delivery_allowed is False
    assert request.triggering_canonical_revision_id == "revision-tour"


def test_cutoff_excludes_future_knowledge_and_zero_coverage_is_unestablished() -> None:
    engine, _, _ = _engine(())
    empty = engine.sync(cutoff=NOW, interpreted_at=NOW)
    assert empty.state_coverage.state is CoverageState.unestablished
    future = _lead().model_copy(update={"applied_at": NOW + timedelta(seconds=1)})
    engine.source.rows = (future,)
    baseline = engine.sync(cutoff=NOW, interpreted_at=NOW)
    assert baseline.lead_count == 0


def test_missing_product_assignment_holds_rate() -> None:
    engine, _, processor = _engine((_lead(),), assigned=False)
    baseline = engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)
    assert processor.calls == 0
    assert baseline.rate_counts[RateDecisionState.held] == 1


def test_no_rate_or_outcome_path_can_write_to_a_crm() -> None:
    from mip_contracts.outcomes import CanonicalCRMReadSource

    assert {name for name in vars(CanonicalCRMReadSource) if not name.startswith("_")} == {
        "read_canonical_crm_revisions"
    }


def test_second_effect_read_prevents_unauthorized_production_lead_from_surfacing() -> None:
    scope = EvidenceScope.production
    rows = (_lead(scope=scope), _roster(scope=scope))
    engine, store, processor = _engine(rows, scope=scope)
    assignment = _assignment(scope)
    base_reader = build_safety_reader(
        {"subject": assignment},
        effect_authorizer=lambda _row: (True, "6" * 64),
        evaluated_at=NOW + timedelta(hours=1),
    )
    safe = base_reader("subject", rows[0])
    unauthorized = safe.model_copy(
        update={
            "source_effect_authorized": False,
            "gate_checksum": "7" * 64,
            "content_checksum": "0" * 64,
        }
    )
    unauthorized = unauthorized.model_copy(
        update={"content_checksum": safety_snapshot_checksum(unauthorized)}
    )
    reads = iter((safe, unauthorized))
    engine.safety_reader = lambda _subject, _lead: next(reads)
    baseline = engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)
    assert processor.calls == 1
    assert baseline.rate_counts[RateDecisionState.held] == 1
    assert store.rate_decisions()[0].score_id is None


def test_second_effect_read_refuses_a_different_known_owner_after_processing() -> None:
    scope = EvidenceScope.production
    rows = (_lead(scope=scope), _roster(scope=scope))
    engine, store, processor = _engine(rows, scope=scope)
    assignment = _assignment(scope)
    base_reader = build_safety_reader(
        {"subject": assignment},
        effect_authorizer=lambda _row: (True, "6" * 64),
        evaluated_at=NOW + timedelta(hours=1),
    )
    original = base_reader("subject", rows[0])
    changed = original.model_copy(
        update={
            "assignment_id": "replacement-assignment",
            "product_household_id": HouseholdId("different-household"),
            "product_person_id": "different-person",
            "content_checksum": "0" * 64,
        }
    )
    changed = changed.model_copy(update={"content_checksum": safety_snapshot_checksum(changed)})
    reads = iter((original, changed))
    engine.safety_reader = lambda _subject, _lead: next(reads)

    baseline = engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)

    [decision] = store.rate_decisions()
    assert processor.calls == 1
    assert baseline.rate_counts[RateDecisionState.held] == 1
    assert decision.product_household_id == HouseholdId("different-household")
    assert decision.score_id is None
    assert decision.production_effect is False
    assert decision.capability_fingerprint is None
    assert "changed during Rate processing" in decision.reason


def test_manual_pretour_is_idempotent_and_render_link_rechecks_exact_safety() -> None:
    scope = EvidenceScope.production
    rows = (
        _lead(scope=scope),
        _roster(scope=scope),
        _pipeline("contact", PipelineClass.contacted, scope=scope),
    )
    engine, store, _ = _engine(rows, scope=scope)
    engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)
    transition = store.behavior_transitions()[0]
    safety = engine.safety_reader("subject", rows[0])
    request = manual_pretour_request(
        transition,
        safety=safety,
        actor="operator@example",
        reason="scheduled by operator",
        idempotency_key="client-1",
        requested_at=NOW + timedelta(hours=1),
        delivery_authorized=True,
        delivery_capability_fingerprint="d" * 64,
    )
    duplicate = manual_pretour_request(
        transition,
        safety=safety,
        actor="operator@example",
        reason="scheduled by operator",
        idempotency_key="client-1",
        requested_at=NOW + timedelta(days=1),
        delivery_authorized=True,
        delivery_capability_fingerprint="d" * 64,
    )
    assert request.request_id == duplicate.request_id
    assert request.content_checksum == duplicate.content_checksum
    linked = link_pretour_render(
        request,
        safety=safety,
        render_id=RenderId("render-manual"),
        delivery_authorizer=lambda: (True, "d" * 64),
    )
    assert linked.render_id == RenderId("render-manual")
    wrong_person = safety.model_copy(
        update={
            "product_person_id": "another-person",
            "content_checksum": "0" * 64,
        }
    )
    wrong_person = wrong_person.model_copy(
        update={"content_checksum": safety_snapshot_checksum(wrong_person)}
    )
    try:
        link_pretour_render(
            request,
            safety=wrong_person,
            render_id=RenderId("forbidden"),
            delivery_authorizer=lambda: (True, "d" * 64),
        )
    except ValueError as exc:
        assert "forbids" in str(exc)
    else:  # pragma: no cover - adversarial assertion
        raise AssertionError("wrong-person effect proof linked a render")


def test_production_pretour_defaults_to_held_without_separate_delivery_authority() -> None:
    scope = EvidenceScope.production
    rows = (
        _lead(scope=scope),
        _roster(scope=scope),
        _pipeline("contact", PipelineClass.contacted, scope=scope),
        _pipeline("tour", PipelineClass.tour_scheduled, scope=scope),
    )
    engine, store, _ = _engine(rows, scope=scope)

    engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)

    [request] = store.pretour_requests()
    assert request.state.value == "held"
    assert request.delivery_allowed is False
    assert request.delivery_capability_fingerprint is None
    assert "delivery_capability_fingerprint" not in request.model_dump(mode="json")


def test_production_rate_effect_carries_source_fingerprint_and_history_omits_absence() -> None:
    scope = EvidenceScope.production
    engine, store, _ = _engine((_lead(scope=scope), _roster(scope=scope)), scope=scope)

    engine.sync(cutoff=NOW + timedelta(days=1), interpreted_at=NOW)

    [decision] = store.rate_decisions()
    assert decision.production_effect is True
    assert decision.capability_fingerprint == "6" * 64
    historical = decision.model_copy(
        update={"production_effect": False, "capability_fingerprint": None}
    )
    assert "capability_fingerprint" not in historical.model_dump(mode="json")
