from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from mip_contracts.activation import CapabilityKey
from mip_contracts.enums import CapabilityKind
from mip_contracts.first_party import (
    CanonicalBindingApproval,
    CanonicalCRMLead,
    CanonicalEventKind,
    CanonicalMappingBinding,
    DetectorDecisionState,
    DetectorKind,
    DetectorPolicyVersion,
    DetectorRule,
    FirstPartySourceClass,
    FirstPartySourceRegistration,
    OriginClass,
    canonical_binding_checksum,
    detector_policy_checksum,
)
from mip_contracts.source_chassis import (
    CanonicalObservation,
    CapturedArtifact,
    CaptureFormat,
    EvidenceScope,
    MappingApproval,
    MappingProposal,
    ReplayKey,
    ReplayReceipt,
    ReplayState,
    SourceProfile,
    mapping_proposal_checksum,
    observation_identity,
    source_profile_checksum,
)
from mip_contracts.testing import InMemoryStore
from mip_entry.first_party import FirstPartyDetectorEngine
from mip_ingest.first_party import CanonicalFirstPartyMaterializer, CanonicalMappingRefused

# A fixed future anchor keeps PostgreSQL's intentionally server-stamped approval time before
# the fixture replay cutoff. This must not drift behind wall-clock time and silently turn the
# canonical detector fixture into an empty as-of snapshot.
NOW = datetime(2090, 8, 8, 12, tzinfo=UTC)


def _policy() -> DetectorPolicyVersion:
    policy = DetectorPolicyVersion(
        version="fixture-v1",
        policy_checksum="0" * 64,
        applied_config_checksum="f" * 64,
        rules=(
            DetectorRule(
                detector=DetectorKind.inbound_lead,
                required_event_kinds=(CanonicalEventKind.crm_lead,),
                approved_binding_ids=("binding-lead-v1",),
                history_window_days=365,
                complete_history_required=False,
                entry_strength=0.25,
                cooldown_seconds=86400,
                minimum_count=1,
                normalization_rule="none",
            ),
        ),
        stronger_entry_order=(DetectorKind.inbound_lead,),
        created_at=NOW,
    )
    return policy.model_copy(update={"policy_checksum": detector_policy_checksum(policy)})


def _seed_phase82(
    store: InMemoryStore,
    observations: list[dict[str, object]],
    *,
    evidence_scope: EvidenceScope = EvidenceScope.fixture,
    source_id: str = "synthetic-crm",
):
    checksum = "a" * 64
    artifact = CapturedArtifact(
        receipt_id="receipt-1",
        source_id=source_id,
        evidence_scope=evidence_scope,
        capture_format=CaptureFormat.json,
        artifact_checksum=checksum,
        byte_count=1,
        vault_path="/fixture/vault",
        completeness="complete",
        received_at=NOW,
    )
    store.record_captured_artifact(artifact)
    profile = SourceProfile(
        artifact_checksum=checksum,
        parser_version="fixture-parser-v1",
        schema_fingerprint="b" * 64,
        row_count=len(observations),
        duplicate_row_rate=0.0,
        fields=(),
    )
    store.record_profile(profile)
    proposal = MappingProposal(
        mapping_id="mapping-lead-v1",
        source_id=artifact.source_id,
        evidence_scope=artifact.evidence_scope,
        version="v1",
        schema_fingerprint=profile.schema_fingerprint,
        parser_version=profile.parser_version,
        profile_checksum=source_profile_checksum(profile),
        fields={"lead_id": "logical_key"},
        proposal_checksum="0" * 64,
        proposed_at=NOW,
    )
    proposal = proposal.model_copy(
        update={"proposal_checksum": mapping_proposal_checksum(proposal)}
    )
    store.propose_mapping(proposal)
    store.approve_mapping(
        MappingApproval(
            approval_id="mapping-approval-1",
            mapping_id=proposal.mapping_id,
            expected_proposal_checksum=proposal.proposal_checksum,
            actor="mapping-reviewer",
            decision_ref="decision:mapping-v1",
            approved_at=NOW,
        )
    )
    key = ReplayKey(
        source_id=artifact.source_id,
        mapping_id=proposal.mapping_id,
        approved_proposal_checksum=proposal.proposal_checksum,
        artifact_checksum=checksum,
        parser_version=profile.parser_version,
        mapping_version=proposal.version,
        effective_cutoff=NOW + timedelta(days=1),
        evidence_scope=artifact.evidence_scope,
    )
    running = ReplayReceipt(
        replay_id="replay-1",
        key=key,
        mapping_id=proposal.mapping_id,
        source_id=artifact.source_id,
        state=ReplayState.running,
        received_count=0,
        parsed_count=0,
        quarantined_count=0,
        canonicalized_count=0,
        schema_fingerprint=profile.schema_fingerprint,
        started_at=NOW,
        lease_expires_at=NOW + timedelta(days=3650),
        claim_token="c" * 64,
    )
    running = store.claim_replay(running)
    canonical = []
    for ordinal, fields in enumerate(observations):
        source_record_id = str(fields["subject_key"])
        canonical.append(
            CanonicalObservation(
                observation_id=observation_identity(
                    source_id=artifact.source_id,
                    evidence_scope=artifact.evidence_scope,
                    source_record_id=source_record_id,
                    mapping_version=proposal.version,
                    canonical_fields=fields,
                    observed_at=NOW,
                ),
                replay_id=running.replay_id,
                source_id=artifact.source_id,
                source_record_id=source_record_id,
                artifact_checksum=checksum,
                row_ordinal=ordinal,
                mapping_version=proposal.version,
                evidence_scope=artifact.evidence_scope,
                canonical_fields=fields,
                observed_at=NOW,
            )
        )
    complete = running.model_copy(
        update={
            "state": ReplayState.complete,
            "received_count": len(canonical),
            "parsed_count": len(canonical),
            "canonicalized_count": len(canonical),
            "completed_at": NOW,
        }
    )
    store.complete_replay(
        complete, tuple(canonical), (), expected_checkpoint_generation=0, checkpoint=None
    )
    return proposal, complete


