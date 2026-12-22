from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

from mip_contracts.activation import CAPABILITY_REQUIREMENTS, CapabilityKey
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import (
    ActivationState,
    CapabilityKind,
    CapabilityState,
    EntryKind,
    TransitionTrigger,
)
from mip_contracts.first_party import (
    CandidateAdmission,
    CanonicalApplyKey,
    CanonicalApplyReceipt,
    CanonicalApplyState,
    CanonicalBindingApproval,
    CanonicalEventKind,
    CanonicalMappingBinding,
    DetectorDecisionState,
    DetectorKind,
    FirstPartySourceClass,
    FirstPartySourceRegistration,
    FirstPartySubjectAssignment,
    FirstPartySubjectNode,
    OriginClass,
    canonical_binding_checksum,
)
from mip_contracts.ids import EventId, HouseholdId, PersonId
from mip_contracts.source_chassis import (
    CanonicalObservation,
    EvidenceScope,
    ReplayKey,
    ReplayReceipt,
    ReplayState,
    canonical_json,
    observation_identity,
)
from mip_contracts.testing.conformance.source_chassis import check_source_chassis_store
from mip_ingest.first_party import CanonicalFirstPartyMaterializer
from mip_store.migrations import discover
from mip_store.postgres import PostgresStore


def _seed_spendable_admission(pg_store, *, apply: bool = True):
    from packages.entry.tests.test_phase83_detectors import _revision, _rule

    from mip_contracts.first_party import CanonicalCRMLead
    from mip_entry.first_party import FirstPartyDetectorEngine

    now = datetime(2026, 8, 8, 12, tzinfo=UTC)
    capability = CapabilityKey(kind=CapabilityKind.patron_crm)
    registration = FirstPartySourceRegistration(
        source_id="fixture-source",
        evidence_scope=EvidenceScope.production,
        origin_class=OriginClass.live,
        source_class=FirstPartySourceClass.crm,
        capability=capability,
        registered_at=now,
    )
    pg_store.register_first_party_source(registration)
    subject = FirstPartySubjectNode(
        subject_node_id="prospect",
        source_id=registration.source_id,
        evidence_scope=registration.evidence_scope,
        origin_class=registration.origin_class,
        source_subject_key="prospect",
        provisional_person_id="first-party-person-prospect",
        provisional_household_id="first-party-household-prospect",
        created_at=now,
    )
    pg_store._conn.execute(
        """INSERT INTO first_party_subject_node
           (subject_node_id,source_id,evidence_scope,origin_class,source_subject_key,
            provisional_person_id,provisional_household_id,created_at,subject_json)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            subject.subject_node_id,
            subject.source_id,
            subject.evidence_scope.value,
            subject.origin_class.value,
            subject.source_subject_key,
            subject.provisional_person_id,
            subject.provisional_household_id,
            subject.created_at,
            Jsonb(subject.model_dump(mode="json")),
        ),
    )
    policy = _rule(DetectorKind.inbound_lead)
    pg_store.persist_detector_policy(policy)
    lead = _revision(
        CanonicalCRMLead(
            logical_source_event_key="lead",
            effective_at=now,
            subject_node_id="prospect",
            lead_key="lead",
            received_at=now,
        ),
        "lead-production",
        scope=EvidenceScope.production,
        origin=OriginClass.live,
    )
    decision, admission = FirstPartyDetectorEngine(policy).evaluate(
        (lead,),
        cutoff=now,
        decided_at=now,
        provisional_households={subject.subject_node_id: subject.provisional_household_id},
        admit_production=True,
    )
    eligible = decision[0]
    pg_store._conn.execute(
        """INSERT INTO detector_decision
           (decision_id,detector,state,subject_node_id,evidence_scope,origin_class,policy_version,
            policy_checksum,applied_config_checksum,reason_input_checksum,cutoff,strength,
            prior_decision_id,invalidating_revision_id,decided_at,decision_json)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            eligible.decision_id,
            eligible.detector.value,
            eligible.state.value,
            eligible.subject_node_id,
            eligible.evidence_scope.value,
            eligible.origin_class.value,
            eligible.policy_version,
            eligible.policy_checksum,
            eligible.applied_config_checksum,
            eligible.reason_input_checksum,
            eligible.cutoff,
            eligible.strength,
            eligible.prior_decision_id,
            eligible.invalidating_revision_id,
            eligible.decided_at,
            Jsonb(eligible.model_dump(mode="json")),
        ),
    )
    capability_fingerprint = "f" * 64
    effect = admission[0].model_copy(update={"capability_fingerprint": capability_fingerprint})
    assignment = FirstPartySubjectAssignment(
        assignment_id="assignment-prospect",
        subject_node_id=subject.subject_node_id,
        assignment_method="source_local_provisional",
        product_person_id=subject.provisional_person_id,
        product_household_id=subject.provisional_household_id,
        evidence_scope=EvidenceScope.production,
        evidence_ref=effect.effect_id,
        assigned_at=now,
    )
    pg_store._conn.execute(
        """INSERT INTO first_party_subject_assignment
           (assignment_id,subject_node_id,assignment_method,product_person_id,
            product_household_id,evidence_scope,evidence_ref,assigned_at,assignment_json)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            assignment.assignment_id,
            assignment.subject_node_id,
            assignment.assignment_method,
            assignment.product_person_id,
            assignment.product_household_id,
            assignment.evidence_scope.value,
            assignment.evidence_ref,
            assignment.assigned_at,
            Jsonb(assignment.model_dump(mode="json")),
        ),
    )
    pg_store._conn.execute("SET SESSION AUTHORIZATION activation_operator")
    try:
        for sequence, predicate in enumerate(
            CAPABILITY_REQUIREMENTS[capability.kind][ActivationState.active], start=1
        ):
            pg_store._conn.execute(
                """INSERT INTO activation_requirement_observation
                   (observation_id,event_seq,capability_kind,predicate_kind,inspected,satisfied,
                    subject,observed,observed_at,request_fingerprint)
                   VALUES (%s,%s,%s,%s,true,true,'test','satisfied',%s,%s)""",
                (
                    f"phase83-predicate-{predicate.value}",
                    sequence,
                    capability.kind.value,
                    predicate.value,
                    now,
                    (str(sequence) * 64),
                ),
            )
        pg_store._conn.execute(
            """INSERT INTO activation_transition
               (transition_id,event_seq,capability_kind,prior_state,new_state,actor,evidence_ref,
                config_checksum,capability_fingerprint,trigger,observed_state,
                request_fingerprint,recorded_at)
               VALUES ('phase83-active',10,%s,'disabled','active','test','test',%s,%s,
                       'requirement','active',%s,%s)""",
            (
                capability.kind.value,
                policy.applied_config_checksum,
                capability_fingerprint,
                "e" * 64,
                now,
            ),
        )
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")
    pg_store._conn.commit()
    if apply:
        pg_store.apply_candidate_admissions((effect,))
    return subject, eligible, effect


def _append_observed_activation_transition(
    pg_store,
    *,
    transition_id: str,
    event_seq: int,
    observed_state: CapabilityState,
    fingerprint: str,
) -> None:
    pg_store._conn.execute("SET SESSION AUTHORIZATION activation_operator")
    try:
        pg_store._conn.execute(
            """INSERT INTO activation_transition
               (transition_id,event_seq,capability_kind,prior_state,new_state,actor,evidence_ref,
                config_checksum,capability_fingerprint,trigger,observed_state,
                request_fingerprint,recorded_at)
               VALUES (%s,%s,'patron_crm','active','active','test',%s,%s,%s,%s,%s,%s,%s)""",
            (
                transition_id,
                event_seq,
                transition_id,
                "a" * 64,
                fingerprint,
                TransitionTrigger.requirement.value,
                observed_state.value,
                str(event_seq % 10) * 64,
                datetime.now(tz=UTC),
            ),
        )
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")


def _withdraw(pg_store, eligible, effect):
    at = eligible.decided_at + timedelta(minutes=1)
    decision = eligible.model_copy(
        update={
            "decision_id": eligible.decision_id + "-withdrawn",
            "state": DetectorDecisionState.withdrawn,
            "prior_decision_id": eligible.decision_id,
            "decided_at": at,
        }
    )
    pg_store._conn.execute(
        """INSERT INTO detector_decision
           (decision_id,detector,state,subject_node_id,evidence_scope,origin_class,policy_version,
            policy_checksum,applied_config_checksum,reason_input_checksum,cutoff,strength,
            prior_decision_id,invalidating_revision_id,decided_at,decision_json)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            decision.decision_id,
            decision.detector.value,
            decision.state.value,
            decision.subject_node_id,
            decision.evidence_scope.value,
            decision.origin_class.value,
            decision.policy_version,
            decision.policy_checksum,
            decision.applied_config_checksum,
            decision.reason_input_checksum,
            decision.cutoff,
            decision.strength,
            decision.prior_decision_id,
            decision.invalidating_revision_id,
            decision.decided_at,
            Jsonb(decision.model_dump(mode="json")),
        ),
    )
    withdrawal_id = effect.effect_id + "-withdrawn"
    withdrawal = CandidateAdmission(
        effect_id=withdrawal_id,
        decision_id=decision.decision_id,
        subject_node_id=effect.subject_node_id,
        provisional_household_id=effect.provisional_household_id,
        evidence_scope=effect.evidence_scope,
        origin_class=effect.origin_class,
        applied_config_checksum=effect.applied_config_checksum,
        candidate_event=CandidateEvent(
            household=HouseholdId(effect.provisional_household_id),
            person=PersonId(str(effect.candidate_event.person)),
            kind=EntryKind.inbound_lead,
            strength=effect.candidate_event.strength,
            evidence_ref=EventId(withdrawal_id),
            fired_at=at,
            cooldown_until=at,
            surfaced_by="withdrawal test",
        ),
        state="withdrawn",
        withdraws_effect_id=effect.effect_id,
        admitted_at=at,
        withdrawn_at=at,
    )
    pg_store._conn.commit()
    pg_store.apply_candidate_admissions((withdrawal,))


