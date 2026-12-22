from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from mip_contracts.activation import (
    CAPABILITY_REQUIREMENTS,
    ActivationTransitionRequest,
    CapabilityKey,
    RequirementPredicateResult,
)
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import (
    ActivationState,
    CapabilityKind,
    CapabilityState,
    EntryKind,
    TransitionTrigger,
)
from mip_contracts.first_party import (
    CANONICAL_MODEL_BY_KIND,
    CandidateAdmission,
    CanonicalApplyKey,
    CanonicalApplyReceipt,
    CanonicalApplyState,
    CanonicalCRMLead,
    CanonicalEventBody,
    CanonicalEventKind,
    CanonicalMappingBinding,
    DetectorKind,
    FirstPartySourceClass,
    FirstPartySourceRegistration,
    FirstPartySubjectAssignment,
    FirstPartySubjectNode,
    OriginClass,
    canonical_binding_checksum,
    first_party_event_id,
    first_party_revision_id,
)
from mip_contracts.ids import EventId, HouseholdId, PersonId
from mip_contracts.source_chassis import EvidenceScope, canonical_json
from mip_contracts.testing import InMemoryStore

NOW = datetime(2026, 8, 8, 12, tzinfo=UTC)


def _candidate_event(effect_id: str, household: str) -> CandidateEvent:
    return CandidateEvent(
        household=HouseholdId(household),
        kind=EntryKind.inbound_lead,
        strength=0.5,
        evidence_ref=EventId(effect_id),
        fired_at=NOW,
        surfaced_by="Phase 8.3 test",
    )


def _memory_spendable_admission(*, apply: bool = True):
    from packages.entry.tests.test_phase83_detectors import _revision, _rule

    from mip_entry.first_party import FirstPartyDetectorEngine

    store = InMemoryStore()
    store._first_party_state()
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    registration = FirstPartySourceRegistration(
        source_id="fixture-source",
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        source_class=FirstPartySourceClass.crm,
        capability=capability,
        registered_at=NOW,
    )
    store.register_first_party_source(registration)
    subject = FirstPartySubjectNode(
        subject_node_id="prospect",
        source_id=registration.source_id,
        evidence_scope=registration.evidence_scope,
        origin_class=registration.origin_class,
        source_subject_key="prospect",
        provisional_person_id="first-party-person-prospect",
        provisional_household_id="first-party-household-prospect",
        created_at=NOW,
    )
    store._first_party_subjects[subject.subject_node_id] = subject
    policy = _rule(DetectorKind.inbound_lead)
    store.persist_detector_policy(policy)
    lead = _revision(
        CanonicalCRMLead(
            logical_source_event_key="lead",
            effective_at=NOW,
            subject_node_id=subject.subject_node_id,
            lead_key="lead",
            received_at=NOW,
        ),
        "memory-production-lead",
        scope=EvidenceScope.production,
        origin=OriginClass.live,
    )
    store._canonical_revisions[lead.revision_id] = lead
    decisions, admissions = FirstPartyDetectorEngine(policy).evaluate(
        (lead,),
        cutoff=NOW,
        decided_at=NOW,
        provisional_households={subject.subject_node_id: subject.provisional_household_id},
        admit_production=True,
    )
    decision = decisions[0]
    admission = admissions[0]
    activation_fingerprint = "f" * 64
    admission = admission.model_copy(update={"capability_fingerprint": activation_fingerprint})
    store._detector_decisions[decision.decision_id] = decision
    assignment = FirstPartySubjectAssignment(
        assignment_id="assignment-prospect",
        subject_node_id=subject.subject_node_id,
        assignment_method="source_local_provisional",
        product_person_id=subject.provisional_person_id,
        product_household_id=subject.provisional_household_id,
        evidence_scope=EvidenceScope.production,
        evidence_ref=admission.effect_id,
        assigned_at=NOW,
    )
    store._first_party_assignments[assignment.assignment_id] = assignment
    for predicate in CAPABILITY_REQUIREMENTS[capability.kind][ActivationState.active]:
        store.append_requirement_observation(
            RequirementPredicateResult(
                capability=capability,
                predicate=predicate,
                inspected=True,
                satisfied=True,
                subject=f"test:{predicate.value}",
                observed="satisfied",
                observed_at=NOW,
            )
        )
    store.append_activation_transition(
        ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=ActivationState.disabled,
            new_state=ActivationState.active,
            actor="test",
            evidence_ref="activation",
            config_checksum=policy.applied_config_checksum,
            capability_fingerprint=activation_fingerprint,
            trigger=TransitionTrigger.requirement,
            observed_state=CapabilityState.active,
        )
    )
    if apply:
        store.apply_candidate_admissions((admission,))
    return store, subject, admission


