# Store repository decomposition map

This checked-in map records the Phase 7.12 pre-split public surface before the mechanical moves.
The recorded facade inventory is in [`facade_public_method_inventory.json`](facade_public_method_inventory.json).

Repository classes are mechanical mixins: they do not own connections, state, or transactions.
`PostgresStore` and `InMemoryStore` remain the public facades and retain constructor and connection/state
ownership. Private helpers stay in the corresponding `_base.py` module so moved method bodies continue
to use the existing single-writer plumbing.

Repository methods have exactly one implementation: their domain mixin. The facades do not copy or
rebind repository methods. `test_facade_composition.py` enforces both the frozen public-method inventory
and this no-shadow rule so a repository change cannot become an unreachable no-op behind the facade.

## Method-to-domain assignment

| Domain | Assigned public methods |
|---|---|
| `activation` | `activation_target_identity`, `activation_principal_posture`, `activation_history_durable`, `activation_operation`, `require_activation_operator`, `activation_gate_evidence`, `latest_activation_gate_evidence`, `activation_transitions`, `latest_activation_transition`, `append_activation_gate_evidence`, `append_activation_transition` |
| `source_chassis` | `record_captured_artifact`, `captured_artifact`, `captured_artifact_by_checksum`, `record_profile`, `source_profile`, `propose_mapping`, `approve_mapping`, `mapping_proposal`, `mapping_approval`, `claim_replay`, `replay_receipt`, `replay_receipt_by_id`, `complete_replay`, `source_checkpoint`, `canonical_observation`, `observations_for_replay`, `observations_for_source`, `source_quarantines_for_replay`, `source_health` |
| `first_party` | `register_first_party_source`, `first_party_source`, `propose_canonical_binding`, `approve_canonical_binding`, `canonical_binding`, `canonical_binding_approval`, `claim_canonical_apply`, `complete_canonical_apply`, `canonical_apply`, `canonical_event`, `canonical_revision`, `canonical_revisions_as_of`, `first_party_subject`, `persist_detector_policy`, `detector_policy`, `append_detector_decisions`, `detector_decisions_for`, `apply_candidate_admissions`, `current_candidate_admissions` |
| `identity_linking` | `put_identity_link_records`, `identity_link_record`, `identity_link_snapshot_checksum`, `claim_identity_link_batch`, `identity_link_batch`, `identity_link_record_page`, `identity_link_candidates`, `identity_link_authority_unique`, `commit_identity_link_page`, `identity_link_proposals`, `identity_link_records_for_batch`, `open_identity_link_holds`, `identity_link_hold_bucket_counts`, `resolve_identity_link_hold`, `bulk_resolve_identity_link_holds`, `sample_identity_link_holds` |
| `identity` | `create_household`, `add_person`, `person_by_id`, `people_for_name_municipality`, `update_person_from_source`, `fill_person_identity_blanks`, `record_source_ref`, `source_refs_for`, `person_for_source`, `record_identity_hold`, `open_identity_holds`, `record_merge_decision`, `merge_decisions_for`, `research_flags`, `household`, `list_households`, `person_label`, `set_entry_context` |
| `profiles` | `instantiate_profile`, `profiles_for_household`, `profile_for_person`, `record_profile_research_posture`, `slots_for_profile`, `effective_slots_for_profile`, `resolve_profile_slot`, `correct_profile_slot`, `append_household_projection`, `latest_household_projection`, `household_projection` |
| `facts` | `append`, `corroborate`, `facts_for`, `facts_for_person`, `fact_history`, `initialize`, `resolve`, `correct`, `slots_for` |
| `notes` | `append_note`, `append_note_revision`, `append_note_resolution`, `note_history`, `effective_note_context`, `commit_note_import_chunk`, `note_import_receipts`, `note_import_checkpoint` |
| `remaps` | `append_claim_remap_record`, `claim_remap_records_for`, `undated_confidence_policy` |
| `queue` | `fire`, `queue`, `queued_candidates` |
| `research` | `persist`, `register_bootstrap_research_batch`, `bootstrap_research_batch`, `start_bootstrap_research_attempt`, `complete_bootstrap_research_attempt`, `bootstrap_research_attempts`, `bootstrap_research_spend`, `lookup`, `reserve_panel_slot`, `latest_run`, `latest_profile_run`, `get_run`, `get_claim`, `write_enrich_cache`, `read_enrich_cache`, `record_health_event`, `write_territorial_deed`, `read_territorial_deeds`, `update_household_geo`, `retention_candidates`, `apply_expired_raw_hits`, `tombstone_vault_references`, `tombstone_vault_reference`, `tombstone_unreferenced_vault_path`, `record_retention_run`, `record_route_evidence`, `route_evidence_for`, `park_ambiguous`, `apply_research_outcome`, `set_research_flags`, `record_call`, `cost_report` |
| `renders` | `create_draft`, `claim_delivery`, `finish_delivery`, `prepare_delivery`, `mark_delivery_accepted`, `fail_delivery`, `delivery_receipt`, `delivery_claims_for_recovery`, `release_delivery`, `list_uncertain_deliveries`, `resolve_delivery`, `delivery_artifacts`, `transition`, `render_status`, `render_doc`, `alert_gate_proof`, `delivered_digest`, `record_render_rejection`, `set_body_ref` |
| `outcomes` | `record_appearance`, `appearances`, `record_outcome`, `outcome_events`, `subscribed_households`, `record_outreach`, `outreach_for`, `recent_digest_ranked_row_counts`, `rejection_records` |
| `watch` | `get`, `list_dials`, `set`, `replace_edges`, `record`, `events_for_digest`, `record_raw_hit`, `record_match`, `ensure_fastlane_pending`, `claim_fastlane_hit`, `finish_fastlane_hit`, `fastlane_processing`, `record_fastlane_heartbeat`, `record_fastlane_sla_breach`, `record_fastlane_latency`, `fastlane_health`, `possible_matches`, `operator_bucket`, `replace_anchor_index`, `read_anchor_index`, `append_feed_certification`, `feed_certifications`, `append_recorded_feed_observation`, `recorded_feed_observations`, `recorded_feed_revisions`, `append_feed_timing_sample`, `feed_timing_samples`, `append_feed_quality_report`, `feed_quality_reports`, `begin_smtp_drill`, `smtp_drill_send_operation`, `finish_smtp_drill`, `smtp_drill_results` |
| `monitor` | `record_monitor_cycle`, `complete_monitor_cycle`, `monitor_cycles`, `checkpoint_monitor_subject`, `monitor_subject_results`, `upsert_monitor_schedule`, `monitor_schedule`, `monitor_due` |
| `evaluation` | `create_subject`, `append_seed_revision`, `seed_revision`, `seed_revisions_for_subject`, `next_seed_revision_version`, `create_experiment`, `create_evaluation_run`, `evaluation_run_for_request`, `queue_evaluation`, `attach_evaluation_sandbox`, `submit_evaluation_job`, `recover_orphaned_evaluation_runs`, `claim_evaluation_job`, `heartbeat_evaluation_job`, `start_evaluation_job`, `finish_evaluation_job`, `request_evaluation_cancel`, `evaluation_cancel_requested`, `record_evaluation_stage`, `record_evaluation_job_event`, `record_provider_call_attempt`, `append_artifact_lineage`, `create_comparison`, `compare_runs`, `append_feedback`, `link_evaluation_correction`, `resolve_correction_target`, `record_correction_intent`, `correction_intent`, `update_correction_intent`, `apply_correction_mutation`, `correction_intents_needing_recovery`, `run_detail`, `history`, `archive_evaluation_run`, `comparison_detail` |
| `learning` | `create_quality_cohort`, `add_quality_cohort_member`, `quality_cohort`, `quality_cohort_run_ids`, `link_golden_case`, `golden_case`, `quality_cohorts`, `latest_quality_metric`, `audit_local_download`, `workbench_system_status`, `quality_metric`, `persist_quality_metric`, `record_run_state`, `run_state_for`, `run_state_rows`, `record_score`, `scores_for` |
| `facade` | `connect`, `close`, `transaction`, `identity_transaction`, `request_context`, `snapshot`, `seed_from_snapshot`, `audit`, `audit_for` |

`PostgresStore.connect()`, `snapshot()`, and `audit`/`audit_for` remain facade-local because they own
construction or explicitly cross-domain read projections. `InMemoryStore.seed_from_snapshot()` is test
scaffolding and likewise remains facade-local. Construction, transaction plumbing, and private
row/helper methods are in `_base.py`; they are not public API additions. The `queue` and Postgres
`audit` surfaces are properties and are recorded separately in the inventory.

The conformance suite is regrouped under `testing/conformance/` with the same domain names; its
`store.py` compatibility module continues to re-export the original public check names.