def _approve_binding(
    store: InMemoryStore,
    proposal: MappingProposal,
    *,
    origin_class: OriginClass = OriginClass.synthetic,
) -> CanonicalMappingBinding:
    store.register_first_party_source(
        FirstPartySourceRegistration(
            source_id=proposal.source_id,
            evidence_scope=proposal.evidence_scope,
            origin_class=origin_class,
            source_class=FirstPartySourceClass.crm,
            capability=CapabilityKey(kind=CapabilityKind.patron_crm),
            registered_at=NOW,
        )
    )
    binding = CanonicalMappingBinding(
        binding_id="binding-lead-v1",
        source_id=proposal.source_id,
        evidence_scope=proposal.evidence_scope,
        version="v1",
        binding_checksum="0" * 64,
        mapping_id=proposal.mapping_id,
        approved_mapping_checksum=proposal.proposal_checksum,
        event_kind=CanonicalEventKind.crm_lead,
        canonical_schema_version="v1",
        logical_event_key_field="lead_id",
        subject_key_field="subject_key",
        subject_target_field="subject_node_id",
        field_map={
            "lead_key": "lead_id",
            "received_at": "received_at",
            "effective_at": "received_at",
        },
        proposed_at=NOW,
    )
    binding = binding.model_copy(update={"binding_checksum": canonical_binding_checksum(binding)})
    store.propose_canonical_binding(binding)
    store.approve_canonical_binding(
        CanonicalBindingApproval(
            approval_id="binding-approval-1",
            binding_id=binding.binding_id,
            expected_binding_checksum=binding.binding_checksum,
            actor="mapping-reviewer",
            decision_ref="decision:binding-v1",
            approved_at=NOW,
        )
    )
    return binding


def _lead_fields(key: str, subject: str) -> dict[str, object]:
    return {
        "lead_id": key,
        "subject_key": subject,
        "received_at": NOW.isoformat(),
    }