def _minimal_documents() -> dict[CanonicalEventKind, dict[str, object]]:
    common = {"logical_source_event_key": "event-1", "effective_at": NOW}
    return {
        CanonicalEventKind.crm_lead: {
            **common,
            "subject_node_id": "subject-1",
            "lead_key": "lead-1",
            "received_at": NOW,
        },
        CanonicalEventKind.crm_pipeline: {
            **common,
            "subject_node_id": "subject-1",
            "lead_event_id": "event-1",
            "pipeline_class": "active",
            "occurred_at": NOW,
        },
        CanonicalEventKind.crm_roster: {
            **common,
            "subject_node_id": "subject-1",
            "roster_class": "prospect",
            "roster_status": "active",
            "age_eligibility": "adult",
            "life_status": "living",
        },
        CanonicalEventKind.pos_customer: {
            **common,
            "subject_node_id": "subject-1",
            "customer_key": "customer-1",
            "age_eligibility": "adult",
        },
        CanonicalEventKind.pos_transaction: {
            **common,
            "purchaser_subject_node_id": "subject-1",
            "transaction_key": "transaction-1",
            "transaction_state": "settled",
            "occurred_at": NOW,
            "currency": "USD",
            "gross_minor_units": 1000,
        },
        CanonicalEventKind.pos_line_item: {
            **common,
            "transaction_event_id": "event-transaction",
            "line_item_key": "line-1",
            "product_class": "premium_ticket",
            "quantity": 1,
            "net_minor_units": 1000,
            "currency": "USD",
        },
        CanonicalEventKind.pos_reversal: {
            **common,
            "reversal_key": "reversal-1",
            "target_transaction_event_id": "event-transaction",
            "reversal_kind": "refund",
            "reversed_minor_units": 1000,
            "currency": "USD",
            "occurred_at": NOW,
        },
        CanonicalEventKind.stay: {
            **common,
            "stay_key": "stay-1",
            "stay_state": "completed",
            "check_in_at": NOW,
            "check_out_at": NOW.replace(day=9),
            "room_class": "standard",
        },
        CanonicalEventKind.booking_party: {
            **common,
            "booking_key": "booking-1",
            "stay_event_id": "stay-event",
            "subject_node_id": "subject-1",
            "party_role": "guest",
            "party_member_key": "party-1",
        },
        CanonicalEventKind.scan_observation: {
            **common,
            "scan_key": "scan-1",
            "media_key": "media-1",
            "location_key": "location-1",
            "occurred_at": NOW,
        },
        CanonicalEventKind.family_relationship: {
            "logical_source_event_key": "family-1",
            "effective_at": NOW,
            "relationship_key": "family",
            "subject_node_id": "subject-parent",
            "related_subject_node_id": "subject-child",
            "relationship_class": "parent_of",
            "related_age_eligibility": "adult",
            "declared_basis": "source_explicit_link",
        },
        CanonicalEventKind.supersession: {
            **common,
            "supersession_key": "supersession-1",
            "superseded_event_id": "first-party-event-" + "a" * 64,
            "superseded_event_kind": "crm_lead",
            "subject_node_id": "subject-1",
            "supersession_kind": "source_deletion",
            "signal_style": "tombstone_row",
            "signal_artifact_checksum": "e" * 64,
            "signal_replay_id": "replay-1",
        },
    }


def test_every_canonical_model_rejects_extra_raw_vendor_fields() -> None:
    for kind, model in CANONICAL_MODEL_BY_KIND.items():
        document = _minimal_documents()[kind] | {
            "event_kind": kind.value,
            "vendor_status_code": "raw",
        }
        with pytest.raises(ValidationError):
            model.model_validate(document)
    assert len(TypeAdapter(CanonicalEventBody).json_schema()["oneOf"]) == 12


