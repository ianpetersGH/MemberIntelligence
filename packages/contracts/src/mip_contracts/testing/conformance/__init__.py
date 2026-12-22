"""Conformance suites — the seam contract between two agents.

Usage from any package's tests::

    from mip_contracts.testing.conformance import check_graph_conformance
    from mip_graph import build_graph_engine

    def test_graph_conformance() -> None:
        check_graph_conformance(build_graph_engine(store=store, config=config))

The suites import no test framework, so they are equally usable from ``pytest``, the
``promptfoo`` bench and a plain script.
"""

from __future__ import annotations

from .activation import (
    ACTIVATION_INVARIANT_CHECKS,
    ActivationStoreFactory,
    ActivationStoreUnderTest,
    check_every_activation_change_is_append_only_audited,
    check_requirement_observations_and_terms_are_append_only_audited,
    check_retired_abstract_gates_match_both_transition_stores,
)
from .adoption import (
    adoption_chain,
    check_adoption_store,
    check_automatic_model_adoption_store,
)
from .affiliation import AFFILIATION_STORE_CHECKS
from .assessments import ASSESSMENT_PERSISTENCE_CHECKS
from .backtest import check_backtest_store, conformance_cohort
from .evidence import EVIDENCE_RECORD_CHECKS
from .exploration_learning import (
    check_exploration_learning_store,
    conformance_batch_spec,
    conformance_plan,
)
from .features import FEATURE_PERSISTENCE_CHECKS
from .graph import GRAPH_CORE_CHECKS
from .profiles import PROFILE_STORE_CHECKS, ProfileStoreFactory, ProfileStoreUnderTest
from .protocols import (
    check_connector_conformance,
    check_delivery_conformance,
    check_detector_conformance,
    check_entity_resolution_conformance,
    check_gates_conformance,
    check_graph_conformance,
    check_ingest_source_conformance,
    check_llm_service_conformance,
    check_research_connector_conformance,
    check_scoring_engine_conformance,
    check_stage_fn_conformance,
    check_store_protocol_conformance,
    connector_conformance,
)
from .relationships import RESEARCH_RELATIONSHIP_CHECKS
from .remaps import (
    REMAP_RECORD_CHECKS,
    check_active_undated_policy_matches_the_contract,
    check_claim_remap_append_is_idempotent_and_collision_safe,
    check_claim_remap_records_have_deterministic_order,
    check_claim_remap_requires_same_run_claim_ownership,
    check_claim_remap_transaction_rolls_back,
)
from .retrieval import (
    check_incomplete_retrieval_store_fails_conformance,
    check_raw_artifact_sink_conformance,
    check_retrieval_provider_conformance,
    check_retrieval_retention_store_conformance,
    check_retrieval_store_conformance,
)
from .retrieval import (
    conformance_batch as conformance_retrieval_batch,
)
from .retrieval import (
    conformance_call_intent as conformance_retrieval_call_intent,
)
from .retrieval import (
    conformance_request as conformance_retrieval_request,
)
from .retrieval import (
    effective_deadline as effective_retrieval_deadline,
)
from .source_chassis import check_source_chassis_store
from .store import (
    STORE_INVARIANT_CHECKS,
    StoreFactory,
    StoreUnderTest,
    check_anchor_index_replacement_round_trips,
    check_appearances_are_append_only,
    check_cache_key_is_unique,
    check_call_log_attribution_never_crosses_populations,
    check_deterministic_absent_is_allowed,
    check_dial_writes_round_trip_with_reason,
    check_dnt_facts_are_readable,
    check_every_research_run_persists,
    check_facts_supersede_never_overwrite,
    check_household_research_run_history_is_complete,
    check_identity_holds_round_trip,
    check_identity_source_records_and_decisions_round_trip,
    check_llm_research_requires_provenance,
    check_promoted_store_protocols,
    check_queue_writes_carry_surfaced_by,
    check_render_state_machine,
    check_research_contributed_is_sticky,
    check_research_exhaustion_cause_round_trips,
    check_research_never_resolves_absent,
    check_slot_transitions_are_monotone,
    check_store_invariants,
    check_structured_research_reasons_round_trip,
    check_undated_confidence_is_capped,
    check_unknown_is_the_default,
    check_valid_from_is_the_source_date,
    raises,
)
from .watch import check_retired_dnt_class_does_not_block_raw_hits_or_events