def test_runtime_raw_sql_cannot_forge_mapping_canonical_decision_or_queue_state(
    pg_store,
) -> None:
    semantic_tables = (
        "canonical_mapping_binding",
        "canonical_binding_approval",
        "canonical_first_party_event",
        "canonical_event_revision",
        "detector_policy",
        "detector_decision",
        "candidate_admission_history",
    )
    pg_store._conn.execute("SET ROLE operator")
    try:
        for table in semantic_tables:
            allowed = pg_store._conn.execute(
                "SELECT has_table_privilege(current_user,%s,'INSERT') AS allowed", (table,)
            ).fetchone()["allowed"]
            assert not allowed, table
        forbidden_functions = (
            "first_party_register_source(name,jsonb)",
            "first_party_propose_binding(name,jsonb)",
            "first_party_claim_apply(name,jsonb,text)",
            "first_party_persist_policy(name,jsonb)",
            "first_party_persist_configured_policy(name,jsonb,jsonb,text)",
            "first_party_append_decisions(name,jsonb)",
            "first_party_apply_admissions(name,jsonb)",
            "first_party_complete_apply(name,jsonb,text,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb,jsonb)",
        )
        for function in forbidden_functions:
            assert not pg_store._conn.execute(
                "SELECT has_function_privilege(current_user,%s,'EXECUTE') AS allowed",
                (function,),
            ).fetchone()["allowed"], function
        assert pg_store._conn.execute(
            "SELECT has_function_privilege(current_user,"
            "'first_party_lock_and_validate_admission(name,text)','EXECUTE') AS allowed"
        ).fetchone()["allowed"]
        before = pg_store._conn.execute("SELECT count(*) AS n FROM candidate_queue").fetchone()["n"]
        fixture_admission = {
            "effect_id": "forged-effect",
            "decision_id": "forged-decision",
            "subject_node_id": "forged-subject",
            "provisional_household_id": "forged-household",
            "evidence_scope": "fixture",
            "origin_class": "synthetic",
            "state": "eligible",
            "admitted_at": "2026-08-08T12:00:00Z",
            "withdrawn_at": None,
        }
        with pytest.raises(psycopg.Error, match="permission denied"):
            pg_store._conn.execute(
                "SELECT first_party_apply_admissions('public',%s)",
                (Jsonb([fixture_admission]),),
            )
        after = pg_store._conn.execute("SELECT count(*) AS n FROM candidate_queue").fetchone()["n"]
        assert after == before
    finally:
        pg_store._conn.execute("RESET ROLE")


def test_first_party_writer_authority_is_distinct_exact_and_mixed_role_fail_closed(
    pg_store, destructive_postgres_guard
) -> None:
    pg_store._conn.execute("SET SESSION AUTHORIZATION first_party_writer")
    try:
        posture = pg_store.first_party_principal_posture()
        assert posture.first_party_authority_allowed
        assert not posture.runtime_authority_allowed
        pg_store.require_first_party_mutation_authority()
        assert not pg_store._conn.execute(
            "SELECT has_table_privilege(current_user,'candidate_admission_history','INSERT') "
            "AS allowed"
        ).fetchone()["allowed"]
        assert not pg_store._conn.execute(
            "SELECT has_function_privilege(current_user,"
            "'first_party_append_decisions(name,jsonb)','EXECUTE') AS allowed"
        ).fetchone()["allowed"]
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")

    mixed = f"phase83_mixed_{uuid4().hex}"
    destructive_postgres_guard.execute(
        pg_store._conn,
        sql.SQL("CREATE ROLE {} NOLOGIN INHERIT").format(sql.Identifier(mixed)),
        scope="primary",
        family="create-role",
    )
    pg_store._conn.execute(
        sql.SQL("GRANT first_party_writer,operator TO {}").format(sql.Identifier(mixed))
    )
    pg_store._conn.execute(sql.SQL("SET SESSION AUTHORIZATION {}").format(sql.Identifier(mixed)))
    try:
        assert not pg_store.first_party_principal_posture().first_party_authority_allowed
        with pytest.raises(psycopg.Error, match="isolated first_party_writer"):
            pg_store._conn.execute(
                "SELECT first_party_register_source('public',%s)",
                (Jsonb({"source_id": "forged"}),),
            )
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")
        destructive_postgres_guard.execute(
            pg_store._conn,
            sql.SQL("DROP ROLE {}").format(sql.Identifier(mixed)),
            scope="primary",
            family="drop-role",
        )