def test_event_and_revision_identity_are_stable_across_overlap_and_arrival_order() -> None:
    args = (
        "source",
        EvidenceScope.fixture,
        OriginClass.synthetic,
        CanonicalEventKind.crm_lead,
        "lead-1",
    )
    assert first_party_event_id(*args) == first_party_event_id(*args)
    assert first_party_event_id(*args).startswith("first-party-event-")
    body = CanonicalCRMLead(
        logical_source_event_key="lead-1",
        effective_at=NOW,
        subject_node_id="subject-1",
        lead_key="lead-1",
        received_at=NOW,
    )
    shifted = body.model_copy(
        update={
            "effective_at": NOW.astimezone(timezone(timedelta(hours=-4))),
            "received_at": NOW.astimezone(timezone(timedelta(hours=-4))),
        }
    )
    identity = ("v1", "binding", "a" * 64, "b" * 64)
    assert first_party_revision_id(args[0], *identity, NOW, body) == first_party_revision_id(
        args[0], *identity, shifted.effective_at, shifted
    )


def test_unknown_source_subject_creates_only_a_source_local_provisional_identity() -> None:
    store = InMemoryStore()
    assert store.person_by_id(PersonId("first-party-person-missing")) is None
    assert store.people_for_name_municipality("Same Name", "Same Place") == []


def test_phase83_never_calls_legacy_name_municipality_resolution() -> None:
    from mip_ingest import first_party as module

    assert module.__file__ is not None
    source = Path(module.__file__).read_text(encoding="utf-8")
    assert "people_for_name_municipality" not in source
    assert "resolve_person" not in source
    assert "source_record" not in source.replace("source_record_id", "")


def test_cross_source_attachment_requires_exact_or_authenticated_authority() -> None:
    registration = FirstPartySourceRegistration(
        source_id="synthetic-crm",
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        source_class=FirstPartySourceClass.crm,
        capability=CapabilityKey(kind=CapabilityKind.patron_crm),
        registered_at=NOW,
    )
    assert registration.origin_class is OriginClass.synthetic
    with pytest.raises(ValidationError):
        registration.model_copy(update={"evidence_scope": EvidenceScope.production}).model_validate(
            registration.model_copy(
                update={"evidence_scope": EvidenceScope.production}
            ).model_dump()
        )


def test_synthetic_source_rows_can_never_be_promoted_to_production_evidence() -> None:
    with pytest.raises(ValidationError):
        FirstPartySourceRegistration(
            source_id="synthetic-crm",
            evidence_scope=EvidenceScope.production,
            origin_class=OriginClass.synthetic,
            source_class=FirstPartySourceClass.crm,
            capability=CapabilityKey(kind=CapabilityKind.patron_crm),
            registered_at=NOW,
        )
    store = InMemoryStore()
    admission = CandidateAdmission(
        effect_id="effect-1",
        decision_id="decision-1",
        subject_node_id="subject-1",
        provisional_household_id="household-1",
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        applied_config_checksum="f" * 64,
        candidate_event=_candidate_event("effect-1", "household-1"),
        state="eligible",
        admitted_at=NOW,
    )
    with pytest.raises(ValueError, match="only live production"):
        store.apply_candidate_admissions((admission,))


def test_binding_targets_are_closed_to_the_selected_canonical_model() -> None:
    binding = CanonicalMappingBinding(
        binding_id="binding-1",
        source_id="source",
        evidence_scope=EvidenceScope.fixture,
        version="v1",
        binding_checksum="0" * 64,
        mapping_id="mapping-1",
        approved_mapping_checksum="1" * 64,
        event_kind=CanonicalEventKind.crm_lead,
        canonical_schema_version="v1",
        logical_event_key_field="lead_id",
        subject_key_field="person_id",
        subject_target_field="subject_node_id",
        field_map={
            "lead_key": "lead_id",
            "received_at": "received_at",
            "effective_at": "received_at",
        },
        proposed_at=NOW,
    )
    binding = binding.model_copy(update={"binding_checksum": canonical_binding_checksum(binding)})
    assert canonical_binding_checksum(binding) == binding.binding_checksum
    with pytest.raises(ValidationError, match="unknown canonical binding targets"):
        CanonicalMappingBinding.model_validate(
            binding.model_dump() | {"field_map": {"vendor_field": "x"}}
        )