__all__ = [
    "adoption_chain",
    "AFFILIATION_STORE_CHECKS",
    "ASSESSMENT_PERSISTENCE_CHECKS",
    "check_adoption_store",
    "check_automatic_model_adoption_store",
    "EVIDENCE_RECORD_CHECKS",
    "FEATURE_PERSISTENCE_CHECKS",
    "RESEARCH_RELATIONSHIP_CHECKS",
    "REMAP_RECORD_CHECKS",
    "GRAPH_CORE_CHECKS",
    "PROFILE_STORE_CHECKS",
    "ACTIVATION_INVARIANT_CHECKS",
    "ActivationStoreFactory",
    "ActivationStoreUnderTest",
    "STORE_INVARIANT_CHECKS",
    "StoreFactory",
    "StoreUnderTest",
    "ProfileStoreFactory",
    "ProfileStoreUnderTest",
    "check_appearances_are_append_only",
    "check_active_undated_policy_matches_the_contract",
    "check_backtest_store",
    "check_exploration_learning_store",
    "conformance_batch_spec",
    "conformance_plan",
    "check_anchor_index_replacement_round_trips",
    "check_cache_key_is_unique",
    "check_call_log_attribution_never_crosses_populations",
    "check_claim_remap_append_is_idempotent_and_collision_safe",
    "check_claim_remap_records_have_deterministic_order",
    "check_claim_remap_requires_same_run_claim_ownership",
    "check_claim_remap_transaction_rolls_back",
    "check_connector_conformance",
    "check_incomplete_retrieval_store_fails_conformance",
    "check_raw_artifact_sink_conformance",
    "check_retrieval_provider_conformance",
    "check_retrieval_retention_store_conformance",
    "check_retrieval_store_conformance",
    "conformance_retrieval_batch",
    "conformance_retrieval_call_intent",
    "conformance_retrieval_request",
    "effective_retrieval_deadline",
    "conformance_cohort",
    "check_delivery_conformance",
    "check_detector_conformance",
    "check_deterministic_absent_is_allowed",
    "check_dial_writes_round_trip_with_reason",
    "check_dnt_facts_are_readable",
    "check_entity_resolution_conformance",
    "check_every_research_run_persists",
    "check_household_research_run_history_is_complete",
    "check_every_activation_change_is_append_only_audited",
    "check_requirement_observations_and_terms_are_append_only_audited",
    "check_retired_abstract_gates_match_both_transition_stores",
    "check_facts_supersede_never_overwrite",
    "check_identity_holds_round_trip",
    "check_identity_source_records_and_decisions_round_trip",
    "check_promoted_store_protocols",
    "check_gates_conformance",
    "check_graph_conformance",
    "check_ingest_source_conformance",
    "check_llm_research_requires_provenance",
    "check_llm_service_conformance",
    "check_queue_writes_carry_surfaced_by",
    "check_render_state_machine",
    "check_research_connector_conformance",
    "check_research_contributed_is_sticky",
    "check_research_exhaustion_cause_round_trips",
    "check_structured_research_reasons_round_trip",
    "check_research_never_resolves_absent",
    "check_retired_dnt_class_does_not_block_raw_hits_or_events",
    "check_scoring_engine_conformance",
    "check_source_chassis_store",
    "check_slot_transitions_are_monotone",
    "check_stage_fn_conformance",
    "check_store_invariants",
    "check_store_protocol_conformance",
    "check_undated_confidence_is_capped",
    "connector_conformance",
    "check_unknown_is_the_default",
    "check_valid_from_is_the_source_date",
    "raises",
]