def test_first_party_writer_posture_rejects_direct_inherited_and_public_acl_expansion(
    pg_store, destructive_postgres_guard
) -> None:
    def allowed() -> bool:
        pg_store._conn.execute("SET SESSION AUTHORIZATION first_party_writer")
        try:
            return pg_store.first_party_principal_posture().first_party_authority_allowed
        finally:
            pg_store._conn.execute("RESET SESSION AUTHORIZATION")

    assert allowed()
    mutations = (
        (
            "GRANT SELECT ON candidate_queue TO first_party_writer",
            "REVOKE SELECT ON candidate_queue FROM first_party_writer",
        ),
        (
            "GRANT UPDATE (policy_checksum) ON detector_policy TO first_party_writer",
            "REVOKE UPDATE (policy_checksum) ON detector_policy FROM first_party_writer",
        ),
        (
            "GRANT USAGE ON SEQUENCE activation_event_seq TO first_party_writer",
            "REVOKE USAGE ON SEQUENCE activation_event_seq FROM first_party_writer",
        ),
        (
            "GRANT EXECUTE ON FUNCTION first_party_apply_admissions(name,jsonb) "
            "TO first_party_writer",
            "REVOKE EXECUTE ON FUNCTION first_party_apply_admissions(name,jsonb) "
            "FROM first_party_writer",
        ),
        (
            "GRANT CREATE ON SCHEMA public TO first_party_writer",
            "REVOKE CREATE ON SCHEMA public FROM first_party_writer",
        ),
        (
            "GRANT SELECT ON candidate_queue TO PUBLIC",
            "REVOKE SELECT ON candidate_queue FROM PUBLIC",
        ),
        (
            "GRANT SELECT ON detector_policy TO first_party_writer WITH GRANT OPTION",
            "REVOKE GRANT OPTION FOR SELECT ON detector_policy FROM first_party_writer",
        ),
    )
    for grant, revoke in mutations:
        pg_store._conn.execute(grant)
        try:
            assert not allowed(), grant
        finally:
            pg_store._conn.execute(revoke)
        assert allowed(), revoke

    database = pg_store._conn.info.dbname
    pg_store._conn.execute(
        sql.SQL("GRANT CREATE ON DATABASE {} TO first_party_writer").format(
            sql.Identifier(database)
        )
    )
    try:
        assert not allowed()
    finally:
        pg_store._conn.execute(
            sql.SQL("REVOKE CREATE ON DATABASE {} FROM first_party_writer").format(
                sql.Identifier(database)
            )
        )
    assert allowed()

    inherited = f"phase83_inherited_{uuid4().hex}"
    destructive_postgres_guard.execute(
        pg_store._conn,
        sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(inherited)),
        scope="primary",
        family="create-role",
    )
    pg_store._conn.execute(
        sql.SQL("GRANT {} TO first_party_writer").format(sql.Identifier(inherited))
    )
    try:
        assert not allowed()
    finally:
        pg_store._conn.execute(
            sql.SQL("REVOKE {} FROM first_party_writer").format(sql.Identifier(inherited))
        )
        destructive_postgres_guard.execute(
            pg_store._conn,
            sql.SQL("DROP ROLE {}").format(sql.Identifier(inherited)),
            scope="primary",
            family="drop-role",
        )
    assert allowed()


def test_phase83_migration_is_equivalent_on_fresh_upgrade_and_alternate_schema_replay(
    pg_store,
) -> None:
    versions = [migration.version for migration in discover()]
    assert versions == [
        "0001_baseline",
        "0002_remove_consent_and_suppression",
        "0003_bootstrap_research_batches",
        "0004_runtime_schema_ledger_read",
        "0005_profile_slot_adoption_collision",
        "0006_profile_research_anchor",
        "0007_retrieval_promotion",
        "0008_research_claim_source_title",
        "0009_slot_profile_fact_owner_unprofiled",
        "0010_identity_slot_assignment_effective_fact_owner",
        "0011_street_address_admissible",
        "0012_slot_profile_fact_owner_effective",
        "0013_admit_evidence_across_layers",
        "0014_scoped_capability_activation_facts",
        "0015_research_anchor_label",
        "0016_activation_state_reconciler",
        "0017_undated_research_relationships",
        "0018_attributed_note_history",
        "0019_access_copresence_predicates",
        "0020_autonomous_adoption",
        "0021_atomic_source_replay_chunks",
        "0022_batch_assembly_report",
        "0023_phase85_effect_authorization",
        "0024_retention_classification_history",
        "0025_learning_candidate_families",
        "0026_feature_measurements",
        "0027_affiliation_paths",
        "0028_household_assessment",
        "0029_retrieval_promotion_independent",
        "0030_feature_measurement_fractional_bands",
        "0031_monitor_cycle_schedule",
        "0032_render_review_depth",
        "0033_monitor_subject_result",
        "0034_profile_checksum_collation_and_artifact_references",
    ]
    assert pg_store._conn.execute(
        "SELECT to_regclass('public.canonical_event_revision') IS NOT NULL AS installed"
    ).fetchone()["installed"]
    assert pg_store._conn.execute(
        "SELECT to_regclass('public.candidate_admission_history') IS NOT NULL AS installed"
    ).fetchone()["installed"]
    assert pg_store._conn.execute(
        "SELECT first_party_scope_origin_valid('fixture','synthetic') AS valid"
    ).fetchone()["valid"]
    assert not pg_store._conn.execute(
        "SELECT has_table_privilege('operator',"
        "'public.canonical_mapping_binding','INSERT') AS allowed"
    ).fetchone()["allowed"]


