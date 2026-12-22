from __future__ import annotations

from datetime import timedelta

from packages.ingest.tests.test_phase83_canonical_first_party import NOW, _seed_phase82

from mip_contracts.activation import CapabilityKey
from mip_contracts.enums import CapabilityKind
from mip_contracts.first_party import (
    CanonicalBindingApproval,
    CanonicalEventKind,
    CanonicalMappingBinding,
    FirstPartySourceClass,
    FirstPartySourceRegistration,
    OriginClass,
    canonical_binding_checksum,
)
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.testing import InMemoryStore
from mip_ingest.first_party import CanonicalFirstPartyMaterializer


def test_family_relationship_materializes_two_source_nodes_facts_holds_and_slots_atomically() -> (
    None
):
    store = InMemoryStore()
    proposal, replay = _seed_phase82(
        store,
        [
            {
                "subject_key": "parent-1",
                "related_subject_key": "child-1",
                "relationship_key": "family-1",
                "relationship_class": "parent_of",
                "related_age_eligibility": "adult",
                "declared_basis": "source_explicit_link",
                "effective_at": NOW.isoformat(),
            }
        ],
    )
    store.register_first_party_source(
        FirstPartySourceRegistration(
            source_id=proposal.source_id,
            evidence_scope=EvidenceScope.fixture,
            origin_class=OriginClass.synthetic,
            source_class=FirstPartySourceClass.crm,
            capability=CapabilityKey(kind=CapabilityKind.patron_crm),
            registered_at=NOW,
        )
    )
    binding = CanonicalMappingBinding(
        binding_id="binding-family-v1",
        source_id=proposal.source_id,
        evidence_scope=proposal.evidence_scope,
        version="family-v1",
        binding_checksum="0" * 64,
        mapping_id=proposal.mapping_id,
        approved_mapping_checksum=proposal.proposal_checksum,
        event_kind=CanonicalEventKind.family_relationship,
        canonical_schema_version="phase817-v1",
        logical_event_key_field="relationship_key",
        subject_key_field="subject_key",
        subject_target_field="subject_node_id",
        related_subject_key_field="related_subject_key",
        related_subject_target_field="related_subject_node_id",
        field_map={
            "relationship_key": "relationship_key",
            "relationship_class": "relationship_class",
            "related_age_eligibility": "related_age_eligibility",
            "declared_basis": "declared_basis",
            "effective_at": "effective_at",
        },
        proposed_at=NOW,
    )
    binding = binding.model_copy(update={"binding_checksum": canonical_binding_checksum(binding)})
    store.propose_canonical_binding(binding)
    store.approve_canonical_binding(
        CanonicalBindingApproval(
            approval_id="family-binding-approval",
            binding_id=binding.binding_id,
            expected_binding_checksum=binding.binding_checksum,
            actor="mapping-reviewer",
            decision_ref="ADR-0015",
            approved_at=NOW,
        )
    )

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
    body = revisions[0].body

    assert receipt.subject_count == 2
    assert store.family_relationships(body.subject_node_id)
    assert store.family_relationship_holds(body.subject_node_id) == ()
    slots = {row.slot_name: row for row in store.first_party_slots(body.subject_node_id)}
    assert slots["children_present"].slot_value == {"count": 1}
    assert slots["multi_generation_tie"].state == "CONFIRMED"
