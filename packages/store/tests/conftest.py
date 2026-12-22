"""Postgres test harness.

Postgres-backed tests skip — loudly in the report, silently in exit code — when no DSN is
configured, so every other package's local run stays green on a laptop with no database.
CI always sets ``MIP_PG_DSN`` against a Postgres 16 service container, so the Postgres
leg of the store AC is never *quietly* unexercised: :func:`test_ci_runs_the_postgres_leg`
fails if CI ever loses the DSN.

The ``postgres`` marker is auto-applied from the fixture closure (any test reaching ``dsn``,
``migrated_store``, ``pg_store``, ``pg_factory``, or ``raw_conn``). Tests that read
``MIP_PG_DSN`` directly must carry ``@pytest.mark.postgres``; the expected-skip audit's
"postgres tests missing the marker" label fails the fast leg if any are missed.

Isolation is by truncation rather than by database-per-test: migration 0001 creates enum
types, roles and grants, and re-running it per test would dominate the suite's runtime for
no added confidence.

Migration 0032 stores review verdicts on the existing render row; the render entry in
_TRUNCATE also clears this history, so no additional table is required.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from mip_contracts.slots import DEFAULT_SLOT_INVENTORY

DSN_ENV_VAR = "MIP_PG_DSN"
_VALIDATED_TEST_TARGET_ATTR = "_mip_validated_destructive_test_target"
_SESSION_VALIDATED_TEST_TARGET: tuple[str, str | None, int | None] | None = None
_SESSION_DESTRUCTIVE_GUARD = None

_TRUNCATE_STATS = {"calls": 0, "seconds": 0.0}


def _connection_target(conn) -> tuple[str, str | None, int | None]:
    row = conn.execute(
        "SELECT current_database(), inet_server_addr()::text, inet_server_port()"
    ).fetchone()
    if row is None:
        raise RuntimeError("Postgres test target identity check returned no row")
    values = tuple(row.values()) if isinstance(row, dict) else row
    return (
        str(values[0]),
        None if values[1] is None else str(values[1]),
        None if values[2] is None else int(values[2]),
    )


def _truncate(conn) -> None:
    if _SESSION_VALIDATED_TEST_TARGET is None or _SESSION_DESTRUCTIVE_GUARD is None:
        raise RuntimeError("Postgres test target was not validated before truncate")
    started = time.perf_counter()
    _SESSION_DESTRUCTIVE_GUARD.execute(conn, _TRUNCATE, scope="primary", family="truncate")
    _TRUNCATE_STATS["calls"] += 1
    _TRUNCATE_STATS["seconds"] += time.perf_counter() - started


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:
    if _TRUNCATE_STATS["calls"]:
        terminalreporter.write_line(
            f"postgres harness: {_TRUNCATE_STATS['calls']} truncates, "
            f"{_TRUNCATE_STATS['seconds']:.1f}s"
        )


#: Tables truncated between tests. The two undated-policy tables are immutable seed data
#: and deliberately absent. Ordered irrelevantly — one TRUNCATE ... CASCADE.
_TRUNCATE = """
TRUNCATE TABLE monitor_subject_result, monitor_subject_schedule, monitor_cycle,
    household, person, person_profile, person_profile_supersession,
    retention_tombstone, retention_evidence_unavailable, retention_decision,
    retention_backfill_operation,
    profile_research_anchor, attributed_note_evidence, note_lineage_resolution_parent,
    note_import_receipt, note_import_checkpoint, note_lineage_resolution, attributed_note,
    retrieval_promotion,
    bootstrap_research_attempt_result, bootstrap_research_attempt,
    bootstrap_research_batch_profile, bootstrap_research_batch,
    fact, slot, candidate_queue, research_run,
    household_projection_receipt, household_projection_slot, research_evidence_record,
    claim_remap_record,
    activation_requirement_observation, activation_source_use_terms,
    activation_gate_evidence, activation_transition,
    captured_artifact, source_profile, source_mapping_proposal, source_mapping_approval,
    source_replay_chunk, source_replay, source_observation, source_quarantine, source_checkpoint,
    first_party_source_registration, canonical_mapping_binding, canonical_binding_approval,
    canonical_apply, first_party_subject_node, first_party_subject_assignment,
    canonical_first_party_event, canonical_event_revision, canonical_revision_observation,
    canonical_apply_quarantine, first_party_fact_projection, first_party_slot_projection,
    family_relationship_fact, family_relationship_hold,
    detector_policy, detector_decision,
    detector_decision_dependency, candidate_admission_history,
    feed_certification, recorded_feed_observation, recorded_feed_revision,
    feed_timing_sample, feed_quality_report,
    smtp_drill_result, smtp_drill_attempt,
    identity_link_record, identity_link_token, identity_link_batch, identity_link_proposal,
    identity_link_hold, identity_link_resolution, identity_link_record_outcome,
    phase85_behavior_mapping, phase85_rate_decision, phase85_outcome_appearance,
    phase85_behavior_transition, phase85_outcome_quarantine, phase85_folio_entry,
    phase85_pretour_request,
    backtest_cohort_spec, backtest_label_record, backtest_label_exclusion,
    backtest_snapshot_manifest, backtest_run, backtest_variant_result,
    backtest_candidate_model_version,
    exploration_appearance_link, exploration_cohort, outcome_batch_spec, training_lease,
    training_batch, training_refusal, batch_assembly_report, learning_candidate_version,
    shadow_comparison,
    canary_assessment, canary_execution_receipt, canary_window, adoption_event, adoption_decision,
    acceptance_evidence, adoption_evaluation, integrity_floor_result,
    adoption_preregistration, adoption_candidate, model_promotion_event,
    graph_core_edge, graph_edge_history, graph_rebuild_receipt,
    affiliation_path, affiliation_path_history, affiliation_rebuild_receipt,
    affiliation_organization_alias,
    research_claim, score, household_assessment, run_state, enrich_cache, outcome, outcome_event,
    outcome_appearance, dial, graph_edge, raw_hit, match, event, anchor_index,
    anchor_index_stamp, render, outreach_log, audit, call_log,
    territorial_deed, retention_run, vault_retention_tombstone, source_record, identity_hold,
    merge_decision, source_record_assignment, fact_source_record, identity_fact_assignment,
    identity_slot_assignment, research_identity_subject, fastlane_health, delivery_receipt
    , evaluation_subject, evaluation_experiment, evaluation_run, evaluation_job,
    evaluation_execution_lease, evaluation_stage_event, evaluation_provider_call,
    evaluation_artifact_lineage, evaluation_comparison, evaluation_feedback,
    evaluation_correction_link, evaluation_quality_metric,
    evaluation_correction_intent,
    evaluation_experiment_membership, evaluation_job_event,
    evaluation_comparison_membership,
    evaluation_quality_cohort, evaluation_quality_cohort_membership,
    evaluation_golden_case_link,
    operational_stage_success, operational_supervision_heartbeat,
    operational_alert_evaluation, operational_drill_receipt,
    feature_measurement, feature_admission_event
    RESTART IDENTITY CASCADE