def test_memory_and_postgres_first_party_stores_pass_the_same_conformance_suite(
    pg_store, dsn: str
) -> None:
    from packages.ingest.tests.test_phase83_canonical_first_party import (
        _approve_binding,
        _lead_fields,
        _seed_phase82,
    )

    from mip_contracts.testing import InMemoryStore

    memory = InMemoryStore()
    memory_proposal, memory_replay = _seed_phase82(
        memory, [_lead_fields("lead-memory", "person-memory")]
    )
    memory_binding = _approve_binding(memory, memory_proposal)
    memory_receipt = CanonicalFirstPartyMaterializer(memory).apply(
        replay_id=memory_replay.replay_id,
        binding_id=memory_binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=memory_replay.key.effective_cutoff,
        applied_at=memory_replay.started_at,
    )
    memory_revision = memory.canonical_revisions_as_of(
        memory_proposal.source_id,
        EvidenceScope.fixture,
        memory_replay.key.effective_cutoff,
    )[0]
    memory_subject = memory.first_party_subject(
        str(memory_revision.body.model_dump()["subject_node_id"])
    )
    assert memory_subject is not None
    memory_projection = (
        memory_receipt.subject_count,
        memory_receipt.event_count,
        memory_receipt.revision_count,
        memory_receipt.observation_link_count,
        memory_receipt.fact_count,
        memory_receipt.slot_count,
        len(memory.first_party_facts(memory_subject.subject_node_id)),
        len(memory.first_party_slots(memory_subject.subject_node_id)),
    )

    def approve_mapping(row):
        pg_store._conn.execute("SET SESSION AUTHORIZATION mapping_approver")
        try:
            return pg_store.approve_mapping(row)
        finally:
            pg_store._conn.execute("RESET SESSION AUTHORIZATION")

    check_source_chassis_store(pg_store, approve=approve_mapping)
    replay = pg_store.replay_receipt_by_id("replay-conformance")
    assert replay is not None
    proposal = pg_store.mapping_proposal("mapping-conformance")
    assert proposal is not None
    now = datetime.now(tz=UTC)
    pg_store.register_first_party_source(
        FirstPartySourceRegistration(
            source_id=proposal.source_id,
            evidence_scope=EvidenceScope.fixture,
            origin_class=OriginClass.synthetic,
            source_class=FirstPartySourceClass.crm,
            capability=CapabilityKey(kind=CapabilityKind.patron_crm),
            registered_at=now,
        )
    )
    binding = CanonicalMappingBinding(
        binding_id="binding-pg-conformance",
        source_id=proposal.source_id,
        evidence_scope=proposal.evidence_scope,
        version="v1",
        binding_checksum="0" * 64,
        mapping_id=proposal.mapping_id,
        approved_mapping_checksum=proposal.proposal_checksum,
        event_kind=CanonicalEventKind.crm_lead,
        canonical_schema_version="v1",
        logical_event_key_field="source_record_id",
        subject_key_field="source_record_id",
        subject_target_field="subject_node_id",
        field_map={
            "lead_key": "source_record_id",
            "received_at": "source_record_id",
            "effective_at": "source_record_id",
        },
        proposed_at=now,
    )
    binding = binding.model_copy(update={"binding_checksum": canonical_binding_checksum(binding)})
    assert pg_store.propose_canonical_binding(binding) == binding
    approval = CanonicalBindingApproval(
        approval_id="binding-approval-pg-conformance",
        binding_id=binding.binding_id,
        expected_binding_checksum=binding.binding_checksum,
        actor="mapping_approver",
        decision_ref="decision:phase83-conformance",
        approved_at=now,
    )
    pg_store._conn.execute("SET SESSION AUTHORIZATION mapping_approver")
    try:
        assert pg_store.approve_canonical_binding(approval).binding_id == binding.binding_id
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")
    receipt = CanonicalFirstPartyMaterializer(pg_store).apply(
        replay_id=replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=replay.key.effective_cutoff,
        applied_at=now,
    )
    assert receipt.state.value == "complete"
    assert receipt.event_count == 0 and receipt.quarantine_count == 1
    replay_key = ReplayKey(
        source_id=proposal.source_id,
        mapping_id=proposal.mapping_id,
        approved_proposal_checksum=proposal.proposal_checksum,
        artifact_checksum=replay.key.artifact_checksum,
        parser_version=replay.key.parser_version,
        mapping_version=proposal.version,
        effective_cutoff=now + timedelta(seconds=1),
        evidence_scope=EvidenceScope.fixture,
    )
    running = ReplayReceipt(
        replay_id="replay-phase83-nonempty",
        key=replay_key,
        mapping_id=proposal.mapping_id,
        source_id=proposal.source_id,
        state=ReplayState.running,
        received_count=0,
        parsed_count=0,
        quarantined_count=0,
        canonicalized_count=0,
        schema_fingerprint=replay.schema_fingerprint,
        started_at=now,
        lease_expires_at=now + timedelta(minutes=5),
        claim_token="e" * 64,
    )
    running = pg_store.claim_replay(running)
    fields = {
        "source_record_id": "two",
        "received_at": now.isoformat(),
    }
    observation = CanonicalObservation(
        observation_id=observation_identity(
            source_id=proposal.source_id,
            evidence_scope=EvidenceScope.fixture,
            source_record_id="two",
            mapping_version=proposal.version,
            canonical_fields=fields,
            observed_at=now,
        ),
        replay_id=running.replay_id,
        source_id=proposal.source_id,
        source_record_id="two",
        artifact_checksum=replay.key.artifact_checksum,
        row_ordinal=1,
        mapping_version=proposal.version,
        evidence_scope=EvidenceScope.fixture,
        canonical_fields=fields,
        observed_at=now,
    )
    completed = running.model_copy(
        update={
            "state": ReplayState.complete,
            "received_count": 1,
            "parsed_count": 1,
            "canonicalized_count": 1,
            "completed_at": now,
        }
    )
    pg_store.complete_replay(
        completed,
        (observation,),
        (),
        expected_checkpoint_generation=0,
        checkpoint=None,
    )
    valid_binding = binding.model_copy(
        update={
            "binding_id": "binding-pg-nonempty",
            "version": "v2",
            "binding_checksum": "0" * 64,
            "logical_event_key_field": "source_record_id",
            "subject_key_field": "source_record_id",
            "field_map": {
                "lead_key": "source_record_id",
                "received_at": "received_at",
                "effective_at": "received_at",
            },
        }
    )
    valid_binding = valid_binding.model_copy(
        update={"binding_checksum": canonical_binding_checksum(valid_binding)}
    )
    pg_store.propose_canonical_binding(valid_binding)
    pg_store._conn.execute("SET SESSION AUTHORIZATION mapping_approver")
    try:
        pg_store.approve_canonical_binding(
            CanonicalBindingApproval(
                approval_id="binding-approval-pg-nonempty",
                binding_id=valid_binding.binding_id,
                expected_binding_checksum=valid_binding.binding_checksum,
                actor="mapping_approver",
                decision_ref="decision:phase83-nonempty",
                approved_at=now,
            )
        )
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")
    nonempty = CanonicalFirstPartyMaterializer(pg_store).apply(
        replay_id=running.replay_id,
        binding_id=valid_binding.binding_id,
        origin_class=OriginClass.synthetic,
        effective_cutoff=replay_key.effective_cutoff,
        applied_at=now,
    )
    assert (
        nonempty.subject_count,
        nonempty.event_count,
        nonempty.revision_count,
        nonempty.observation_link_count,
        nonempty.fact_count,
        nonempty.slot_count,
    ) == (1, 1, 1, 1, 1, 1)
    assert nonempty.child_manifest_checksum == nonempty.content_checksum
    race_key = CanonicalApplyKey(
        replay_id=running.replay_id,
        binding_id=valid_binding.binding_id,
        binding_checksum=valid_binding.binding_checksum,
        canonical_schema_version=valid_binding.canonical_schema_version,
        effective_cutoff=replay_key.effective_cutoff + timedelta(seconds=2),
        origin_class=OriginClass.synthetic,
    )
    barrier = Barrier(2)

    def race_claim(index: int):
        connection = PostgresStore.connect(dsn, migrate=False)
        try:
            claim = CanonicalApplyReceipt(
                apply_id="canonical-apply-concurrent-proof",
                key=race_key,
                state=CanonicalApplyState.running,
                claim_token=("a" if index == 0 else "b") * 64,
                attempt=1,
                lease_expires_at=now + timedelta(minutes=5),
                event_count=0,
                revision_count=0,
                quarantine_count=0,
                started_at=now + timedelta(microseconds=index),
            )
            barrier.wait()
            return connection.claim_canonical_apply(claim)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        race_results = tuple(pool.map(race_claim, (0, 1)))
    assert sum(result is not None for result in race_results) == 1
    revision = pg_store.canonical_revisions_as_of(
        proposal.source_id, EvidenceScope.fixture, replay_key.effective_cutoff
    )[0]
    subject = pg_store.first_party_subject(str(revision.body.model_dump()["subject_node_id"]))
    assert subject is not None
    postgres_projection = (
        nonempty.subject_count,
        nonempty.event_count,
        nonempty.revision_count,
        nonempty.observation_link_count,
        nonempty.fact_count,
        nonempty.slot_count,
        len(pg_store.first_party_facts(subject.subject_node_id)),
        len(pg_store.first_party_slots(subject.subject_node_id)),
    )
    assert postgres_projection == memory_projection
    duplicate_key = CanonicalApplyKey(
        replay_id=running.replay_id,
        binding_id=valid_binding.binding_id,
        binding_checksum=valid_binding.binding_checksum,
        canonical_schema_version=valid_binding.canonical_schema_version,
        effective_cutoff=replay_key.effective_cutoff + timedelta(seconds=1),
        origin_class=OriginClass.synthetic,
    )
    duplicate_claim = CanonicalApplyReceipt(
        apply_id="canonical-apply-duplicate-child-proof",
        key=duplicate_key,
        state=CanonicalApplyState.running,
        claim_token="f" * 64,
        attempt=1,
        lease_expires_at=now + timedelta(minutes=5),
        event_count=0,
        revision_count=0,
        quarantine_count=0,
        started_at=now,
    )
    claimed = pg_store.claim_canonical_apply(duplicate_claim)
    assert claimed is not None
    duplicate_manifest = {
        "subjects": [subject.subject_node_id, subject.subject_node_id],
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
    duplicate_checksum = hashlib.sha256(canonical_json(duplicate_manifest).encode()).hexdigest()
    forged_complete = claimed.model_copy(
        update={
            "state": CanonicalApplyState.complete,
            "subject_count": 2,
            "child_manifest_checksum": duplicate_checksum,
            "content_checksum": duplicate_checksum,
            "completed_at": now,
        }
    )
    with pytest.raises(psycopg.Error, match="child identities must be unique"):
        pg_store.complete_canonical_apply(forged_complete, (subject, subject), (), (), (), ())
    assert not pg_store._conn.execute(
        "SELECT first_party_scope_origin_valid('production','synthetic') AS valid"
    ).fetchone()["valid"]


def _queue_candidate_evaluation(store, effect_id: str, suffix: str) -> str:
    from packages.orchestrator.tests.test_atomic_queue import _job, _run, _seed

    revision = _seed(store, effect_id)
    fingerprint = ("1" if suffix == "claim" else "2") * 64
    run = _run(revision, f"phase83-{suffix}", fingerprint)
    job = _job(run.run_id, f"phase83-job-{suffix}").model_copy(
        update={"candidate_effect_id": effect_id}
    )
    store.queue_evaluation(run, job)
    return str(job.job_id)


def _session_subject_lock(connection, subject_id: str, *, acquire: bool) -> None:
    operation = "pg_advisory_lock" if acquire else "pg_advisory_unlock"
    connection.execute(
        f"SELECT {operation}(hashtextextended(%s,0))",
        (f"mip:first-party-subject:{subject_id}",),
    )
    connection.commit()


def test_database_rejects_candidate_seed_job_downgrade_in_both_directions(pg_store) -> None:
    from packages.orchestrator.tests.test_atomic_queue import _job, _run, _seed

    _subject, _decision, effect = _seed_spendable_admission(pg_store)

    legacy_seed = _seed(pg_store)
    legacy_run = _run(legacy_seed, "phase83-legacy-binding", "3" * 64)
    legacy_job = _job(legacy_run.run_id, "phase83-legacy-binding-job")
    pg_store.queue_evaluation(legacy_run, legacy_job)
    with pytest.raises(psycopg.Error, match="must match its immutable seed binding"):
        pg_store._conn.execute(
            "UPDATE evaluation_job SET candidate_effect_id=%s WHERE job_id=%s",
            (effect.effect_id, legacy_job.job_id),
        )

    candidate_seed = _seed(pg_store, effect.effect_id)
    candidate_run = _run(candidate_seed, "phase83-candidate-binding", "4" * 64)
    candidate_job = _job(candidate_run.run_id, "phase83-candidate-binding-job").model_copy(
        update={"candidate_effect_id": effect.effect_id}
    )
    pg_store.queue_evaluation(candidate_run, candidate_job)
    with pytest.raises(psycopg.Error, match="must match its immutable seed binding"):
        pg_store._conn.execute(
            "UPDATE evaluation_job SET candidate_effect_id=NULL WHERE job_id=%s",
            (candidate_job.job_id,),
        )


def test_withdrawal_after_claim_preserves_authorization_and_race_safety(pg_store, dsn: str) -> None:
    """Claim-first persists authorization before the competing withdrawal can commit."""
    subject, decision, effect = _seed_spendable_admission(pg_store)
    job_id = _queue_candidate_evaluation(pg_store, effect.effect_id, "claim")
    assert (
        pg_store._conn.execute(
            "SELECT candidate_effect_id FROM evaluation_job WHERE job_id=%s", (job_id,)
        ).fetchone()["candidate_effect_id"]
        == effect.effect_id
    )
    _session_subject_lock(pg_store._conn, subject.subject_node_id, acquire=True)
    started = Barrier(2)

    def withdraw() -> None:
        store = PostgresStore.connect(dsn, migrate=False)
        try:
            started.wait()
            _withdraw(store, decision, effect)
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(withdraw)
        started.wait()
        try:
            claimed = pg_store.claim_evaluation_job("worker", 60)
        finally:
            _session_subject_lock(pg_store._conn, subject.subject_node_id, acquire=False)
        future.result()
    assert claimed is not None and claimed.candidate_effect_id == effect.effect_id
    event = pg_store._conn.execute(
        "SELECT detail FROM evaluation_job_event WHERE job_id=%s ORDER BY at DESC,event_id DESC LIMIT 1",
        (claimed.job_id,),
    ).fetchone()
    assert event["detail"]["candidate_effect_id"] == effect.effect_id
    assert pg_store.current_candidate_admissions() == ()


def test_withdrawal_committing_first_blocks_the_competing_evaluation_claim(
    pg_store, dsn: str
) -> None:
    """Withdrawal-first makes the exact effect non-current before claim rechecks it."""
    subject, decision, effect = _seed_spendable_admission(pg_store)
    _queue_candidate_evaluation(pg_store, effect.effect_id, "withdrawal")
    withdrawer = PostgresStore.connect(dsn, migrate=False)
    started = Barrier(2)
    try:
        _session_subject_lock(withdrawer._conn, subject.subject_node_id, acquire=True)

        def claim():
            claimant = PostgresStore.connect(dsn, migrate=False)
            try:
                started.wait()
                return claimant.claim_evaluation_job("worker", 60)
            finally:
                claimant.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(claim)
            started.wait()
            _withdraw(withdrawer, decision, effect)
            _session_subject_lock(withdrawer._conn, subject.subject_node_id, acquire=False)
            assert future.result() is None
    finally:
        withdrawer.close()
    row = pg_store._conn.execute(
        "SELECT state FROM evaluation_job WHERE candidate_effect_id=%s", (effect.effect_id,)
    ).fetchone()
    assert row["state"] == "cancelled"


def _append_activation_transition_sql(
    store: PostgresStore,
    *,
    prior: str,
    new: str,
    checksum: str,
    fingerprint: str,
) -> None:
    store._conn.execute("SET SESSION AUTHORIZATION activation_operator")
    try:
        store._conn.execute(
            """INSERT INTO activation_transition
               (transition_id,event_seq,capability_kind,prior_state,new_state,actor,evidence_ref,
                config_checksum,request_fingerprint,recorded_at)
               VALUES (%s,0,'patron_crm',%s,%s,'test','test',%s,%s,now())""",
            (f"transition-{fingerprint[:12]}", prior, new, checksum, fingerprint),
        )
    finally:
        store._conn.execute("RESET SESSION AUTHORIZATION")


def test_postgres_historical_admission_without_scoped_fingerprint_is_refused(pg_store) -> None:
    _subject, _decision, admission = _seed_spendable_admission(pg_store, apply=False)
    historical = admission.model_copy(update={"capability_fingerprint": None})
    with pytest.raises(psycopg.Error, match="lacks live production evidence"):
        pg_store.apply_candidate_admissions((historical,))


def test_postgres_stale_admission_refuses_changed_fingerprint_reactivation(pg_store) -> None:
    _subject, _decision, admission = _seed_spendable_admission(pg_store, apply=False)
    new_fingerprint = "1" * 64
    _append_observed_activation_transition(
        pg_store,
        transition_id="phase83-suspended-new-fingerprint",
        event_seq=11,
        observed_state=CapabilityState.suspended,
        fingerprint=new_fingerprint,
    )
    with pytest.raises(psycopg.Error, match="lacks live production evidence"):
        pg_store.apply_candidate_admissions((admission,))

    _append_observed_activation_transition(
        pg_store,
        transition_id="phase83-reactivated-new-fingerprint",
        event_seq=12,
        observed_state=CapabilityState.active,
        fingerprint=new_fingerprint,
    )
    with pytest.raises(psycopg.Error, match="lacks live production evidence"):
        pg_store.apply_candidate_admissions((admission,))

    current = admission.model_copy(update={"capability_fingerprint": new_fingerprint})
    pg_store.apply_candidate_admissions((current,))
    assert current in pg_store.current_candidate_admissions()


@pytest.mark.parametrize(
    "invalidating_state",
    (
        "inactive",
        "config_drift",
        "latest_authenticated_operator_assignment",
    ),
)
def test_postgres_apply_candidate_admissions_enforces_the_full_live_guard(
    pg_store, invalidating_state: str
) -> None:
    subject, _decision, effect = _seed_spendable_admission(pg_store, apply=False)
    if invalidating_state == "inactive":
        _append_activation_transition_sql(
            pg_store,
            prior="active",
            new="disabled",
            checksum=effect.applied_config_checksum,
            fingerprint="3" * 64,
        )
    elif invalidating_state == "config_drift":
        _append_activation_transition_sql(
            pg_store,
            prior="active",
            new="active",
            checksum="4" * 64,
            fingerprint="5" * 64,
        )
    else:
        replacement = FirstPartySubjectAssignment(
            assignment_id="assignment-authenticated-operator",
            subject_node_id=subject.subject_node_id,
            assignment_method="authenticated_operator",
            product_person_id=subject.provisional_person_id,
            product_household_id=subject.provisional_household_id,
            evidence_scope=EvidenceScope.production,
            evidence_ref="authenticated-operator:test",
            assigned_at=effect.admitted_at + timedelta(seconds=1),
        )
        pg_store._conn.execute(
            """INSERT INTO first_party_subject_assignment
               (assignment_id,subject_node_id,assignment_method,product_person_id,
                product_household_id,evidence_scope,evidence_ref,assigned_at,assignment_json)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                replacement.assignment_id,
                replacement.subject_node_id,
                replacement.assignment_method,
                replacement.product_person_id,
                replacement.product_household_id,
                replacement.evidence_scope.value,
                replacement.evidence_ref,
                replacement.assigned_at,
                Jsonb(replacement.model_dump(mode="json")),
            ),
        )

    with pytest.raises(psycopg.Error, match="lacks live production evidence"):
        pg_store.apply_candidate_admissions((effect,))
    assert pg_store.current_candidate_admissions() == ()
    assert pg_store.queued_candidates() == []


def test_postgres_apply_candidate_admission_rejects_a_stale_decision_dependency(
    pg_store,
) -> None:
    from contextlib import contextmanager

    from packages.ingest.tests.test_phase83_canonical_first_party import (
        _approve_binding,
        _lead_fields,
        _policy,
        _seed_phase82,
    )

    from mip_entry.first_party import FirstPartyDetectorEngine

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

    approved = ApprovalStore()
    fields = _lead_fields("stale-lead", "stale-person")
    proposal, first_replay = _seed_phase82(
        approved,
        [fields],
        evidence_scope=EvidenceScope.production,
        source_id="production-crm",
    )
    binding = _approve_binding(approved, proposal, origin_class=OriginClass.live)
    policy = _policy()
    pg_store.persist_detector_policy(policy)
    engine = FirstPartyDetectorEngine(policy)
    captured: list[tuple[object, object]] = []

    class ActivationContext:
        capability = CapabilityKey(kind=CapabilityKind.patron_crm)

        @contextmanager
        def effect_operation(self, _effect):
            yield

        def authorized_fingerprint(self):
            return "a" * 64

    def decisions_only(revisions, cutoff, households):
        decision_rows, admission_rows = engine.evaluate(
            revisions,
            cutoff=cutoff,
            decided_at=cutoff,
            provisional_households=households,
            admit_production=True,
        )
        captured.append((decision_rows[0], admission_rows[0]))
        return decision_rows, ()

    CanonicalFirstPartyMaterializer(pg_store).apply(
        replay_id=first_replay.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.live,
        effective_cutoff=first_replay.key.effective_cutoff,
        applied_at=first_replay.completed_at or first_replay.started_at,
        decision_builder=decisions_only,
        activation_context=ActivationContext(),
    )
    decision, effect = captured[0]
    subject = pg_store.first_party_subject(decision.subject_node_id)
    assert subject is not None
    assignment = FirstPartySubjectAssignment(
        assignment_id="assignment-stale-dependency",
        subject_node_id=subject.subject_node_id,
        assignment_method="source_local_provisional",
        product_person_id=subject.provisional_person_id,
        product_household_id=subject.provisional_household_id,
        evidence_scope=EvidenceScope.production,
        evidence_ref=effect.effect_id,
        assigned_at=effect.admitted_at,
    )
    pg_store._conn.execute(
        """INSERT INTO first_party_subject_assignment
           (assignment_id,subject_node_id,assignment_method,product_person_id,
            product_household_id,evidence_scope,evidence_ref,assigned_at,assignment_json)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            assignment.assignment_id,
            assignment.subject_node_id,
            assignment.assignment_method,
            assignment.product_person_id,
            assignment.product_household_id,
            assignment.evidence_scope.value,
            assignment.evidence_ref,
            assignment.assigned_at,
            Jsonb(assignment.model_dump(mode="json")),
        ),
    )
    pg_store._conn.execute("SET SESSION AUTHORIZATION activation_operator")
    try:
        for sequence, gate in enumerate(("source_contract", "identity_map"), start=1):
            pg_store._conn.execute(
                """INSERT INTO activation_gate_evidence
                   (evidence_id,event_seq,capability_kind,gate_kind,satisfied,decision_ref,
                    evidence_ref,actor,request_fingerprint,recorded_at)
                   VALUES (%s,%s,'patron_crm',%s,true,'test','test','test',%s,%s)""",
                (f"stale-gate-{gate}", sequence, gate, str(sequence) * 64, effect.admitted_at),
            )
        pg_store._conn.execute(
            """INSERT INTO activation_transition
               (transition_id,event_seq,capability_kind,prior_state,new_state,actor,evidence_ref,
                config_checksum,request_fingerprint,recorded_at)
               VALUES ('stale-active',3,'patron_crm','disabled','active','test','test',%s,%s,%s)""",
            (policy.applied_config_checksum, "6" * 64, effect.admitted_at),
        )
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")

    second_started = first_replay.key.effective_cutoff + timedelta(seconds=1)
    second_key = first_replay.key.model_copy(
        update={"effective_cutoff": second_started + timedelta(days=1)}
    )
    running = ReplayReceipt(
        replay_id="replay-stale-newer",
        key=second_key,
        mapping_id=proposal.mapping_id,
        source_id=proposal.source_id,
        state=ReplayState.running,
        received_count=0,
        parsed_count=0,
        quarantined_count=0,
        canonicalized_count=0,
        schema_fingerprint=first_replay.schema_fingerprint,
        started_at=second_started,
        lease_expires_at=second_started + timedelta(minutes=5),
        claim_token="7" * 64,
    )
    claimed = pg_store.claim_replay(running)
    newer_fields = dict(fields)
    newer_fields["received_at"] = second_started.isoformat()
    observation = CanonicalObservation(
        observation_id=observation_identity(
            source_id=proposal.source_id,
            evidence_scope=EvidenceScope.production,
            source_record_id="stale-person",
            mapping_version=proposal.version,
            canonical_fields=newer_fields,
            observed_at=second_started,
        ),
        replay_id=running.replay_id,
        source_id=proposal.source_id,
        source_record_id="stale-person",
        artifact_checksum=second_key.artifact_checksum,
        row_ordinal=0,
        mapping_version=proposal.version,
        evidence_scope=EvidenceScope.production,
        canonical_fields=newer_fields,
        observed_at=second_started,
    )
    assert claimed is not None
    pg_store.complete_replay(
        claimed.model_copy(
            update={
                "state": ReplayState.complete,
                "received_count": 1,
                "parsed_count": 1,
                "canonicalized_count": 1,
                "completed_at": second_started,
            }
        ),
        (observation,),
        (),
        expected_checkpoint_generation=0,
        checkpoint=None,
    )
    CanonicalFirstPartyMaterializer(pg_store).apply(
        replay_id=running.replay_id,
        binding_id=binding.binding_id,
        origin_class=OriginClass.live,
        effective_cutoff=second_key.effective_cutoff,
        applied_at=second_started,
        decision_builder=lambda revisions, cutoff, households: (
            engine.evaluate(
                revisions,
                cutoff=cutoff,
                decided_at=cutoff,
                provisional_households=households,
                admit_production=True,
            )[0],
            (),
        ),
        activation_context=ActivationContext(),
    )

    with pytest.raises(psycopg.Error, match="lacks live production evidence"):
        pg_store.apply_candidate_admissions((effect,))
    assert pg_store.current_candidate_admissions() == ()


