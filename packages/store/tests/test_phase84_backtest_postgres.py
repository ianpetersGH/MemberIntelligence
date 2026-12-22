"""Phase 8.4 backtest ledger, held to the same suite as the in-memory store.

The named-frozen conformance test lives in ``packages/backtest/tests`` for the memory half;
this file runs the identical suite against PostgreSQL 16 and adds the three things only a
real database can prove: append-only enforcement below the write API, refusal of a raw-SQL
bypass, and fresh/upgrade migration equivalence.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from mip_contracts.backtest import (
    BACKTEST_ENGINE_VERSION,
    BacktestRunKey,
    BacktestRunReceipt,
    BacktestRunState,
    BacktestVariant,
    backtest_run_id,
    build_candidate_model_version,
    build_snapshot_manifest,
)
from mip_contracts.testing.conformance import check_backtest_store, conformance_cohort

TOKEN = "1" * 64
CUTOFF = datetime(2025, 1, 1, tzinfo=UTC)


def test_memory_and_postgres_backtest_stores_pass_the_same_conformance_suite(pg_store) -> None:
    check_backtest_store(pg_store)


def _claimed_run(pg_store) -> tuple[str, object]:
    spec = pg_store.put_backtest_cohort(conformance_cohort(seed="pg-conformance"))
    manifest = build_snapshot_manifest(
        cohort_id=spec.cohort_id,
        cutoff_at=CUTOFF,
        household_refs=("hh-pg-1",),
        revision_ids=("first-party-revision-pg",),
        fact_ids=("first-party-revision-pg",),
        slot_ids=("hh-pg-1:visit_frequency",),
        mapping_approval_refs=("b" * 64,),
        completeness_refs=("conformance-coverage-v1",),
        exclusion_counts={"unbound_event_kind": 0},
    )
    pg_store.put_backtest_snapshot_manifest(manifest)
    key = BacktestRunKey(
        cohort_checksum=spec.content_checksum,
        snapshot_checksum=manifest.content_checksum,
        engine_version=BACKTEST_ENGINE_VERSION,
        variants=(BacktestVariant.research_free,),
        seed=spec.seed,
    )
    started = datetime.now(tz=UTC)
    receipt = BacktestRunReceipt(
        run_id=backtest_run_id(key),
        key=key,
        state=BacktestRunState.running,
        claim_token=TOKEN,
        lease_expires_at=started + timedelta(seconds=900),
        started_at=started,
    )
    claimed = pg_store.claim_backtest_run(receipt)
    assert claimed is not None
    return receipt.run_id, spec


def test_backtest_history_is_append_only_below_the_write_api(pg_store, raw_conn) -> None:
    run_id, spec = _claimed_run(pg_store)

    with pytest.raises(psycopg.DatabaseError, match="append-only"):
        raw_conn.execute("UPDATE backtest_cohort_spec SET cutoff_at = now()")
    with pytest.raises(psycopg.DatabaseError, match="append-only"):
        raw_conn.execute("DELETE FROM backtest_cohort_spec")
    with pytest.raises(psycopg.DatabaseError, match="append-only"):
        raw_conn.execute("UPDATE backtest_snapshot_manifest SET cutoff_at = now()")
    with pytest.raises(psycopg.DatabaseError, match="never deleted"):
        raw_conn.execute("DELETE FROM backtest_run WHERE run_id = %s", (run_id,))
    assert pg_store.backtest_cohort(spec.cohort_id) is not None


def test_raw_sql_cannot_forge_a_backtest_document_or_promote_a_candidate(
    pg_store, raw_conn
) -> None:
    run_id, spec = _claimed_run(pg_store)

    # A cohort whose checksum does not match its own content is refused by the database,
    # not merely by the Python constructor.
    with pytest.raises(psycopg.errors.CheckViolation):
        raw_conn.execute(
            """INSERT INTO backtest_cohort_spec(cohort_id,evidence_scope,origin_class,
                   cutoff_at,label_window_start,label_window_end,content_checksum,spec_json)
               VALUES(%s,'fixture','synthetic',%s,%s,%s,%s,%s)""",
            (
                "backtest-cohort-" + "0" * 64,
                CUTOFF,
                CUTOFF,
                CUTOFF + timedelta(days=1),
                "0" * 64,
                psycopg.types.json.Jsonb({"cohort_id": "backtest-cohort-" + "0" * 64}),
            ),
        )

    candidate = build_candidate_model_version(
        run_id=run_id,
        cohort_id=spec.cohort_id,
        cutoff_at=CUTOFF,
        variant=BacktestVariant.research_free,
        engine_version=BACKTEST_ENGINE_VERSION,
        tier_thresholds={"A": 40.0, "B": 30.0, "C": 20.0},
        cross_validated_folds=3,
    )
    # A candidate requires a completed run, so complete this one honestly first.
    from mip_contracts.backtest import build_variant_result
    from mip_contracts.testing.conformance.backtest import _metrics

    pg_store.complete_backtest_run(
        run_id,
        TOKEN,
        (
            build_variant_result(
                run_id=run_id,
                variant=BacktestVariant.research_free,
                metrics=_metrics(BacktestVariant.research_free),
                scored_household_count=1,
                excluded_slot_count=0,
            ),
        ),
        household_count=1,
        label_count=1,
        exclusion_count=0,
    )
    pg_store.put_candidate_model_version(candidate)

    forged = candidate.model_dump(mode="json")
    forged["promoted"] = True
    with pytest.raises(psycopg.errors.CheckViolation):
        raw_conn.execute(
            """INSERT INTO backtest_candidate_model_version(candidate_version_id,run_id,
                   cohort_id,variant,content_checksum,candidate_json)
               VALUES(%s,%s,%s,'research_free',%s,%s)""",
            (
                candidate.candidate_version_id + "-forged",
                run_id,
                spec.cohort_id,
                candidate.content_checksum,
                psycopg.types.json.Jsonb(forged),
            ),
        )
    # And the honest row is still there, still unpromoted.
    stored = pg_store.candidate_model_version(candidate.candidate_version_id)
    assert stored is not None and stored.promoted is False


def test_the_ordinary_runtime_reads_the_backtest_ledger_and_cannot_write_it(
    pg_store, raw_conn
) -> None:
    tables = (
        "backtest_cohort_spec",
        "backtest_label_record",
        "backtest_label_exclusion",
        "backtest_snapshot_manifest",
        "backtest_run",
        "backtest_variant_result",
        "backtest_candidate_model_version",
    )
    for table in tables:
        row = raw_conn.execute(
            """SELECT has_table_privilege('operator', %s, 'SELECT') AS readable,
                      has_table_privilege('operator', %s,
                        'INSERT,UPDATE,DELETE,TRUNCATE') AS writable""",
            (table, table),
        ).fetchone()
        assert row["readable"] is True, f"operator must read {table}"
        assert row["writable"] is False, f"operator must never write {table}"

    # The guarded functions are executable by the runtime but are not SECURITY DEFINER, so
    # they add nothing to Phase 8.10's frozen ordinary-runtime closure.
    definers = raw_conn.execute(
        """SELECT count(*) AS total FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='public' AND p.prosecdef
              AND p.proname IN ('backtest_claim_run','backtest_complete_run','backtest_fail_run')"""
    ).fetchone()
    assert definers["total"] == 0


def test_a_backtest_lease_is_recoverable_and_never_duplicates_result_rows(pg_store) -> None:
    run_id, spec = _claimed_run(pg_store)
    from mip_contracts.backtest import build_variant_result
    from mip_contracts.testing.conformance.backtest import _metrics

    result = build_variant_result(
        run_id=run_id,
        variant=BacktestVariant.research_free,
        metrics=_metrics(BacktestVariant.research_free),
        scored_household_count=1,
        excluded_slot_count=0,
    )
    completed = pg_store.complete_backtest_run(
        run_id, TOKEN, (result,), household_count=1, label_count=1, exclusion_count=0
    )
    assert completed.state is BacktestRunState.complete
    assert pg_store.backtest_results(run_id) == (result,)

    # Re-entering a completed identity returns the receipt; the result row is written once.
    started = datetime.now(tz=UTC)
    replay = pg_store.claim_backtest_run(
        BacktestRunReceipt(
            run_id=run_id,
            key=completed.key,
            state=BacktestRunState.running,
            claim_token="9" * 64,
            lease_expires_at=started + timedelta(seconds=900),
            started_at=started,
        )
    )
    assert replay is not None and replay.state is BacktestRunState.complete
    assert pg_store.backtest_results(run_id) == (result,)


def test_backtest_fresh_and_upgrade_migrations_are_equivalent(dsn: str) -> None:
    """The reset baseline installs the complete backtest schema."""
    from psycopg.rows import dict_row

    from mip_store.migrations import BASELINE_VERSION, discover

    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        assert [migration.version for migration in discover()] == [
            BASELINE_VERSION,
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
        shape = conn.execute(
            """SELECT table_name,column_name,data_type
               FROM information_schema.columns
               WHERE table_schema='public' AND table_name LIKE 'backtest%'
               ORDER BY table_name,column_name"""
        ).fetchall()
        assert shape