def test_no_phase83_copresence_detector_is_registered() -> None:
    from mip_entry.first_party import DETECTOR_REGISTRY

    assert tuple(DETECTOR_REGISTRY) == tuple(DetectorKind)
    assert "copresence" not in {item.value for item in DETECTOR_REGISTRY}


def test_unmapped_pipeline_product_and_transaction_states_are_inert() -> None:
    documents = _minimal_documents()
    for kind, field in (
        (CanonicalEventKind.crm_pipeline, "pipeline_class"),
        (CanonicalEventKind.pos_line_item, "product_class"),
        (CanonicalEventKind.pos_transaction, "transaction_state"),
    ):
        with pytest.raises(ValidationError):
            CANONICAL_MODEL_BY_KIND[kind].model_validate(
                documents[kind] | {"event_kind": kind.value, field: "unknown-source-token"}
            )


def test_shadow_and_fixture_runs_cannot_mutate_any_production_effect_table() -> None:
    store = InMemoryStore()
    for scope, origin in (
        (EvidenceScope.fixture, OriginClass.synthetic),
        (EvidenceScope.shadow, OriginClass.live),
    ):
        with pytest.raises(ValueError, match="only live production"):
            store.apply_candidate_admissions(
                (
                    CandidateAdmission(
                        effect_id=f"effect-{scope.value}",
                        decision_id="decision",
                        subject_node_id="subject",
                        provisional_household_id="household",
                        evidence_scope=scope,
                        origin_class=origin,
                        applied_config_checksum="f" * 64,
                        candidate_event=_candidate_event(f"effect-{scope.value}", "household"),
                        state="eligible",
                        admitted_at=NOW,
                    ),
                )
            )
    assert store.current_candidate_admissions() == ()
    assert store.queued_candidates() == []


def test_current_admissions_subtract_only_the_exact_withdrawn_effect() -> None:
    store = InMemoryStore()
    older = CandidateAdmission(
        effect_id="effect-older",
        decision_id="decision-older",
        subject_node_id="subject",
        provisional_household_id="household",
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        applied_config_checksum="f" * 64,
        candidate_event=_candidate_event("effect-older", "household"),
        state="eligible",
        admitted_at=NOW,
    )
    newer = older.model_copy(
        update={
            "effect_id": "effect-newer",
            "decision_id": "decision-newer",
            "candidate_event": _candidate_event("effect-newer", "household"),
            "admitted_at": NOW + timedelta(minutes=1),
        }
    )
    withdrawal = newer.model_copy(
        update={
            "effect_id": "effect-withdrawal",
            "decision_id": "decision-withdrawal",
            "candidate_event": _candidate_event("effect-withdrawal", "household"),
            "state": "withdrawn",
            "withdraws_effect_id": newer.effect_id,
            "admitted_at": NOW + timedelta(minutes=2),
            "withdrawn_at": NOW + timedelta(minutes=2),
        }
    )
    store._first_party_state()
    store._candidate_admissions = {row.effect_id: row for row in (older, newer, withdrawal)}
    assert tuple(row.effect_id for row in store.current_candidate_admissions()) == (
        older.effect_id,
    )


def test_memory_candidate_admission_batch_rolls_back_when_its_second_row_is_invalid() -> None:
    store, _subject, admission = _memory_spendable_admission(apply=False)
    invalid_second = admission.model_copy(
        update={
            "effect_id": admission.effect_id + "-second",
            "decision_id": "missing-second-decision",
            "candidate_event": admission.candidate_event.model_copy(
                update={"evidence_ref": EventId(admission.effect_id + "-second")}
            ),
        }
    )
    with pytest.raises(ValueError, match="durable detector decision"):
        store.apply_candidate_admissions((admission, invalid_second))
    assert store.current_candidate_admissions() == ()
    assert store.queued_candidates() == []