def test_candidate_execution_claim_linearizes_activation_revocation_and_config_drift(
    pg_store, dsn: str
) -> None:
    subject, _decision, effect = _seed_spendable_admission(pg_store)
    mutation_started = Barrier(2)

    def revoke() -> None:
        store = PostgresStore.connect(dsn, migrate=False)
        try:
            mutation_started.wait()
            _append_activation_transition_sql(
                store,
                prior="active",
                new="disabled",
                checksum=effect.applied_config_checksum,
                fingerprint="7" * 64,
            )
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with pg_store.candidate_execution(subject.provisional_household_id, effect.effect_id):
            future = pool.submit(revoke)
            mutation_started.wait()
            assert not future.done(), "activation revocation must wait behind the spend claim"
            assert pg_store.validate_candidate_execution(
                subject.provisional_household_id, effect.effect_id
            )
        future.result()

    assert not pg_store.validate_candidate_execution(
        subject.provisional_household_id, effect.effect_id
    )
    _append_activation_transition_sql(
        pg_store,
        prior="disabled",
        new="active",
        checksum="8" * 64,
        fingerprint="9" * 64,
    )
    with (
        pytest.raises(PermissionError, match="no longer spendable"),
        pg_store.candidate_execution(subject.provisional_household_id, effect.effect_id),
    ):
        raise AssertionError("config-drifted admission must not enter its effect scope")