def _newer_then_late_historical_slot_proof(store):
    newer_fields = _lead_fields("lead-slot", "person-slot")
    newer_fields["received_at"] = (NOW + timedelta(hours=1)).isoformat()
    proposal, replay = _seed_phase82(store, [newer_fields])
    binding = _approve_binding(store, proposal)
    materializer = CanonicalFirstPartyMaterializer(store)
    materializer.apply(
        replay_id=replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=NOW + timedelta(hours=2),
        applied_at=NOW + timedelta(hours=2),
    )
    subject_id = str(
        store.canonical_revisions_as_of(
            proposal.source_id,
            EvidenceScope.fixture,
            datetime.max.replace(tzinfo=UTC),
        )[0].body.subject_node_id
    )
    newer_slot = store.first_party_slots(subject_id)[0]

    old_fields = _lead_fields("lead-slot", "person-slot")
    old_observation = CanonicalObservation(
        observation_id=observation_identity(
            source_id=proposal.source_id,
            evidence_scope=EvidenceScope.fixture,
            source_record_id="person-slot",
            mapping_version=proposal.version,
            canonical_fields=old_fields,
            observed_at=NOW + timedelta(hours=3),
        ),
        replay_id="replay-late-historical",
        source_id=proposal.source_id,
        source_record_id="person-slot",
        artifact_checksum=replay.key.artifact_checksum,
        row_ordinal=0,
        mapping_version=proposal.version,
        evidence_scope=EvidenceScope.fixture,
        canonical_fields=old_fields,
        observed_at=NOW + timedelta(hours=3),
    )
    late_key = replay.key.model_copy(update={"effective_cutoff": NOW + timedelta(minutes=30)})
    running = ReplayReceipt(
        replay_id=old_observation.replay_id,
        key=late_key,
        mapping_id=proposal.mapping_id,
        source_id=proposal.source_id,
        state=ReplayState.running,
        received_count=0,
        parsed_count=0,
        quarantined_count=0,
        canonicalized_count=0,
        schema_fingerprint=replay.schema_fingerprint,
        started_at=NOW + timedelta(hours=3),
        lease_expires_at=NOW + timedelta(days=3650),
        claim_token="d" * 64,
    )
    running = store.claim_replay(running)
    store.complete_replay(
        running.model_copy(
            update={
                "state": ReplayState.complete,
                "received_count": 1,
                "parsed_count": 1,
                "canonicalized_count": 1,
                "completed_at": NOW + timedelta(hours=3),
            }
        ),
        (old_observation,),
        (),
        expected_checkpoint_generation=0,
        checkpoint=None,
    )
    decision_snapshot = []

    def observe_snapshot(revisions, cutoff, households):
        decision_snapshot.append((revisions, cutoff, households))
        return (), ()

    receipt = materializer.apply(
        replay_id=running.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=NOW + timedelta(minutes=30),
        applied_at=NOW + timedelta(hours=3),
        decision_builder=observe_snapshot,
    )
    current_slot = store.first_party_slots(subject_id)[0]
    assert receipt.revision_count == 1
    assert decision_snapshot[0][1] == NOW + timedelta(minutes=30)
    assert len(decision_snapshot[0][0]) == 1
    assert decision_snapshot[0][0][0].revision_id != newer_slot.supporting_revision_id
    assert current_slot.supporting_revision_id == newer_slot.supporting_revision_id


def test_late_historical_apply_keeps_the_globally_newest_memory_slot() -> None:
    _newer_then_late_historical_slot_proof(InMemoryStore())


def test_no_first_party_detector_runs_without_an_approved_versioned_mapping() -> None:
    store = InMemoryStore()
    proposal, replay = _seed_phase82(store, [_lead_fields("lead-1", "person-1")])
    binding = _approve_binding(store, proposal)
    store._canonical_binding_approvals.clear()
    with pytest.raises(CanonicalMappingRefused, match="absent or unapproved"):
        CanonicalFirstPartyMaterializer(store).apply(
            replay_id=replay.replay_id,
            binding_id=binding.binding_id,
            origin_class=OriginClass.synthetic,
            effective_cutoff=NOW + timedelta(days=1),
            applied_at=NOW,
        )


def test_inbound_lead_surfaces_every_canonical_lead_without_ranking_gate() -> None:
    store = InMemoryStore()
    proposal, replay = _seed_phase82(
        store, [_lead_fields("lead-1", "person-1"), _lead_fields("lead-2", "person-2")]
    )
    binding = _approve_binding(store, proposal)
    receipt = CanonicalFirstPartyMaterializer(store).apply(
        replay_id=replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=NOW + timedelta(days=1),
        applied_at=NOW,
    )
    revisions = store.canonical_revisions_as_of(
        proposal.source_id, EvidenceScope.fixture, NOW + timedelta(days=1)
    )
    decisions, admissions = FirstPartyDetectorEngine(_policy()).evaluate(
        revisions,
        cutoff=NOW + timedelta(days=1),
        decided_at=NOW,
    )
    assert receipt.revision_count == 2
    assert [row.state for row in decisions] == [DetectorDecisionState.eligible] * 2
    assert admissions == ()


def test_production_materializer_binds_admissions_to_guarded_capability_fingerprint() -> None:
    class CapturingStore(InMemoryStore):
        captured_admissions = ()

        def complete_canonical_apply(self, receipt, *children):
            self.captured_admissions = children[-1]
            return receipt

    class ActivationContext:
        capability = CapabilityKey(kind=CapabilityKind.patron_crm)

        @contextmanager
        def effect_operation(self, _effect):
            yield

        def authorized_fingerprint(self):
            return "9" * 64

    store = CapturingStore()
    proposal, replay = _seed_phase82(
        store,
        [_lead_fields("lead-production", "person-production")],
        evidence_scope=EvidenceScope.production,
        source_id="production-crm",
    )
    binding = _approve_binding(store, proposal, origin_class=OriginClass.live)
    engine = FirstPartyDetectorEngine(_policy())

    receipt = CanonicalFirstPartyMaterializer(store).apply(
        replay_id=replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.live,
        effective_cutoff=replay.key.effective_cutoff,
        applied_at=NOW,
        decision_builder=lambda revisions, cutoff, households: engine.evaluate(
            revisions,
            cutoff=cutoff,
            decided_at=NOW,
            provisional_households=households,
            admit_production=True,
        ),
        activation_context=ActivationContext(),
    )

    assert receipt.admission_count == 1
    [admission] = store.captured_admissions
    assert admission.capability_fingerprint == "9" * 64