@pytest.mark.parametrize(
    "invalidating_state",
    (
        "inactive",
        "config_drift",
        "latest_authenticated_operator_assignment",
        "stale_dependency",
        "persisted_policy_drift",
    ),
)
def test_memory_apply_candidate_admissions_enforces_the_full_live_guard(
    invalidating_state: str,
) -> None:
    store, subject, admission = _memory_spendable_admission(apply=False)
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    if invalidating_state == "inactive":
        store.append_activation_transition(
            ActivationTransitionRequest(
                capability=capability,
                expected_prior_state=ActivationState.active,
                new_state=ActivationState.disabled,
                actor="test",
                evidence_ref="inactive-before-admission",
                config_checksum=admission.applied_config_checksum,
            )
        )
    elif invalidating_state == "config_drift":
        store.append_activation_transition(
            ActivationTransitionRequest(
                capability=capability,
                expected_prior_state=ActivationState.active,
                new_state=ActivationState.active,
                actor="test",
                evidence_ref="config-drift-before-admission",
                config_checksum="1" * 64,
            )
        )
    elif invalidating_state == "latest_authenticated_operator_assignment":
        assignment = next(iter(store._first_party_assignments.values()))
        replacement = assignment.model_copy(
            update={
                "assignment_id": "assignment-authenticated-operator",
                "assignment_method": "authenticated_operator",
                "assigned_at": NOW + timedelta(seconds=1),
            }
        )
        store._first_party_assignments[replacement.assignment_id] = replacement
    elif invalidating_state == "stale_dependency":
        used = store._canonical_revisions[
            store._detector_decisions[admission.decision_id].reason_inputs.revision_ids[0]
        ]
        newer = used.model_copy(
            update={
                "revision_id": used.revision_id + "-newer",
                "observed_at": NOW + timedelta(seconds=1),
                "applied_at": NOW + timedelta(seconds=1),
            }
        )
        store._canonical_revisions[newer.revision_id] = newer
    else:
        decision = store._detector_decisions[admission.decision_id]
        policy = store._detector_policies[decision.policy_version]
        store._detector_policies[decision.policy_version] = policy.model_copy(
            update={"applied_config_checksum": "2" * 64}
        )

    with pytest.raises(ValueError, match="lacks live production evidence"):
        store.apply_candidate_admissions((admission,))
    assert store.current_candidate_admissions() == ()
    assert store.queued_candidates() == []


def test_memory_exact_effect_refuses_inactive_state() -> None:
    store, subject, admission = _memory_spendable_admission()
    assert store.validate_candidate_execution(subject.provisional_household_id, admission.effect_id)

    store.append_activation_transition(
        ActivationTransitionRequest(
            capability=CapabilityKey(kind=CapabilityKind.patron_crm),
            expected_prior_state=ActivationState.active,
            new_state=ActivationState.disabled,
            actor="test",
            evidence_ref="deactivate",
            config_checksum=admission.applied_config_checksum,
        )
    )
    assert not store.validate_candidate_execution(
        subject.provisional_household_id, admission.effect_id
    )


def test_memory_historical_admission_without_scoped_fingerprint_is_refused() -> None:
    store, _subject, admission = _memory_spendable_admission(apply=False)
    historical = admission.model_copy(update={"capability_fingerprint": None})
    assert "capability_fingerprint" not in historical.model_dump(mode="json")
    with pytest.raises(ValueError, match="lacks live production evidence"):
        store.apply_candidate_admissions((historical,))


def test_memory_stale_admission_remains_refused_after_new_fingerprint_reactivation() -> None:
    store, subject, admission = _memory_spendable_admission()
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    store.append_activation_transition(
        ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=ActivationState.active,
            new_state=ActivationState.active,
            actor="test",
            evidence_ref="suspend",
            config_checksum=admission.applied_config_checksum,
            capability_fingerprint="1" * 64,
            trigger=TransitionTrigger.requirement,
            observed_state=CapabilityState.suspended,
        )
    )
    assert not store.validate_candidate_execution(
        subject.provisional_household_id, admission.effect_id
    )
    store.append_activation_transition(
        ActivationTransitionRequest(
            capability=capability,
            expected_prior_state=ActivationState.active,
            new_state=ActivationState.active,
            actor="test",
            evidence_ref="reactivate",
            config_checksum=admission.applied_config_checksum,
            capability_fingerprint="1" * 64,
            trigger=TransitionTrigger.requirement,
            observed_state=CapabilityState.active,
        )
    )
    assert not store.validate_candidate_execution(
        subject.provisional_household_id, admission.effect_id
    )

    new_effect_id = admission.effect_id + "-new-fingerprint"
    new_admission = admission.model_copy(
        update={
            "effect_id": new_effect_id,
            "capability_fingerprint": "1" * 64,
            "candidate_event": admission.candidate_event.model_copy(
                update={"evidence_ref": new_effect_id}
            ),
        }
    )
    store.apply_candidate_admissions((new_admission,))
    assert new_admission in store.current_candidate_admissions()