"""


def configured_dsn() -> str | None:
    return os.environ.get(DSN_ENV_VAR)


def requires_postgres() -> str:
    dsn = configured_dsn()
    if not dsn:
        pytest.skip(
            "no Postgres DSN: CI sets one; locally run `scripts/test-postgres.sh` so the "
            "throwaway database identity is created and acknowledged safely"
        )
    return dsn


@pytest.fixture(scope="session")
def dsn() -> str:
    return requires_postgres()


@pytest.fixture(scope="session")
def migrated_store(dsn: str, pytestconfig: pytest.Config, destructive_postgres_guard):
    """One migrated connection for the session; every test truncates before it runs."""
    from mip_store import PostgresStore

    global _SESSION_DESTRUCTIVE_GUARD, _SESSION_VALIDATED_TEST_TARGET
    expected_target = getattr(pytestconfig, _VALIDATED_TEST_TARGET_ATTR, None)
    if expected_target is None:
        raise RuntimeError("Postgres test target was not validated before migration")
    _SESSION_VALIDATED_TEST_TARGET = expected_target
    _SESSION_DESTRUCTIVE_GUARD = destructive_postgres_guard
    migrate_dsn = os.environ.get("MIP_PG_MIGRATE_DSN")
    store = destructive_postgres_guard.migrate(
        dsn,
        migrate_dsn,
        lambda: PostgresStore.connect(dsn, migrate=True, migrate_dsn=migrate_dsn),
        scope="primary",
    )
    try:
        destructive_postgres_guard.recheck_connection(
            store._conn, scope="primary", family="migration"
        )
        yield store
    finally:
        store.close()
        _SESSION_VALIDATED_TEST_TARGET = None
        _SESSION_DESTRUCTIVE_GUARD = None


@pytest.fixture(scope="session")
def phase88_writer_stores(dsn: str, migrated_store, destructive_postgres_guard):
    """Three exact non-owner service principals for the Phase 8.8 ownership boundary."""
    from mip_store import PostgresStore

    suffix = uuid4().hex[:10]
    password = f"phase88-{suffix}"
    roles = {
        "watch": (f"phase88_watch_test_{suffix}", "phase88_watch_writer"),
        "timing": (f"phase88_timing_test_{suffix}", "phase88_timing_writer"),
        "smtp": (f"phase88_smtp_test_{suffix}", "phase88_smtp_writer"),
    }
    admin = psycopg.connect(dsn, autocommit=True)
    stores = {}
    try:
        for kind, (login, writer_role) in roles.items():
            destructive_postgres_guard.execute(
                admin,
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(login), sql.Literal(password)
                ),
                scope="primary",
                family="create-role",
            )
            admin.execute(
                sql.SQL("GRANT {} TO {}").format(sql.Identifier(writer_role), sql.Identifier(login))
            )
            writer_dsn = psycopg.conninfo.make_conninfo(dsn, user=login, password=password)
            stores[kind] = PostgresStore.connect(writer_dsn, migrate=False, actor=kind)
            stores[kind]._phase88_test_dsn = writer_dsn
        yield stores
    finally:
        for store in stores.values():
            store.close()
        for login, _writer_role in roles.values():
            destructive_postgres_guard.execute(
                admin,
                sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login)),
                scope="primary",
                family="drop-role",
            )
        admin.close()


@pytest.fixture()
def phase88_watch_store(pg_store, phase88_writer_stores):
    return phase88_writer_stores["watch"]


@pytest.fixture()
def phase88_timing_store(pg_store, phase88_writer_stores):
    return phase88_writer_stores["timing"]


@pytest.fixture()
def phase88_smtp_store(pg_store, phase88_writer_stores):
    return phase88_writer_stores["smtp"]


@pytest.fixture()
def phase88_pg_factory(pg_store, phase88_writer_stores):
    class Composite:
        def __getattr__(self, name: str):
            if name in {
                "append_feed_certification",
                "feed_certifications",
                "append_recorded_feed_observation",
                "recorded_feed_observations",
                "recorded_feed_revisions",
                "append_feed_quality_report",
                "feed_quality_reports",
            }:
                return getattr(phase88_writer_stores["watch"], name)
            if name in {"append_feed_timing_sample", "feed_timing_samples"}:
                return getattr(phase88_writer_stores["timing"], name)
            if name in {
                "begin_smtp_drill",
                "smtp_drill_send_operation",
                "finish_smtp_drill",
                "smtp_drill_results",
            }:
                return getattr(phase88_writer_stores["smtp"], name)
            raise AttributeError(name)

    def factory():
        _truncate(pg_store._conn)
        return Composite()

    return factory


@pytest.fixture(scope="session")
def relationship_writer_store(dsn: str, migrated_store, destructive_postgres_guard):
    """A service principal holding ADR-0020 OP7's writer role alongside ``operator``.

    A research producer needs both: ``operator`` for the ordinary DML every check's setup
    performs, and ``research_relationship_writer`` for the one table 0060 widened. The
    runtime ``operator`` principal on its own deliberately cannot write a research
    relationship row — ``test_runtime_role_can_run_the_full_pipeline_write_set`` proves
    that by excluding these checks rather than by granting the authority away.
    """
    from mip_store import PostgresStore

    suffix = uuid4().hex[:10]
    login = f"op7_relationship_test_{suffix}"
    password = f"op7-{suffix}"
    admin = psycopg.connect(dsn, autocommit=True)
    store = None
    try:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(login), sql.Literal(password)
            ),
            scope="primary",
            family="create-role",
        )
        admin.execute(
            sql.SQL("GRANT operator, research_relationship_writer TO {}").format(
                sql.Identifier(login)
            )
        )
        writer_dsn = psycopg.conninfo.make_conninfo(dsn, user=login, password=password)
        store = PostgresStore.connect(writer_dsn, migrate=False, actor="research")
        yield store
    finally:
        if store is not None:
            store.close()
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login)),
            scope="primary",
            family="drop-role",
        )
        admin.close()


@pytest.fixture()
def relationship_pg_factory(pg_store, relationship_writer_store):
    """The conformance factory for the ADR-0020 OP7 checks."""

    def factory():
        _truncate(pg_store._conn)
        relationship_writer_store.inventory = DEFAULT_SLOT_INVENTORY
        return relationship_writer_store

    return factory


@pytest.fixture()
def pg_store(migrated_store):
    """A clean :class:`PostgresStore` for one test."""
    _truncate(migrated_store._conn)
    return migrated_store


@pytest.fixture()
def pg_factory(migrated_store) -> Iterator[Callable[[], object]]:
    """A zero-argument factory, as the conformance suite expects.

    The suite calls ``factory()`` once per check and assumes a fresh store, so the factory
    truncates on every call rather than once per test.
    """

    def factory():
        _truncate(migrated_store._conn)
        migrated_store.inventory = DEFAULT_SLOT_INVENTORY
        return migrated_store

    yield factory


@pytest.fixture()
def raw_conn(pg_store):
    """The underlying connection, for the bypass tests that write SQL past the API."""
    return pg_store._conn