def test_every_candidate_event_reconstructs_source_batch_record_mapping_and_reason_inputs() -> None:
    store = InMemoryStore()
    proposal, replay = _seed_phase82(store, [_lead_fields("lead-1", "person-1")])
    binding = _approve_binding(store, proposal)
    CanonicalFirstPartyMaterializer(store).apply(
        replay_id=replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=NOW + timedelta(days=1),
        applied_at=NOW,
    )
    revision = store.canonical_revisions_as_of(
        proposal.source_id, EvidenceScope.fixture, NOW + timedelta(days=1)
    )[0]
    decision = FirstPartyDetectorEngine(_policy()).evaluate(
        (revision,), cutoff=NOW, decided_at=NOW
    )[0][0]
    provenance = revision.provenance
    assert (provenance.replay_id, provenance.observation_id, provenance.source_record_id) == (
        replay.replay_id,
        provenance.observation_id,
        "person-1",
    )
    assert provenance.approved_mapping_checksum == proposal.proposal_checksum
    assert provenance.binding_checksum == binding.binding_checksum
    assert decision.reason_inputs.revision_ids == (revision.revision_id,)


def test_detector_replay_is_idempotent_but_stronger_entry_still_overrides_cooldown() -> None:
    store = InMemoryStore()
    proposal, replay = _seed_phase82(store, [_lead_fields("lead-1", "person-1")])
    binding = _approve_binding(store, proposal)
    materializer = CanonicalFirstPartyMaterializer(store)
    first = materializer.apply(
        replay_id=replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=NOW + timedelta(days=1),
        applied_at=NOW,
    )
    second = materializer.apply(
        replay_id=replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=NOW + timedelta(days=1),
        applied_at=NOW + timedelta(hours=1),
    )
    assert second.apply_id == first.apply_id and second.revision_count == 1
    revisions = store.canonical_revisions_as_of(
        proposal.source_id, EvidenceScope.fixture, NOW + timedelta(days=1)
    )
    engine = FirstPartyDetectorEngine(_policy())
    first_decisions = engine.evaluate(revisions, cutoff=NOW, decided_at=NOW)[0]
    second_decisions = engine.evaluate(revisions, cutoff=NOW, decided_at=NOW + timedelta(hours=1))[
        0
    ]
    assert first_decisions[0].decision_id == second_decisions[0].decision_id


def test_mapping_change_after_approval_cannot_canonicalize_or_detect() -> None:
    store = InMemoryStore()
    proposal, replay = _seed_phase82(store, [_lead_fields("lead-1", "person-1")])
    binding = _approve_binding(store, proposal)
    store._canonical_bindings[binding.binding_id] = binding.model_copy(
        update={"field_map": {"lead_key": "changed"}}
    )
    with pytest.raises(CanonicalMappingRefused, match="changed after approval"):
        CanonicalFirstPartyMaterializer(store).apply(
            replay_id=replay.replay_id,
            binding_id=binding.binding_id,
            origin_class=OriginClass.synthetic,
            effective_cutoff=NOW,
            applied_at=NOW,
        )


def test_synthetic_source_rows_can_never_be_promoted_to_production_evidence() -> None:
    store = InMemoryStore()
    proposal, replay = _seed_phase82(store, [_lead_fields("lead-1", "person-1")])
    binding = _approve_binding(store, proposal)
    CanonicalFirstPartyMaterializer(store).apply(
        replay_id=replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=NOW + timedelta(days=1),
        applied_at=NOW,
    )
    revisions = store.canonical_revisions_as_of(
        proposal.source_id, EvidenceScope.fixture, NOW + timedelta(days=1)
    )
    assert isinstance(revisions[0].body, CanonicalCRMLead)
    with pytest.raises(ValueError, match="fixture/shadow"):
        FirstPartyDetectorEngine(_policy()).evaluate(
            revisions,
            cutoff=NOW,
            decided_at=NOW,
            provisional_households={revisions[0].body.subject_node_id: "household"},
            admit_production=True,
        )
