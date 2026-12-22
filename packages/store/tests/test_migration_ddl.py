"""Static assertions over the ADR-0026 reset baseline.

These checks pin the final schema rather than the historical ALTER sequence. Runtime and
cross-store suites exercise the same rails against PostgreSQL and the in-memory store.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from mip_contracts.backtest import (
    BacktestLabelClass,
    BacktestRunState,
    BacktestVariant,
    LabelExclusionReason,
)
from mip_contracts.domain import FactHalf
from mip_contracts.enums import (
    ActivationGateKind,
    ActivationState,
    AnchorKind,
    CallSite,
    CapabilityKind,
    CapabilityState,
    ClaimCategory,
    ClaimConfidence,
    CommercialBasis,
    DateStatus,
    Disposition,
    EntryKind,
    EventKind,
    FootprintVerdict,
    IdentitySourceKind,
    IdentityStatus,
    MatchState,
    MergeDecisionMethod,
    OutcomeKind,
    PersonKind,
    PersonStatus,
    Quadrant,
    RenderKind,
    RenderStatus,
    RequirementPredicateKind,
    ResearchClaimState,
    ResolvedBy,
    ReviewState,
    RunKind,
    RunOutcome,
    Sensitivity,
    SignalFamily,
    SlotState,
    SourceKind,
    StageStatus,
    TaskKind,
    TieKind,
    Tier,
    TransitionTrigger,
    TTLClass,
)
from mip_contracts.first_party import CanonicalEventKind, DetectorDecisionState
from mip_contracts.learning import LearningCandidateKind
from mip_contracts.operational import AlertId, OperationalStage
from mip_contracts.outcomes import RateDecisionState
from mip_contracts.store import WRITER_REGISTRY
from mip_store import discover

MIGRATIONS = discover()
RAW_DDL = "\n".join(migration.sql for migration in MIGRATIONS)
DDL = RAW_DDL.replace("public.", "")
REMOVAL_DDL = next(
    migration.sql
    for migration in MIGRATIONS
    if migration.version == "0002_remove_consent_and_suppression"
)

ENUM_TYPES = {
    "capability_kind": CapabilityKind,
    "activation_state": ActivationState,
    "activation_gate_kind": ActivationGateKind,
    "capability_state": CapabilityState,
    "activation_trigger": TransitionTrigger,
    "requirement_predicate_kind": RequirementPredicateKind,
    "commercial_basis": CommercialBasis,
    "person_kind": PersonKind,
    "person_status": PersonStatus,
    "canonical_event_kind": CanonicalEventKind,
    "detector_decision_state": DetectorDecisionState,
    "operational_alert_id": AlertId,
    "operational_stage": OperationalStage,
    "phase85_rate_state": RateDecisionState,
    "fact_half": FactHalf,
    "sensitivity": Sensitivity,
    "source_kind": SourceKind,
    "date_status": DateStatus,
    "slot_state": SlotState,
    "resolved_by": ResolvedBy,
    "signal_family": SignalFamily,
    "entry_kind": EntryKind,
    "call_site": CallSite,
    "identity_status": IdentityStatus,
    "identity_source_kind": IdentitySourceKind,
    "merge_decision_method": MergeDecisionMethod,
    "footprint_verdict": FootprintVerdict,
    "run_outcome": RunOutcome,
    "review_state": ReviewState,
    "run_kind": RunKind,
    "claim_category": ClaimCategory,
    "claim_confidence": ClaimConfidence,
    "research_claim_state": ResearchClaimState,
    "tier": Tier,
    "quadrant": Quadrant,
    "stage_status": StageStatus,
    "render_kind": RenderKind,
    "render_status": RenderStatus,
    "match_state": MatchState,
    "event_kind": EventKind,
    "anchor_kind": AnchorKind,
    "tie_kind": TieKind,
    "outcome_kind": OutcomeKind,
    "disposition": Disposition,
    "task_kind": TaskKind,
    "ttl_class": TTLClass,
    "backtest_label_class": BacktestLabelClass,
    "backtest_label_exclusion_reason": LabelExclusionReason,
    "backtest_variant": BacktestVariant,
    "backtest_run_state": BacktestRunState,
    "learning_candidate_kind": LearningCandidateKind,
}


def _enum_labels(type_name: str) -> list[str]:
    matches = re.findall(
        rf"CREATE TYPE\s+{type_name}\s+AS ENUM\s*\((.*?)\);",
        DDL,
        re.DOTALL | re.IGNORECASE,
    )
    assert matches, f"migration series defines no enum type {type_name!r}"
    labels = re.findall(r"'([^']+)'", matches[-1])
    labels.extend(
        re.findall(
            rf"ALTER TYPE\s+(?:public\.)?{type_name}\s+ADD VALUE\s+"
            rf"(?:IF NOT EXISTS\s+)?'([^']+)'",
            RAW_DDL,
            re.IGNORECASE,
        )
    )
    return labels


def _columns_of(table: str) -> str:
    match = re.search(rf"CREATE TABLE\s+{table}\s*\((.*?)\n\);", DDL, re.DOTALL | re.IGNORECASE)
    assert match is not None, f"baseline defines no table {table!r}"
    return match.group(1)


def _function_body(name: str) -> str:
    matches = re.findall(
        rf"CREATE(?:\s+OR\s+REPLACE)?\s+FUNCTION\s+{name}\(.*?\).*?AS \$(.*?)\$;",
        DDL,
        re.DOTALL | re.IGNORECASE,
    )
    assert matches, f"migration series defines no function {name!r}"
    return matches[-1]


def test_reset_baseline_has_thirty_two_append_only_migrations() -> None:
    assert [migration.version for migration in MIGRATIONS] == [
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
    assert "GRANT SELECT ON TABLE public.schema_migrations TO operator" in RAW_DDL


def test_retrieval_promotion_independent_migration_only_widens_the_receipt_shape() -> None:
    migration = next(
        item.sql for item in MIGRATIONS if item.version == "0029_retrieval_promotion_independent"
    )
    assert "DROP CONSTRAINT retrieval_promotion_disposition_check" in migration
    assert "'independently_confirmed'" in migration
    assert "DROP CONSTRAINT retrieval_promotion_anchored_shape" in migration
    assert "jsonb_array_length(anchor_ids) > 0" in migration


def test_household_assessment_migration_has_document_checks_and_append_only_trigger() -> None:
    migration = next(item.sql for item in MIGRATIONS if item.version == "0028_household_assessment")
    assert "household_assessment_point_iff_assessed" in migration
    assert "household_assessment_document_agrees" in migration
    assert "document->>'household_id' = household_id" in migration
    assert "document->>'lane' = lane" in migration
    assert "ERRCODE='MI028'" in migration
    lowered = RAW_DDL.lower()
    for retired in (
        "human_acceptance",
        "human_activation",
        "human_h1",
        "human_h2",
        "human_h3",
        "first_party_offboard",
        "first_party_offboarding",
        "first_party_deletion_instruction",
        "first_party_operator",
    ):
        assert retired not in lowered


def test_feature_measurement_fractional_band_migration_is_exact_and_guarded() -> None:
    migration = next(
        item.sql
        for item in MIGRATIONS
        if item.version == "0030_feature_measurement_fractional_bands"
    )
    assert "ALTER COLUMN band_low TYPE numeric USING band_low::numeric" in migration
    assert "ALTER COLUMN band_high TYPE numeric USING band_high::numeric" in migration
    assert "ERRCODE = 'MI030'" in migration


def test_monitor_cycle_schedule_migration_is_exact() -> None:
    migration = next(
        item.sql for item in MIGRATIONS if item.version == "0031_monitor_cycle_schedule"
    )
    assert "CREATE TABLE public.monitor_cycle" in migration
    assert (
        "monitor_cycle_counts CHECK (raw_hits_new + raw_hits_duplicate = observations)" in migration
    )
    assert "CREATE TABLE public.monitor_subject_schedule" in migration
    assert "REFERENCES public.household(household_id)" in migration
    assert "REFERENCES public.monitor_cycle(cycle_id)" in migration
    assert "CREATE INDEX monitor_subject_schedule_due" in migration
    assert "GRANT SELECT, INSERT, UPDATE ON TABLE public.monitor_cycle TO operator" in migration
    assert (
        "GRANT SELECT, INSERT, UPDATE ON TABLE public.monitor_subject_schedule TO operator"
        in migration
    )
    assert "phase88_" not in migration


def test_monitor_subject_result_checkpoint_is_immutable_and_accountable() -> None:
    migration = next(
        item.sql for item in MIGRATIONS if item.version == "0033_monitor_subject_result"
    )
    assert "CREATE TABLE public.monitor_subject_result" in migration
    assert "PRIMARY KEY (cycle_id, household_id)" in migration
    assert "monitor_subject_result_counts" in migration
    assert "monitor_subject_result_failure_shape" in migration
    assert "GRANT SELECT, INSERT ON TABLE public.monitor_subject_result TO operator" in migration
    assert "GRANT SELECT, INSERT, UPDATE" not in migration


def test_scoped_activation_migration_preserves_unknown_predicates_and_legacy_history() -> None:
    migration = next(
        item.sql for item in MIGRATIONS if item.version == "0014_scoped_capability_activation_facts"
    )
    assert "inspected boolean NOT NULL" in migration
    assert "satisfied boolean," in migration
    assert "(NOT inspected AND satisfied IS NULL)" in migration
    assert "ADD COLUMN observed_state public.capability_state" in migration
    assert "ADD COLUMN capability_fingerprint character(64)" in migration
    assert "ADD COLUMN trigger public.activation_trigger NOT NULL DEFAULT 'operator'" in migration
    assert "gate.satisfied" in migration
    assert "gate.gate_kind IN ('source_contract', 'identity_map')" in migration
    assert "INSERT INTO public.activation_source_use_terms" not in migration
    backfill = migration.split("WITH latest_gate", 1)[1]
    assert "'permitted_use'" not in backfill
    assert "'privacy_basis'" not in backfill


def test_activation_reconciler_migration_retires_legacy_live_authorization() -> None:
    migration = next(
        item.sql for item in MIGRATIONS if item.version == "0016_activation_state_reconciler"
    )
    assert "ORDER BY transition.event_seq DESC LIMIT 1) latest" in migration
    assert "latest.new_state = ''active''" in migration
    assert "latest.observed_state = ''active''" in migration
    assert "latest.capability_fingerprint = $3" in migration
    assert "$1->>''capability_fingerprint''" in migration
    assert "activation_required_predicate" in migration
    assert "activation_requirement_observation" in migration
    replacement = migration.split("first-party legacy activation authorization", 1)[0]
    assert "activation_capability_authorized" in replacement
    assert "execution_receipt_recent" in migration


def test_access_copresence_migration_reads_current_scoped_predicates() -> None:
    migration = next(
        item.sql for item in MIGRATIONS if item.version == "0019_access_copresence_predicates"
    )
    assert "CREATE OR REPLACE FUNCTION public.graph_copresence_gates_open" in migration
    assert "activation_required_predicate" in migration
    assert "activation_requirement_observation" in migration
    assert "transition.observed_state = 'active'" in migration
    assert "transition.capability_fingerprint IS NOT NULL" in migration
    assert "observation.observed_at <= pg_catalog.now()" in migration
    assert "activation_source_use_terms" in migration
    assert "research_anchor_casefold_v1" in migration
    assert "research_anchor_strip_v1" in migration
    assert "terms.terms_ref" in migration
    assert "terms.recorded_at" in migration
    assert "activation_gate_evidence" not in migration
    assert "privacy_basis" not in migration


def test_effective_fact_owner_drives_slot_and_projection_guards() -> None:
    migration = next(
        item.sql for item in MIGRATIONS if item.version == "0012_slot_profile_fact_owner_effective"
    )
    for function_name in ("slot_profile_fact_owner", "household_projection_append"):
        body = _function_body(function_name)
        assert "LEFT JOIN LATERAL" in body
        assert "FROM identity_fact_assignment AS source_assignment" in body
        assert "ORDER BY source_assignment.assignment_seq DESC LIMIT 1" in body
        assert "COALESCE(assignment.person_id, f.person_id)" in body
        assert "COALESCE(assignment.household_id, f.household_id)" in body
        assert "ERRCODE='MI283'" in body
        assert "joint_instrument_person_ids" in body
    assert migration.count("CREATE OR REPLACE FUNCTION public.") == 2


def test_admitted_evidence_migration_replaces_retired_guards_with_typed_policy() -> None:
    migration = next(
        item.sql for item in MIGRATIONS if item.version == "0013_admit_evidence_across_layers"
    )
    assert "DROP TRIGGER fact_reject_dnt_trg" in migration
    assert "DROP FUNCTION public.fact_reject_dnt()" in migration
    assert "research_evidence_contact_is_typed" in migration
    assert "ADD COLUMN contact jsonb" in migration
    assert "ADD COLUMN family jsonb" in migration
    assert "research_claim_contact_matches_category" in migration
    assert "research_claim_family_matches_category" in migration
    assert "CO_RESIDENT" in migration
    assert "FROM public.undated_slot_class" in migration
    assert "JOIN public.undated_confidence_policy" in migration
    assert "claim_remap_record_immutable_trg" in migration
    assert "claim_remap_record_no_delete_trg" in migration
    assert "research_claim_id_run_unique" in migration
    assert "claim_remap_claim_run_fk" in migration
    assert ") IS TRUE)" in migration


def test_research_anchor_label_migration_is_nullable_and_contact_scoped() -> None:
    migration = next(
        item.sql for item in MIGRATIONS if item.version == "0015_research_anchor_label"
    )
    assert "ADD COLUMN label text" in migration
    assert "profile_research_anchor_label_shape" in migration
    assert "label IS NULL" in migration
    assert "anchor_class IN ('phone', 'email')" in migration
    assert "public.source_text_nonblank(label)" in migration
    assert "length(label) <= 120" in migration
    assert "DROP CONSTRAINT profile_research_anchor_norm_check" in migration
    assert "profile_research_anchor_typed_contact_shape" in migration
    assert "research_anchor_casefold_v1" in migration
    assert "research_anchor_strip_v1" in migration
    assert "research_anchor_decimal_digit_v1" in migration
    assert "research_anchor_phone_norm_v1" in migration
    assert "research_anchor_phone_shape_v1" in migration
    assert "research_anchor_email_shape_v1" in migration
    assert "WHEN anchor_value = 'none' THEN 'none'" in migration


def test_profile_research_anchor_migration_seals_withdrawals_and_rerun_digests() -> None:
    migration = next(
        item.sql for item in MIGRATIONS if item.version == "0006_profile_research_anchor"
    )
    assert "profile_research_anchor_withdrawal_shape" in migration
    assert "profile_research_anchor_supersedes_same_class_fk" in migration
    assert "profile_research_anchor_one_successor_idx" in migration
    assert "profile_research_anchor_not_self_superseding_check" in migration
    assert "ADD COLUMN anchor_digest text" in migration
    assert "kind = 'initial' AND anchor_digest IS NULL" in migration
    assert "kind = 'rerun' AND anchor_digest ~ '^[0-9a-f]{12}$'" in migration


def test_retrieval_promotion_migration_is_atomic_append_only_and_one_way() -> None:
    migration = next(item.sql for item in MIGRATIONS if item.version == "0007_retrieval_promotion")
    assert "ALTER TYPE public.call_site ADD VALUE 'RETRIEVAL'" in migration
    assert "call_site::text <> 'RETRIEVAL'" in migration
    assert "call_site = 'RETRIEVAL'::public.call_site" not in migration
    assert "retrieval_promotion_owner_fk" in migration
    assert "retrieval_promotion_anchored_shape" in migration
    assert "retrieval_promotion_immutable_trg" in migration
    assert "retrieval_promotion_pristine_insert_trg" in migration
    assert "evidence fields must be pristine on insert" in migration
    assert "retrieval_promotion_no_delete_trg" in migration
    assert "SECURITY DEFINER" in migration
    receipt = migration.split(
        "CREATE OR REPLACE FUNCTION public.retrieval_promotion_record_evidence", 1
    )[1]
    assert "SET search_path TO 'pg_catalog'" in receipt
    assert "SET search_path TO '$user', 'public'" not in receipt
    assert "jsonb_array_length(retrieval_call_ids) > 0" in migration
    assert "retrieval_promotion_record_evidence" in migration
    assert "REVOKE ALL ON FUNCTION" in migration
    assert "GRANT SELECT, INSERT ON public.retrieval_promotion TO operator" in migration


def test_every_phase6_table_has_exactly_one_registered_writer() -> None:
    phase6_tables = {
        table for table in re.findall(r"CREATE TABLE\s+(evaluation_[a-z_]+)\s*\(", DDL)
    }
    assert phase6_tables
    assert phase6_tables <= WRITER_REGISTRY.keys()
    assert all(WRITER_REGISTRY[table] for table in phase6_tables)


@pytest.mark.parametrize("type_name", sorted(ENUM_TYPES))
def test_enum_types_match_the_contract_vocabulary(type_name: str) -> None:
    expected = [member.value for member in ENUM_TYPES[type_name]]
    if type_name == "render_status":
        # Enum extension appends PostgreSQL labels; the contract groups review states.
        assert set(_enum_labels(type_name)) == set(expected)
        return
    assert _enum_labels(type_name) == expected


def test_consent_and_suppression_objects_are_removed_explicitly() -> None:
    for statement in (
        "DROP TABLE public.consent RESTRICT;",
        "DROP TABLE public.suppression RESTRICT;",
        "DROP TABLE public.first_party_suppression_decision RESTRICT;",
        "DROP TYPE public.suppression_basis RESTRICT;",
    ):
        assert statement in REMOVAL_DDL
    assert not re.search(r"DROP\s+[^;]+\s+CASCADE\s*;", REMOVAL_DDL, re.IGNORECASE)


def test_removal_reconstructs_every_affected_enum_with_clear_preflights() -> None:
    retired_labels = {
        "canonical_event_kind": "crm_consent",
        "detector_decision_state": "suppressed",
        "operational_alert_id": "suppression_stale",
        "operational_stage": "suppression_refresh",
        "person_status": "suppressed",
        "phase85_rate_state": "suppressed",
    }
    for type_name, retired_label in retired_labels.items():
        assert f"ALTER TYPE public.{type_name} RENAME TO {type_name}_retired" in REMOVAL_DDL
        assert f"DROP TYPE public.{type_name}_retired RESTRICT" in REMOVAL_DDL
        assert retired_label not in _enum_labels(type_name)
        assert f"cannot remove {type_name}.{retired_label} while rows still use it" in REMOVAL_DDL


def test_canonical_apply_and_first_party_functions_have_post_removal_shape() -> None:
    for constraint in (
        "canonical_apply_check17",
        "canonical_apply_suppression_count_check",
    ):
        assert f"DROP CONSTRAINT {constraint}" in REMOVAL_DDL
    assert "ALTER TABLE public.canonical_apply DROP COLUMN suppression_count" in REMOVAL_DDL

    completion = _function_body("first_party_complete_apply")
    admission = _function_body("first_party_admission_allowed")
    authority = _function_body("first_party_mutation_authority_allowed")
    assert "suppressions" not in completion
    assert "suppression_count" not in completion
    assert "first_party_suppression_decision" not in admission
    assert "crm_consent" not in admission
    assert "age_eligibility" not in admission
    assert "life_status" not in admission
    assert "first_party_suppression_decision" not in authority
    assert "suppressions jsonb" not in authority
    assert "GRANT ALL ON FUNCTION public.first_party_complete_apply" in REMOVAL_DDL


@pytest.mark.parametrize(
    "table",
    (
        "person",
        "household",
        "fact",
        "candidate_queue",
        "slot",
        "research_run",
        "research_claim",
        "score",
        "run_state",
        "enrich_cache",
        "outcome",
        "graph_edge",
        "raw_hit",
        "match",
        "event",
        "render",
        "outreach_log",
        "audit",
        "call_log",
    ),
)
def test_core_tables_exist(table: str) -> None:
    assert re.search(rf"CREATE TABLE\s+{table}\s*\(", DDL)


def test_identity_grounding_and_minimization_rails_remain_structural() -> None:
    person = _columns_of("person").lower()
    score = _columns_of("score").lower()
    assert "age_band" in person
    assert "date_of_birth" not in person and "birth_date" not in person and "dob" not in person
    assert "recommended_action" not in score and "eligibility" not in score
    for rail in (
        "fact_llm_research_provenance",
        "slot_research_never_absent",
        "fact_reject_dnt_trg",
        "research_run_subject_shape",
        "identity_slot_assignment_fact_owner_trg",
        "person_profile_supersession_immutable_trg",
        "slot_superseded_profile_frozen_trg",
        "identity_repair_profile_move",
    ):
        assert rail in DDL


def test_identity_slot_assignment_fact_owner_uses_the_effective_fact_owner() -> None:
    body = _function_body("identity_slot_assignment_fact_owner").lower()
    assert "from identity_fact_assignment as source_assignment" in body
    assert "source_assignment.fact_id = f.fact_id" in body
    assert "order by source_assignment.assignment_seq desc limit 1" in body
    assert "from identity_slot_assignment" not in body


def test_unknown_default_and_undated_cap_are_database_owned() -> None:
    assert re.search(
        r"state\s+slot_state\s+DEFAULT 'UNKNOWN'::slot_state NOT NULL", _columns_of("slot")
    )
    body = _function_body("fact_normalize_dates").lower()
    assert "from undated_slot_class as class" in body
    assert "join undated_confidence_policy as policy" in body


def test_evidence_and_relationship_boundaries_remain_closed() -> None:
    evidence = _columns_of("research_evidence_record")
    relationships = _columns_of("family_relationship_fact")
    assert "research_evidence_record_scoring_eligibility_check" in evidence
    assert "'non_scoring'::text, 'requires_human_resolution'::text" in evidence
    assert "family_relationship_first_party_row_is_complete" in relationships
    assert "family_relationship_research_row_is_complete" in relationships
    assert "family_relationship_research_document_agrees" in relationships
    projection = _function_body("phase817_refresh_family_projection")
    assert projection.count("relationship_origin='first_party'") >= 2


def test_undated_relationship_migration_only_relaxes_source_date_value() -> None:
    migration = next(
        item.sql for item in MIGRATIONS if item.version == "0017_undated_research_relationships"
    )
    assert "DROP CONSTRAINT family_relationship_research_row_is_complete" in migration
    assert "research_json ? 'source_date'" in migration
    assert "source_date IS NOT NULL" not in migration
    assert "family_relationship_research_source_date_agrees" in migration
    assert "(research_json->>'source_date')::date IS DISTINCT FROM source_date" in migration
    for clause in (
        "event_id IS NULL",
        "revision_id IS NULL",
        "source_id IS NULL",
        "evidence_scope IS NULL",
        "origin_class IS NULL",
        "subject_node_id IS NULL",
        "related_subject_node_id IS NULL",
        "relationship_class IS NULL",
        "declared_basis IS NULL",
        "research_household_id IS NOT NULL",
        "research_subject_key IS NOT NULL",
        "research_related_subject_key IS NOT NULL",
        "research_subject_key <> research_related_subject_key",
        "relationship_type IS NOT NULL",
        "confidence_tier IS NOT NULL",
        "source_url IS NOT NULL",
        "valid_from IS NOT NULL",
        "research_json IS NOT NULL",
    ):
        assert clause in migration


def test_append_only_semantic_surfaces_remain_guarded() -> None:
    for trigger in (
        "source_chassis_history_immutable",
        "first_party_history_immutable",
        "phase85_history_immutable",
        "backtest_history_immutable",
        "learning_history_immutable",
        "graph_edge_history_no_update",
        "graph_edge_history_no_delete",
    ):
        assert trigger in DDL
    for function in (
        "source_chassis_history_immutable",
        "first_party_history_immutable",
        "phase85_history_immutable",
    ):
        assert "offboard" not in _function_body(function).lower()


def test_activation_registry_remains_live_without_human_gates() -> None:
    assert "CREATE TABLE activation_required_gate" in DDL
    assert "CREATE TABLE activation_gate_evidence" in DDL
    assert "CREATE TABLE activation_transition" in DDL
    assert "activation_history_immutable" in DDL
    assert "GRANT SELECT,INSERT ON TABLE activation_gate_evidence TO activation_operator" in DDL
    assert "GRANT SELECT,INSERT ON TABLE activation_transition TO activation_operator" in DDL
    assert RAW_DDL.count("INSERT INTO public.activation_required_gate") == 1
    assert "('new_flow_delivery', 'mailbox_ownership')" in RAW_DDL
    assert "INSERT INTO public.source_chassis_installation" in RAW_DDL
    assert "MIP_MANAGED_SCHEMA:phase82:v1" in RAW_DDL
    assert "INSERT INTO public.evaluation_rubric_version" in RAW_DDL


def test_managed_roles_are_safe_exact_and_order_independent() -> None:
    expected = {
        "activation_operator",
        "backtest_operator",
        "first_party_writer",
        "graph_operator",
        "learning_operator",
        "mapping_approver",
        "operational_writer",
        "operator",
        "phase85_writer",
        "phase88_smtp_writer",
        "phase88_timing_writer",
        "phase88_watch_writer",
        "render_ro",
        "research_relationship_writer",
    }
    declared = set(re.findall(r"\('([a-z0-9_]+)', (?:TRUE|FALSE),", RAW_DDL))
    assert declared == expected
    assert "unsafe pre-existing managed role" in RAW_DDL
    assert "unmarked pre-existing managed role" in RAW_DDL
    assert "GRANT ALL ON ALL TABLES" not in RAW_DDL
    assert "GRANT SELECT ON ALL TABLES" not in RAW_DDL
    assert "GRANT first_party_writer TO" not in RAW_DDL


def test_restore_bootstraps_every_migration_managed_group_role() -> None:
    baseline = next(item.sql for item in MIGRATIONS if item.version == "0001_baseline")
    restore = (Path(__file__).resolve().parents[3] / "scripts/restore.sh").read_text(
        encoding="utf-8"
    )
    role_pattern = re.compile(r"\('([a-z0-9_]+)', (TRUE|FALSE),\s*'([^']+)'\)", re.MULTILINE)
    declared = set(role_pattern.findall(baseline))
    restored = set(role_pattern.findall(restore))

    assert restored == declared
    normalized = " ".join(restore.split())
    assert (
        "'ALTER ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE ' "
        "'NOREPLICATION NOBYPASSRLS %s'"
    ) in normalized
    assert "CASE WHEN managed.role_inherit THEN 'INHERIT' ELSE 'NOINHERIT' END" in restore
    assert "COMMENT ON ROLE %I IS %L" in restore

    membership_start = restore.index("FOR parent_role IN")
    membership_end = restore.index("END LOOP;", membership_start) + len("END LOOP;")
    membership = " ".join(restore[membership_start:membership_end].split())
    expected_membership = (
        "FOR parent_role IN SELECT parent.rolname FROM pg_catalog.pg_auth_members membership "
        "JOIN pg_catalog.pg_roles member ON member.oid = membership.member "
        "JOIN pg_catalog.pg_roles parent ON parent.oid = membership.roleid "
        "WHERE member.rolname = managed.role_name LOOP EXECUTE pg_catalog.format( "
        "'REVOKE %I FROM %I', parent_role, managed.role_name ); END LOOP;"
    )
    assert membership == expected_membership


def test_specialized_writers_keep_narrow_live_authority() -> None:
    assert "GRANT ALL ON FUNCTION first_party_complete_apply" in DDL
    assert "TO first_party_writer" in DDL
    assert (
        "GRANT SELECT,INSERT ON TABLE family_relationship_fact TO research_relationship_writer"
        in DDL
    )
    assert "GRANT SELECT,INSERT,DELETE ON TABLE graph_core_edge TO graph_operator" in DDL
    assert "GRANT SELECT ON TABLE graph_core_edge TO operator" in DDL
    assert "GRANT SELECT ON TABLE render TO render_ro" in DDL
    assert not re.search(r"GRANT[^;]*INSERT[^;]*TO render_ro", DDL)


def test_backtest_learning_and_graph_cannot_promote_or_bypass_guards() -> None:
    for table in (
        "backtest_candidate_model_version",
        "learning_candidate_version",
    ):
        columns = _columns_of(table)
        assert "'promoted'::text" in columns and "IS FALSE" in columns
    assert "graph_core_edge_copresence_guard" in DDL
    assert "graph_copresence_gates_open()" in DDL
    assert "model_promotion_event" in DDL
    assert "backtest_before_ref" in DDL and "backtest_after_ref" in DDL


def test_source_and_profile_schema_keeps_final_repair_shape() -> None:
    for table in (
        "captured_artifact",
        "source_mapping_approval",
        "source_checkpoint",
        "person_profile",
        "person_profile_supersession",
        "household_projection_receipt",
        "household_projection_slot",
    ):
        assert f"CREATE TABLE {table}" in DDL
    assert "person_profile_supersession_pkey PRIMARY KEY (superseded_profile_id)" in DDL
    move = _function_body("identity_repair_profile_move")
    assert "identity repair cannot rest on web research alone" in move
    assert "person_profile_supersede(" in move
    assert "UPDATE person_profile" not in move
