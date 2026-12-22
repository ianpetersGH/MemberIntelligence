"""Fresh-baseline equivalence and the one-time reset boundary (ADR-0026)."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from mip_store.migrations import BASELINE_VERSION, apply_migrations, discover


def _database_dsn(dsn: str, database: str) -> str:
    parameters = psycopg.conninfo.conninfo_to_dict(dsn)
    parameters["dbname"] = database
    return psycopg.conninfo.make_conninfo(**parameters)


def _catalog(conn: psycopg.Connection) -> tuple[tuple[object, ...], ...]:
    rows: list[tuple[object, ...]] = []
    rows.extend(
        ("column", *row.values())
        for row in conn.execute(
            """SELECT table_name,column_name,ordinal_position,data_type,udt_name,is_nullable,
                      COALESCE(column_default,'') AS column_default
               FROM information_schema.columns
               WHERE table_schema='public' AND table_name <> 'schema_migrations'
               ORDER BY table_name,ordinal_position"""
        ).fetchall()
    )
    rows.extend(
        ("constraint", row["table_name"], row["conname"], row["definition"])
        for row in conn.execute(
            """SELECT c.relname AS table_name, con.conname,
                      pg_get_constraintdef(con.oid, true) AS definition
               FROM pg_constraint con
               JOIN pg_class c ON c.oid=con.conrelid
               JOIN pg_namespace n ON n.oid=c.relnamespace
               WHERE n.nspname='public'
               ORDER BY c.relname,con.conname"""
        ).fetchall()
    )
    rows.extend(
        ("index", row["tablename"], row["indexname"], row["indexdef"])
        for row in conn.execute(
            """SELECT tablename,indexname,indexdef FROM pg_indexes
               WHERE schemaname='public' ORDER BY tablename,indexname"""
        ).fetchall()
    )
    rows.extend(
        ("trigger", row["table_name"], row["tgname"], row["definition"])
        for row in conn.execute(
            """SELECT c.relname AS table_name,t.tgname,pg_get_triggerdef(t.oid,true) AS definition
               FROM pg_trigger t
               JOIN pg_class c ON c.oid=t.tgrelid
               JOIN pg_namespace n ON n.oid=c.relnamespace
               WHERE n.nspname='public' AND NOT t.tgisinternal
               ORDER BY c.relname,t.tgname"""
        ).fetchall()
    )
    return tuple(rows)


@pytest.fixture(scope="module")
def baseline_pair(dsn: str, destructive_postgres_guard):
    names = (f"baseline_a_{uuid4().hex}", f"baseline_b_{uuid4().hex}")
    with psycopg.connect(dsn, autocommit=True) as admin:
        for name in names:
            destructive_postgres_guard.execute(
                admin,
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)),
                scope="primary",
                family="create-database",
            )
    try:
        catalogs = []
        for name in names:
            with psycopg.connect(
                _database_dsn(dsn, name), autocommit=True, row_factory=dict_row
            ) as conn:
                assert destructive_postgres_guard.migrate(
                    _database_dsn(dsn, name),
                    _database_dsn(dsn, name),
                    lambda: apply_migrations(conn),
                    scope="primary",
                    database=name,
                ) == [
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
                assert (
                    destructive_postgres_guard.migrate(
                        _database_dsn(dsn, name),
                        _database_dsn(dsn, name),
                        lambda: apply_migrations(conn),
                        scope="primary",
                        database=name,
                    )
                    == []
                )
                catalogs.append(_catalog(conn))
        yield names, tuple(catalogs)
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            for name in names:
                admin.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname=%s AND pid<>pg_backend_pid()",
                    (name,),
                )
                destructive_postgres_guard.execute(
                    admin,
                    sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)),
                    scope="primary",
                    family="drop-database",
                )


def test_discovery_contains_baseline_and_append_only_migrations() -> None:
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


@pytest.mark.postgres
def test_fractional_band_migration_preserves_existing_integer_financial_bands(
    dsn: str, pg_store, destructive_postgres_guard
) -> None:
    _ = pg_store
    database = f"mip_test_band_{uuid4().hex}"
    database_dsn = _database_dsn(dsn, database)
    with psycopg.connect(dsn, autocommit=True) as admin:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)),
            scope="primary",
            family="create-database",
        )
    try:
        with psycopg.connect(database_dsn, autocommit=True, row_factory=dict_row) as conn:

            def apply_through_0029() -> None:
                conn.execute(
                    """CREATE TABLE public.schema_migrations (
                           version text PRIMARY KEY,
                           applied_at timestamptz NOT NULL DEFAULT now()
                       )"""
                )
                for migration in discover():
                    if migration.version == "0030_feature_measurement_fractional_bands":
                        break
                    with conn.transaction():
                        conn.execute(migration.sql)
                        conn.execute(
                            "INSERT INTO public.schema_migrations(version) VALUES (%s)",
                            (migration.version,),
                        )
                    conn.execute('SET search_path TO "$user", public')

            destructive_postgres_guard.migrate(
                database_dsn,
                database_dsn,
                apply_through_0029,
                scope="primary",
                database=database,
            )
            conn.execute(
                "INSERT INTO household(household_id, label) VALUES ('hh-band-upgrade', 'Band')"
            )
            conn.execute(
                """INSERT INTO feature_measurement (
                       measurement_id, household_id, person_id, feature_key, feature_version,
                       dimension, attribution, availability, band_low, band_high, currency,
                       status, computed_as_of, document
                   ) VALUES (
                       'featmeas-band-upgrade', 'hh-band-upgrade', 'person-band-upgrade',
                       'personal_capacity_estimate', 1, 'capacity', 'personal', 'available',
                       120000000, 180000000, 'USD', 'descriptive', '2026-09-01',
                       jsonb_build_object(
                           'measurement_id', 'featmeas-band-upgrade',
                           'household_id', 'hh-band-upgrade',
                           'person_id', 'person-band-upgrade',
                           'feature_key', 'personal_capacity_estimate',
                           'feature_version', 1,
                           'dimension', 'capacity',
                           'attribution', 'personal',
                           'availability', 'available',
                           'status', 'descriptive',
                           'computed_as_of', '2026-09-01'
                       )
                   )"""
            )

            assert destructive_postgres_guard.migrate(
                database_dsn,
                database_dsn,
                lambda: apply_migrations(conn),
                scope="primary",
                database=database,
            ) == [
                "0030_feature_measurement_fractional_bands",
                "0031_monitor_cycle_schedule",
                "0032_render_review_depth",
                "0033_monitor_subject_result",
                "0034_profile_checksum_collation_and_artifact_references",
            ]
            assert conn.execute(
                """SELECT band_low, band_high FROM feature_measurement
                     WHERE measurement_id = 'featmeas-band-upgrade'"""
            ).fetchone() == {"band_low": 120_000_000, "band_high": 180_000_000}
            assert conn.execute(
                """SELECT column_name, data_type FROM information_schema.columns
                     WHERE table_schema = 'public' AND table_name = 'feature_measurement'
                       AND column_name IN ('band_low', 'band_high')
                     ORDER BY column_name"""
            ).fetchall() == [
                {"column_name": "band_high", "data_type": "numeric"},
                {"column_name": "band_low", "data_type": "numeric"},
            ]
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname=%s AND pid<>pg_backend_pid()",
                (database,),
            )
            destructive_postgres_guard.execute(
                admin,
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)),
                scope="primary",
                family="drop-database",
            )


@pytest.mark.postgres
def test_retention_migration_upgrades_legacy_timer_and_deed_history(
    dsn: str, pg_store, destructive_postgres_guard
) -> None:
    _ = pg_store
    database = f"mip_test_retention_upgrade_{uuid4().hex}"
    database_dsn = _database_dsn(dsn, database)
    with psycopg.connect(dsn, autocommit=True) as admin:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)),
            scope="primary",
            family="create-database",
        )
    try:
        with psycopg.connect(database_dsn, autocommit=True, row_factory=dict_row) as conn:

            def apply_through_0023() -> None:
                conn.execute(
                    """CREATE TABLE public.schema_migrations (
                           version text PRIMARY KEY,
                           applied_at timestamptz NOT NULL DEFAULT now()
                       )"""
                )
                for migration in discover():
                    if migration.version == "0024_retention_classification_history":
                        break
                    with conn.transaction():
                        conn.execute(migration.sql)
                        conn.execute(
                            "INSERT INTO public.schema_migrations(version) VALUES (%s)",
                            (migration.version,),
                        )
                    conn.execute('SET search_path TO "$user", public')

            destructive_postgres_guard.migrate(
                database_dsn,
                database_dsn,
                apply_through_0023,
                scope="primary",
                database=database,
            )
            conn.execute(
                """INSERT INTO territorial_deed
                   (deed_id,source_id,instrument_ref,grantee_name,grantee_kind,
                    consideration_band,municipality,vault_path,ingested_at)
                   VALUES ('legacy-deed','legacy','instrument-1','Legacy LLC','entity',
                           'unknown','Alderbrook','/vault/legacy.enc',now())"""
            )
            conn.execute(
                """UPDATE territorial_deed
                      SET vault_path='deleted://retention/territorial_deed/legacy-deed',
                          vault_deleted_at='2026-09-08T12:00:00Z',
                          vault_deletion_reason='retention_1y'
                    WHERE deed_id='legacy-deed'"""
            )
            conn.execute(
                """INSERT INTO audit(actor,action,object_kind,object_id)
                   VALUES ('legacy','retention:raw=2,dnt=1','retention','raw_hit')"""
            )

            assert destructive_postgres_guard.migrate(
                database_dsn,
                database_dsn,
                lambda: apply_migrations(conn),
                scope="primary",
                database=database,
            ) == [
                migration.version
                for migration in discover()
                if migration.version >= "0024_retention_classification_history"
            ]
            unavailable = conn.execute(
                """SELECT subject_id,reason,unavailable_count FROM retention_evidence_unavailable
                   ORDER BY reason"""
            ).fetchall()
            assert unavailable == [
                {
                    "subject_id": None,
                    "reason": "expired_under_retired_timer",
                    "unavailable_count": 3,
                },
                {
                    "subject_id": "territorial_deed:legacy-deed",
                    "reason": "tombstoned",
                    "unavailable_count": 1,
                },
            ]
            assert (
                conn.execute("SELECT count(*) AS count FROM retention_tombstone").fetchone()[
                    "count"
                ]
                == 1
            )
            assert (
                destructive_postgres_guard.migrate(
                    database_dsn,
                    database_dsn,
                    lambda: apply_migrations(conn),
                    scope="primary",
                    database=database,
                )
                == []
            )
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname=%s AND pid<>pg_backend_pid()",
                (database,),
            )
            destructive_postgres_guard.execute(
                admin,
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)),
                scope="primary",
                family="drop-database",
            )


@pytest.mark.postgres
def test_migration_does_not_fabricate_affirmative_terms_or_permitted_use(
    dsn: str, destructive_postgres_guard
) -> None:
    database = f"mip_test_activation_upgrade_{uuid4().hex}"
    database_dsn = _database_dsn(dsn, database)
    with psycopg.connect(dsn, autocommit=True) as admin:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)),
            scope="primary",
            family="create-database",
        )
    try:
        with psycopg.connect(database_dsn, autocommit=True, row_factory=dict_row) as conn:

            def apply_through_0013() -> None:
                conn.execute(
                    """CREATE TABLE public.schema_migrations (
                           version text PRIMARY KEY,
                           applied_at timestamptz NOT NULL DEFAULT now()
                       )"""
                )
                for migration in discover():
                    if migration.version == "0014_scoped_capability_activation_facts":
                        break
                    with conn.transaction():
                        conn.execute(migration.sql)
                        conn.execute(
                            "INSERT INTO public.schema_migrations(version) VALUES (%s)",
                            (migration.version,),
                        )
                    conn.execute('SET search_path TO "$user", public')

            destructive_postgres_guard.migrate(
                database_dsn,
                database_dsn,
                apply_through_0013,
                scope="primary",
                database=database,
            )
            conn.execute("SET SESSION AUTHORIZATION activation_operator")
            fixture = (
                Path(__file__).parent / "fixtures/activation_history_pre_migration.sql"
            ).read_text(encoding="utf-8")
            conn.execute(fixture)
            historical_gates = conn.execute(
                """SELECT capability_kind::text, capability_instance, gate_kind::text, satisfied
                     FROM activation_gate_evidence
                    WHERE evidence_id LIKE 'legacy-%'
                    ORDER BY evidence_id"""
            ).fetchall()
            assert {
                (row["capability_kind"], row["capability_instance"], row["gate_kind"])
                for row in historical_gates
                if row["satisfied"]
            } >= {
                ("access_rfid", None, "source_contract"),
                ("access_rfid", None, "identity_map"),
                ("access_rfid", None, "data_granularity_retention"),
                ("access_rfid", None, "privacy_basis"),
                ("paid_vendor", "legacy-vendor", "commercial_classification"),
            }
            conn.execute("RESET SESSION AUTHORIZATION")
            assert destructive_postgres_guard.migrate(
                database_dsn,
                database_dsn,
                lambda: apply_migrations(conn),
                scope="primary",
                database=database,
            ) == [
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

            observations = conn.execute(
                """SELECT predicate_kind::text, inspected, satisfied, subject, observed
                     FROM activation_requirement_observation
                    ORDER BY event_seq"""
            ).fetchall()
            assert observations == [
                {
                    "predicate_kind": "source_contract_recorded",
                    "inspected": True,
                    "satisfied": True,
                    "subject": "migrated:source_contract",
                    "observed": (
                        "migrated from activation_gate_evidence legacy-access-source-contract"
                    ),
                },
                {
                    "predicate_kind": "identity_map_available",
                    "inspected": True,
                    "satisfied": True,
                    "subject": "migrated:identity_map",
                    "observed": (
                        "migrated from activation_gate_evidence legacy-access-identity-map"
                    ),
                },
            ]
            assert (
                conn.execute("SELECT count(*) AS n FROM activation_source_use_terms").fetchone()[
                    "n"
                ]
                == 0
            )
            assert (
                conn.execute(
                    """SELECT count(*) AS n
                     FROM activation_requirement_observation
                    WHERE predicate_kind='source_use_terms_recorded'"""
                ).fetchone()["n"]
                == 0
            )
            assert (
                conn.execute(
                    """SELECT count(*) AS n
                     FROM activation_requirement_observation
                    WHERE capability_kind='patron_crm'"""
                ).fetchone()["n"]
                == 0
            )
            assert (
                conn.execute(
                    """SELECT count(*) AS n FROM activation_required_predicate
                    WHERE capability_kind='access_rfid' AND declared_mode='active'
                      AND predicate_kind='source_use_terms_recorded'"""
                ).fetchone()["n"]
                == 1
            )
            assert conn.execute(
                """SELECT bool_and(capability_fingerprint IS NULL) AS fingerprints_null,
                          bool_and(observed_state IS NULL) AS observed_states_null,
                          bool_and(trigger='operator') AS legacy_trigger
                     FROM activation_transition"""
            ).fetchone() == {
                "fingerprints_null": True,
                "observed_states_null": True,
                "legacy_trigger": True,
            }
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname=%s AND pid<>pg_backend_pid()",
                (database,),
            )
            destructive_postgres_guard.execute(
                admin,
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)),
                scope="primary",
                family="drop-database",
            )


def test_0007_upgrades_a_database_at_0006_in_one_transaction(
    dsn: str, destructive_postgres_guard
) -> None:
    """The new enum label is not referenced as a literal before its transaction commits."""

    database = f"mip_test_s32_upgrade_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)),
            scope="primary",
            family="create-database",
        )
    try:
        database_dsn = _database_dsn(dsn, database)
        with psycopg.connect(database_dsn, autocommit=True, row_factory=dict_row) as conn:

            def apply_through_0006() -> None:
                conn.execute(
                    """CREATE TABLE public.schema_migrations (
                           version text PRIMARY KEY,
                           applied_at timestamptz NOT NULL DEFAULT now()
                       )"""
                )
                migrations = discover()
                for migration in migrations:
                    if migration.version == "0007_retrieval_promotion":
                        break
                    with conn.transaction():
                        conn.execute(migration.sql)
                        conn.execute(
                            "INSERT INTO public.schema_migrations(version) VALUES (%s)",
                            (migration.version,),
                        )
                    conn.execute('SET search_path TO "$user", public')
                else:
                    raise AssertionError("0007_retrieval_promotion migration is missing")

            destructive_postgres_guard.migrate(
                database_dsn,
                database_dsn,
                apply_through_0006,
                scope="primary",
                database=database,
            )

            labels_before = {
                row["enumlabel"]
                for row in conn.execute(
                    """SELECT enumlabel FROM pg_enum e
                         JOIN pg_type t ON t.oid=e.enumtypid
                        WHERE t.typname='call_site'"""
                )
            }
            assert "RETRIEVAL" not in labels_before
            assert (
                conn.execute(
                    "SELECT to_regclass('public.retrieval_promotion') AS relation"
                ).fetchone()["relation"]
                is None
            )

            assert destructive_postgres_guard.migrate(
                database_dsn,
                database_dsn,
                lambda: apply_migrations(conn),
                scope="primary",
                database=database,
            ) == [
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
            assert (
                conn.execute(
                    "SELECT to_regclass('public.retrieval_promotion') AS relation"
                ).fetchone()["relation"]
                == "retrieval_promotion"
            )
            assert (
                conn.execute(
                    "SELECT 'RETRIEVAL' = ANY(enum_range(NULL::call_site)::text[]) AS present"
                ).fetchone()["present"]
                is True
            )
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname=%s AND pid<>pg_backend_pid()",
                (database,),
            )
            destructive_postgres_guard.execute(
                admin,
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)),
                scope="primary",
                family="drop-database",
            )


def test_two_fresh_baseline_applications_have_identical_catalogs(baseline_pair) -> None:
    _names, catalogs = baseline_pair
    assert catalogs[0] == catalogs[1]


def test_fresh_database_and_upgrade_from_phase5_produce_equivalent_phase6_schema(
    baseline_pair,
) -> None:
    """Preserve the frozen Phase 6 acceptance name at the reset boundary.

    ADR-0026 replaces in-place historical upgrades with two independent fresh-baseline
    applications; their normalized catalogs must still be identical.
    """
    _names, catalogs = baseline_pair
    assert catalogs[0] == catalogs[1]


def test_legacy_uncorrelated_research_score_render_and_call_rows_remain_readable(
    dsn: str, baseline_pair
) -> None:
    """The baseline retains nullable legacy correlation columns for archived-row restores."""
    names, _catalogs = baseline_pair
    with psycopg.connect(_database_dsn(dsn, names[0]), row_factory=dict_row) as conn:
        nullable = conn.execute(
            """SELECT table_name,column_name,is_nullable
               FROM information_schema.columns
               WHERE table_schema='public' AND (
                 (table_name='research_run' AND column_name='evaluation_run_id') OR
                 (table_name='score' AND column_name='evaluation_run_id') OR
                 (table_name='render' AND column_name='evaluation_run_id') OR
                 (table_name='call_log' AND column_name='evaluation_run_id'))
               ORDER BY table_name"""
        ).fetchall()
        assert len(nullable) == 4
        assert all(row["is_nullable"] == "YES" for row in nullable)


def test_baseline_catalog_excludes_retired_objects_and_keeps_live_rails(
    dsn: str, baseline_pair
) -> None:
    names, _catalogs = baseline_pair
    with psycopg.connect(_database_dsn(dsn, names[0]), row_factory=dict_row) as conn:
        retired = conn.execute(
            """SELECT count(*) AS count
               FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
               WHERE n.nspname='public'
                 AND c.relname ~ '(human_acceptance|first_party_offboard|deletion_instruction)'"""
        ).fetchone()
        assert retired == {"count": 0}
        gates = conn.execute(
            """SELECT enumlabel FROM pg_enum
               WHERE enumtypid='public.activation_gate_kind'::regtype
               ORDER BY enumsortorder"""
        ).fetchall()
        assert [row["enumlabel"] for row in gates] == [
            "source_contract",
            "identity_map",
            "permitted_use",
            "commercial_classification",
            "data_granularity_retention",
            "privacy_basis",
            "feed_approval",
            "mailbox_ownership",
        ]
        roles = conn.execute(
            """SELECT rolname FROM pg_roles
               WHERE rolname IN ('first_party_writer','first_party_operator',
                                 'human_acceptance_operator') ORDER BY rolname"""
        ).fetchall()
        assert roles == [{"rolname": "first_party_writer"}]


def test_pre_baseline_ledger_is_refused_without_executing_the_baseline(
    dsn: str, destructive_postgres_guard
) -> None:
    database = f"legacy_ledger_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        destructive_postgres_guard.execute(
            admin,
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)),
            scope="primary",
            family="create-database",
        )
    try:
        with psycopg.connect(_database_dsn(dsn, database), autocommit=True) as conn:
            conn.execute(
                """CREATE TABLE schema_migrations (
                       version TEXT PRIMARY KEY,
                       applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                   )"""
            )
            conn.execute("INSERT INTO schema_migrations(version) VALUES ('0075_legacy')")
            with pytest.raises(RuntimeError, match="pre-baseline schema cannot be upgraded"):
                destructive_postgres_guard.migrate(
                    _database_dsn(dsn, database),
                    _database_dsn(dsn, database),
                    lambda: apply_migrations(conn),
                    scope="primary",
                    database=database,
                )
            assert conn.execute("SELECT to_regclass('public.household')").fetchone() == (None,)
    finally:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname=%s AND pid<>pg_backend_pid()",
                (database,),
            )
            destructive_postgres_guard.execute(
                admin,
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database)),
                scope="primary",
                family="drop-database",
            )