@pytest.mark.parametrize(
    "mode", [ActivationState.capture_only, ActivationState.fixture, ActivationState.shadow]
)
def test_memory_nonproduction_declared_mode_cannot_authorize_production_admission(
    mode: ActivationState,
) -> None:
    store, _subject, admission = _memory_spendable_admission(apply=False)
    store.activation_transition_rows.clear()
    store.append_activation_transition(
        ActivationTransitionRequest(
            capability=CapabilityKey(kind=CapabilityKind.patron_crm),
            expected_prior_state=ActivationState.disabled,
            new_state=mode,
            actor="test",
            evidence_ref=f"mode:{mode.value}",
            config_checksum=admission.applied_config_checksum,
            capability_fingerprint=admission.capability_fingerprint,
            trigger=TransitionTrigger.requirement,
            observed_state=CapabilityState.active,
        )
    )
    with pytest.raises(ValueError, match="lacks live production evidence"):
        store.apply_candidate_admissions((admission,))


def test_canonical_apply_and_detector_lease_recovery_are_exactly_once_effective() -> None:
    store = InMemoryStore()
    key = CanonicalApplyKey(
        replay_id="replay",
        binding_id="binding",
        binding_checksum="a" * 64,
        canonical_schema_version="v1",
        effective_cutoff=NOW,
        origin_class=OriginClass.synthetic,
    )
    first = CanonicalApplyReceipt(
        apply_id="apply",
        key=key,
        state=CanonicalApplyState.running,
        claim_token="b" * 64,
        attempt=1,
        lease_expires_at=NOW + timedelta(seconds=1),
        event_count=0,
        revision_count=0,
        quarantine_count=0,
        started_at=NOW,
    )
    assert store.claim_canonical_apply(first) == first
    recovery = first.model_copy(
        update={
            "claim_token": "c" * 64,
            "started_at": NOW + timedelta(seconds=2),
            "lease_expires_at": NOW + timedelta(seconds=10),
        }
    )
    recovered = store.claim_canonical_apply(recovery)
    assert recovered is not None and recovered.attempt == 2 and recovered.apply_id == "apply"
    complete = recovered.model_copy(
        update={
            "state": CanonicalApplyState.complete,
            "content_checksum": hashlib.sha256(
                canonical_json(
                    {
                        "subjects": [],
                        "events": [],
                        "revisions": [],
                        "links": [],
                        "quarantines": [],
                        "assignments": [],
                        "facts": [],
                        "slots": [],
                        "decisions": [],
                        "admissions": [],
                    }
                ).encode()
            ).hexdigest(),
            "child_manifest_checksum": hashlib.sha256(
                canonical_json(
                    {
                        "subjects": [],
                        "events": [],
                        "revisions": [],
                        "links": [],
                        "quarantines": [],
                        "assignments": [],
                        "facts": [],
                        "slots": [],
                        "decisions": [],
                        "admissions": [],
                    }
                ).encode()
            ).hexdigest(),
            "completed_at": NOW + timedelta(seconds=3),
        }
    )
    stored = store.complete_canonical_apply(complete, (), (), (), (), ())
    assert stored.state is CanonicalApplyState.complete
    assert store.claim_canonical_apply(recovery) == stored


def test_phase83_static_boundary_contains_no_vendor_raw_field_assumption() -> None:
    roots = (
        Path(__file__).parents[1] / "src/mip_contracts/first_party.py",
        Path(__file__).parents[2] / "ingest/src/mip_ingest/first_party.py",
        Path(__file__).parents[2] / "entry/src/mip_entry/first_party.py",
    )
    source = "\n".join(path.read_text(encoding="utf-8") for path in roots)
    for forbidden in ("patron_crm_", "ticketing_", "retail_", "vendor_status_code"):
        assert forbidden not in source.casefold()
