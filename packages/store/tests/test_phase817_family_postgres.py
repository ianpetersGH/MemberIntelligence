from __future__ import annotations

import psycopg
import pytest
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
from mip_ingest.first_party import CanonicalFirstPartyMaterializer


def test_phase817_tables_refuse_direct_runtime_and_semantic_writer_dml(pg_store) -> None:
    for role in ("operator", "first_party_writer"):
        pg_store._conn.execute(f"SET SESSION AUTHORIZATION {role}")
        try:
            with (
                pytest.raises(psycopg.errors.InsufficientPrivilege),
                pg_store._conn.transaction(),
            ):
                pg_store._conn.execute(
                    "INSERT INTO family_relationship_hold "
                    "(hold_id,relationship_fact_id,reason,subject_node_id,"
                    "related_subject_node_id,evidence_refs,created_at,hold_json) "
                    "VALUES ('family-hold-'||repeat('a',64),'missing','unknown_age',"
                    "'parent','child','[]',now(),'{}')"
                )
        finally:
            pg_store._conn.execute("RESET SESSION AUTHORIZATION")


def test_phase817_schema_has_banded_age_and_append_only_database_rails(pg_store) -> None:
    checks = pg_store._conn.execute(
        """SELECT pg_get_constraintdef(oid) AS definition
             FROM pg_constraint
            WHERE conrelid='family_relationship_fact'::regclass
            ORDER BY conname"""
    ).fetchall()
    triggers = pg_store._conn.execute(
        """SELECT tgname FROM pg_trigger
            WHERE tgrelid IN ('family_relationship_fact'::regclass,
                              'family_relationship_hold'::regclass)
              AND NOT tgisinternal"""
    ).fetchall()

    assert not any("date_of_birth" in row["definition"] for row in checks)
    assert any(
        "relationship_type" in row["definition"] and "CO_RESIDENT" in row["definition"]
        for row in checks
    )
    assert {row["tgname"] for row in triggers} >= {
        "family_relationship_fact_immutable",
        "family_relationship_hold_immutable",
    }


def test_phase817_postgres_family_apply_derives_relationship_and_family_slots(pg_store) -> None:
    class ApprovalStore:
        def __getattr__(self, name):
            return getattr(pg_store, name)

        def approve_mapping(self, approval):
            pg_store._conn.execute("SET SESSION AUTHORIZATION mapping_approver")
            try:
                return pg_store.approve_mapping(approval)
            finally:
                pg_store._conn.execute("RESET SESSION AUTHORIZATION")

        def approve_canonical_binding(self, approval):
            pg_store._conn.execute("SET SESSION AUTHORIZATION mapping_approver")
            try:
                return pg_store.approve_canonical_binding(approval)
            finally:
                pg_store._conn.execute("RESET SESSION AUTHORIZATION")

    store = ApprovalStore()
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
    pg_store.register_first_party_source(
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
        binding_id="binding-family-pg-v1",
        source_id=proposal.source_id,
        evidence_scope=proposal.evidence_scope,
        version="family-pg-v1",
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
    pg_store.propose_canonical_binding(binding)
    store.approve_canonical_binding(
        CanonicalBindingApproval(
            approval_id="family-binding-pg-approval",
            binding_id=binding.binding_id,
            expected_binding_checksum=binding.binding_checksum,
            actor="mapping_approver",
            decision_ref="ADR-0015",
            approved_at=NOW,
        )
    )

    receipt = CanonicalFirstPartyMaterializer(pg_store).apply(
        replay_id=replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=replay.key.effective_cutoff,
        applied_at=NOW,
    )
    revision = pg_store.canonical_revisions_as_of(
        proposal.source_id, EvidenceScope.fixture, replay.key.effective_cutoff
    )[0]

    assert receipt.subject_count == 2
    assert pg_store.family_relationships(revision.body.subject_node_id)
    slots = {
        row.slot_name: row for row in pg_store.first_party_slots(revision.body.subject_node_id)
    }
    assert slots["children_present"].slot_value == {"count": 1}
    assert slots["multi_generation_tie"].state == "CONFIRMED"