def test_new_required_predicate_after_activation_immediately_closes_candidate_admission(
    pg_store,
) -> None:
    subject, _decision, effect = _seed_spendable_admission(pg_store)
    assert pg_store.validate_candidate_execution(subject.provisional_household_id, effect.effect_id)
    pg_store._conn.execute(
        "INSERT INTO activation_required_predicate(capability_kind,declared_mode,predicate_kind) "
        "VALUES ('patron_crm','active','execution_receipt_recent')"
    )
    try:
        assert not pg_store.validate_candidate_execution(
            subject.provisional_household_id, effect.effect_id
        )
    finally:
        pg_store._conn.execute(
            "DELETE FROM activation_required_predicate "
            "WHERE capability_kind='patron_crm' AND declared_mode='active' "
            "AND predicate_kind='execution_receipt_recent'"
        )


def test_configured_policy_persists_the_actual_app_config_numeric_spelling(pg_store) -> None:
    from packages.entry.tests.test_phase83_detectors import _rule

    from mip_contracts.config import AppConfig, FirstPartyConfig, WorkbenchConfig
    from mip_contracts.first_party import DetectorKind
    from mip_orchestrator.first_party import build_first_party_policy

    configured_rule = _rule(DetectorKind.inbound_lead).rules[0]
    config = AppConfig(
        workbench=WorkbenchConfig(request_pool_timeout_seconds=100.0),
        first_party=FirstPartyConfig(
            policy_version="configured-numeric-v1",
            policy_created_at=datetime(2026, 8, 8, 12, tzinfo=UTC),
            rules=(configured_rule,),
            stronger_entry_order=(DetectorKind.inbound_lead,),
        ),
    )
    policy = build_first_party_policy(config)
    reviewed = config.model_dump(mode="json", exclude_none=False)
    canonical = __import__("json").dumps(
        reviewed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert '"request_pool_timeout_seconds":100.0' in canonical

    stored = pg_store.persist_configured_detector_policy(policy, reviewed)
    assert stored == policy


def test_direct_sql_candidate_seed_rejects_an_effect_withdrawn_after_prior_seed(pg_store) -> None:
    from packages.orchestrator.tests.test_atomic_queue import _seed

    from mip_contracts.evaluation import seed_revision_content_hash

    _subject, decision, effect = _seed_spendable_admission(pg_store)
    prior = _seed(pg_store, effect.effect_id)
    _withdraw(pg_store, decision, effect)
    assert prior.created_at is not None
    attempted = prior.model_copy(
        update={
            "revision_id": f"{prior.revision_id}-withdrawn-replay",
            "version": prior.version + 1,
            "supersedes_seed_revision_id": prior.revision_id,
            "created_at": prior.created_at + timedelta(seconds=1),
        }
    )
    attempted = attempted.model_copy(
        update={
            "content_hash": seed_revision_content_hash(
                identity=attempted.identity,
                assertions=attempted.assertions,
                research_seed=attempted.research_seed,
                candidate_effect_id=attempted.candidate_effect_id,
            )
        }
    )
    with pytest.raises(psycopg.Error, match="currently spendable admission"):
        pg_store._conn.execute(
            """INSERT INTO evaluation_seed_revision
               (revision_id,subject_id,version,identity,assertions,research_seed,
                research_seed_json,content_hash,candidate_effect_id,
                supersedes_seed_revision_id,created_at,created_by)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                attempted.revision_id,
                attempted.subject_id,
                attempted.version,
                Jsonb(attempted.identity.model_dump(mode="json")),
                Jsonb([item.model_dump(mode="json") for item in attempted.assertions]),
                Jsonb(attempted.research_seed.__dict__),
                attempted.research_seed_json,
                attempted.content_hash,
                attempted.candidate_effect_id,
                attempted.supersedes_seed_revision_id,
                attempted.created_at,
                attempted.created_by,
            ),
        )


def test_candidate_seed_committing_first_linearizes_before_synchronized_withdrawal(
    pg_store, dsn: str
) -> None:
    from packages.orchestrator.tests.test_atomic_queue import _seed

    subject, decision, effect = _seed_spendable_admission(pg_store)
    _session_subject_lock(pg_store._conn, subject.subject_node_id, acquire=True)
    started = Barrier(2)

    def withdraw() -> None:
        store = PostgresStore.connect(dsn, migrate=False)
        try:
            started.wait()
            _withdraw(store, decision, effect)
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(withdraw)
        started.wait()
        revision = _seed(pg_store, effect.effect_id)
        assert not future.done(), "withdrawal must wait behind seed append's subject lock"
        _session_subject_lock(pg_store._conn, subject.subject_node_id, acquire=False)
        future.result()
    assert pg_store.seed_revision(revision.revision_id) == revision
    assert not pg_store.candidate_admission_allowed(effect.effect_id)


def test_synchronized_withdrawal_committing_first_blocks_candidate_seed_append(
    pg_store, dsn: str
) -> None:
    from packages.orchestrator.tests.test_atomic_queue import _seed

    subject, decision, effect = _seed_spendable_admission(pg_store)
    withdrawer = PostgresStore.connect(dsn, migrate=False)
    _session_subject_lock(withdrawer._conn, subject.subject_node_id, acquire=True)
    started = Barrier(2)

    def seed_after_lock():
        store = PostgresStore.connect(dsn, migrate=False)
        try:
            started.wait()
            return _seed(store, effect.effect_id)
        finally:
            store.close()

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(seed_after_lock)
            started.wait()
            _withdraw(withdrawer, decision, effect)
            _session_subject_lock(withdrawer._conn, subject.subject_node_id, acquire=False)
            with pytest.raises(
                (ValueError, psycopg.Error), match="(not currently spendable|currently spendable)"
            ):
                future.result()
    finally:
        withdrawer.close()


def test_late_historical_apply_keeps_the_globally_newest_postgres_slot(pg_store) -> None:
    from packages.ingest.tests.test_phase83_canonical_first_party import (
        _newer_then_late_historical_slot_proof,
    )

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

    _newer_then_late_historical_slot_proof(ApprovalStore())


def test_admission_guard_rejects_caller_owned_schema_and_function_shadow(
    pg_store, destructive_postgres_guard
) -> None:
    schema = f"phase83_attacker_{uuid4().hex}"
    destructive_postgres_guard.execute(
        pg_store._conn,
        sql.SQL("CREATE SCHEMA {} AUTHORIZATION operator").format(sql.Identifier(schema)),
        scope="primary",
        family="create-schema",
    )
    pg_store._conn.execute("SET ROLE operator")
    try:
        pg_store._conn.execute(
            sql.SQL("CREATE TABLE {}.candidate_admission_history(effect_id text)").format(
                sql.Identifier(schema)
            )
        )
        pg_store._conn.execute(
            sql.SQL("CREATE TABLE {}.candidate_queue(evidence_ref text)").format(
                sql.Identifier(schema)
            )
        )
        pg_store._conn.execute(
            sql.SQL(
                "CREATE FUNCTION {}.first_party_admission_allowed(name,jsonb) "
                "RETURNS boolean LANGUAGE sql AS 'SELECT true'"
            ).format(sql.Identifier(schema))
        )
        assert not pg_store._conn.execute(
            "SELECT public.first_party_lock_and_validate_admission(%s,'forged') AS allowed",
            (schema,),
        ).fetchone()["allowed"]
    finally:
        pg_store._conn.execute("RESET ROLE")
        destructive_postgres_guard.execute(
            pg_store._conn,
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)),
            scope="primary",
            family="drop-schema",
        )
