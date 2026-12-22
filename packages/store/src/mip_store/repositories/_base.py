# ruff: noqa: F401, F403, F405, F811
"""``PostgresStore`` — the real store (Architecture B.2, MVP step 1).

Every invariant lives here **twice**: as a typed pre-check in the write API, so callers get
an error that names the rule they broke, and as a constraint or trigger in migration 0001,
so the rule still holds for anything that bypasses this class. The pre-checks are not
belt-and-braces decoration — they are the layer that produces useful errors — and the
database is not decoration either, because "enforced by CHECK constraint, not by
convention" (Tech §2) means the schema has to be able to stand alone.

The behavioural contract is :mod:`mip_contracts.testing.conformance.store`, and it is the
*single source of truth*: this class and ``InMemoryStore`` must pass it identically
(Architecture E.3). Where the two deliberately differ, the difference is listed in
:data:`DOCUMENTED_DIVERGENCES` rather than discovered later by an agent whose unit tests
lied to them.

MVP depth (plan §2, store row): the DDL is complete — every table exists, because schema
costs nothing to create — while the write APIs are real only for the MVP surface. The
surfaces belonging to components that remain stubs (graph and later on-ramps), queue
cooldowns) raise :class:`~mip_contracts.errors.NotInMVP` on write and answer empty on read.
Empty is an answer; a write that silently did nothing is not.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import psycopg
from mip_contracts.domain import (
    AuditRow,
    CandidateQueueRow,
    DialValue,
    EnrichCacheRow,
    EntryContext,
    Fact,
    GraphEdge,
    GraphSummary,
    Household,
    HouseholdSnapshot,
    NewFact,
    Person,
    ResearchFlags,
    RunStateRow,
    ScoreRow,
    Slot,
    TieEvidence,
    TieSummary,
)
from mip_contracts.entity_resolution import PersistedRouteEvidence
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import (
    CallSite,
    DateStatus,
    EntryKind,
    FastlaneProcessingState,
    IdentitySourceKind,
    IdentityStatus,
    RenderKind,
    RenderStatus,
    ResolvedBy,
    RunOutcome,
    SlotState,
    TTLClass,
)
from mip_contracts.errors import (
    AppearanceImmutable,
    CacheKeyConflict,
    IllegalRenderTransition,
    MonotonicSlotViolation,
    NotInMVP,
    ResearchAbsentForbidden,
    SlotNotApplicable,
    SourceRecordImmutable,
    SupersessionRequired,
)
from mip_contracts.evaluation import (
    ArtifactLineage,
    EvaluationComparison,
    EvaluationComparisonDetail,
    EvaluationCorrectionIntent,
    EvaluationCorrectionLink,
    EvaluationExperiment,
    EvaluationGoldenCaseLink,
    EvaluationHistoryFilter,
    EvaluationJob,
    EvaluationJobEvent,
    EvaluationQualityCohort,
    EvaluationQualityCohortMembership,
    EvaluationRun,
    EvaluationRunDetail,
    EvaluationRunSummary,
    EvaluationSandbox,
    EvaluationStageEvent,
    EvaluationSubject,
    FeedbackRecord,
    ProviderCallAttempt,
    QualityMetric,
    SeedRevision,
    WorkbenchComponentStatus,
    WorkbenchSystemStatus,
    canonical_research_seed_json,
    seed_revision_content_hash,
)
from mip_contracts.evaluation_projection import (
    HISTORY_SORT_KEYS,
    classify_comparison_runs,
    current_feedback,
    history_cursor_operator,
    history_order_direction,
    is_terminal_evaluation_state,
    project_evaluation_run_summary_values,
    project_quality_feedback,
)
from mip_contracts.identity import IdentityHold, MergeDecision, SourceRecordRef
from mip_contracts.first_party import OriginClass
from mip_contracts.ids import (
    AuditId,
    DeedId,
    EvaluationCohortId,
    EvaluationComparisonId,
    EvaluationJobEventId,
    EvaluationJobId,
    EvaluationRunId,
    EvaluationStageEventId,
    EvaluationSubjectId,
    EventId,
    ExperimentId,
    FactId,
    FeedbackId,
    GoldenCaseId,
    HouseholdId,
    ModelRef,
    Money,
    PersonId,
    ProfileId,
    ProviderCallId,
    RenderId,
    RunId,
    SeedRevisionId,
)
from mip_contracts.ingest import DateRange, TerritorialDeedRecord
from mip_contracts.llm import CallLogEntry, CostReport
from mip_contracts.outcomes import (
    BehaviorClass,
    BehaviorMappingVersion,
    BehaviorTransition,
    Correction,
    FolioEntry,
    FolioProjection,
    FolioStatus,
    OutcomeAppearance,
    OutcomeEvent,
    OutcomeQuarantine,
    OutreachLogEntry,
    PreTourRequest,
    RateDecision,
    RejectionRecord,
)
from mip_contracts.render import (
    DeliveryClaim,
    DeliveryManifest,
    DeliveryReceipt,
    RenderDoc,
    RenderGateProof,
    RenderPeriod,
)
from mip_contracts.research import PersistedRejectReason, ResearchClaim, ResearchRunRecord
from mip_contracts.retention import (
    RetentionCandidates,
    RetentionReport,
    VaultRetentionReference,
)
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec
from mip_contracts.assessment import HouseholdAssessment
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.store import (
    ALERT_CODE_GATE_ACTOR,
    ALERT_CODE_GATE_KIND,
    ALERT_CODE_GATE_VERSION,
    RENDER_TRANSITIONS,
)
from mip_contracts.watch import (
    AnchorIndexRow,
    FeedCertificationPack,
    FeedQualityReport,
    FeedRevisionConflict,
    FeedRevisionFork,
    FeedRevisionMissingParent,
    FeedTimingSample,
    FastlaneHealthRecord,
    FastlaneProcessingClaim,
    IndexStamp,
    Match,
    RawHit,
    RecordedFeedObservation,
    SmtpDrillAttempt,
    SmtpDrillResult,
    WatchEvent,
    WatchOperatorItem,
)
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ..errors import StoreNotConfigured, translate
from ..migrations import apply_migrations, schema_state

logger = logging.getLogger(__name__)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from psycopg import Connection

    from ..postgres import PostgresStore

#: The only environment variable allowed to select the durable store (Phase 4 §7.2 V5).
DSN_ENV_VAR = "MIP_PG_DSN"

#: DDL-capable connection used only to apply numbered migrations. Runtime processes use
#: ``MIP_PG_DSN`` and should authenticate as a login belonging to the ``operator`` group.
MIGRATE_DSN_ENV_VAR = "MIP_PG_MIGRATE_DSN"

#: Write surfaces whose owning component is a stub at MVP (plan §2). Reads on these tables
#: answer empty; writes refuse loudly, because a write that quietly did nothing is exactly
#: the bug the single-writer discipline exists to prevent.
#:
#: Empty as of Phase 8.6: ``store.GraphStore.replace_edges`` was the last entry, and the
#: graph is no longer a stub. The tuple stays because the rule it encodes has not changed —
#: a future stubbed write surface belongs here rather than in a silent no-op.
NOT_IN_MVP_SURFACES: tuple[str, ...] = ()

#: Where ``PostgresStore`` and ``InMemoryStore`` deliberately differ. Both still pass
#: ``STORE_INVARIANT_CHECKS`` identically; these are behaviours the suite does not reach,
#: named here so nobody has to find them by being surprised.
DOCUMENTED_DIVERGENCES: tuple[str, ...] = (
    "PostgresStore.snapshot() derives HouseholdSnapshot.entry from the newest "
    "candidate_queue row, so `surfaced_by` reaches the dossier header without a second "
    "write. InMemoryStore keeps entry context in a separate test-scaffolding setter.",
    "Graph-edge writes remain stubbed in Postgres while graph is unimplemented; Phase 4.5 "
    "promotes watch events, raw hits, matches, and anchor-index replacement in all stores.",
    "PostgresStore writes its automatic audit rows from a database trigger, so a raw-SQL "
    "bypass is audited too; InMemoryStore writes them from the API.",
)


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _entity_identity(value: str) -> str:
    return " ".join(value.casefold().split())


def _municipality_identity(value: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", value).casefold().split())


def _require_fastlane_actor(actor: str) -> None:
    if actor != "fastlane":
        raise ValueError("only fastlane may write fastlane health")


def resolve_dsn(dsn: str | None = None) -> str:
    """The DSN from the argument or the environment, or a refusal to start."""
    if dsn:
        return dsn
    value = os.getenv(DSN_ENV_VAR)
    if value:
        return value
    raise StoreNotConfigured(f"no Postgres DSN: pass dsn= or set {DSN_ENV_VAR}")


def resolve_migrate_dsn(dsn: str | None = None) -> str | None:
    """Return only an explicitly supplied migration DSN; never fall back to runtime."""

    if dsn:
        return dsn
    return os.getenv(MIGRATE_DSN_ENV_VAR) or None


def _announce_runtime_schema(version: str | None, pending: int) -> None:
    """Emit the operator-visible separation status without disclosing either DSN."""

    suffix = "none" if pending == 0 else str(pending)
    print(
        f"schema version {version or 'none'}, migrations pending: {suffix} — "
        f"provide {MIGRATE_DSN_ENV_VAR} to apply",
        file=sys.stderr,
        flush=True,
    )


def _database_target_identity(conn: Any) -> tuple[str, str, int | None]:
    """Return a non-secret endpoint/database identity readable by the runtime role.

    ``inet_server_addr`` is NULL for Unix-domain sockets, so treating that as one generic
    ``local`` target would permit two same-name databases on different local clusters. For
    that transport, use the canonical socket directory supplied by libpq and the connection
    port. Neither source includes a username, password, or other DSN secret; callers
    intentionally expose only the generic mismatch error. A socket connection without an
    explicit socket directory fails closed because the runtime role cannot safely read the
    server-only configuration setting that would otherwise identify it.
    """

    row = conn.execute(
        """
        SELECT current_database() AS database_name,
               inet_server_addr()::text AS server_address,
               inet_server_port() AS server_port
        """
    ).fetchone()
    if row is None:
        raise StoreNotConfigured("unable to verify the runtime and migration database targets")
    if row["server_address"] is not None:
        return (row["database_name"], row["server_address"], row["server_port"])

    socket_directory = getattr(getattr(conn, "info", None), "host", None)
    if not isinstance(socket_directory, str) or not socket_directory.startswith("/"):
        raise StoreNotConfigured("unable to verify the runtime and migration database targets")
    connection_port = getattr(getattr(conn, "info", None), "port", None)
    port = connection_port if connection_port is not None else row["server_port"]
    return (
        row["database_name"],
        f"socket:{Path(socket_directory).resolve()}",
        int(port) if port else None,
    )


# --------------------------------------------------------------------------------------
# Row -> model
# --------------------------------------------------------------------------------------


def _fact_from_row(row: dict[str, Any]) -> Fact:
    return Fact(
        fact_id=FactId(row["fact_id"]),
        person_id=PersonId(row["person_id"]) if row["person_id"] else None,
        household_id=HouseholdId(row["household_id"]) if row["household_id"] else None,
        half=row["half"],
        category=row["category"],
        sensitivity=row["sensitivity"],
        body=row["body"],
        source_kind=row["source_kind"],
        source_url=row["source_url"],
        source_ref=row["source_ref"],
        confidence=float(row["confidence"]),
        source_date=row["source_date"],
        date_status=row["date_status"],
        research_run_id=RunId(row["research_run_id"]) if row["research_run_id"] else None,
        created_by=row["created_by"],
        valid_from=row["valid_from"],
        valid_to=row["valid_to"],
        corroborating_runs=row["corroborating_runs"],
        retrieved_at=row["retrieved_at"],
    )


def _effective_fact_from_row(row: dict[str, Any]) -> Fact:
    effective = dict(row)
    effective["person_id"] = effective.pop("effective_person_id")
    effective["household_id"] = effective.pop("effective_household_id")
    return _fact_from_row(effective)


def _slot_from_row(row: dict[str, Any]) -> Slot:
    return Slot(
        household_id=HouseholdId(row["household_id"]),
        person_id=PersonId(row["person_id"]) if row.get("person_id") else None,
        slot_name=row["slot_name"],
        family=row["family"],
        state=row["state"],
        fact_ref=FactId(row["fact_ref"]) if row["fact_ref"] else None,
        applicable=row["applicable"],
        value_weight=row["value_weight"],
        cost=row["cost"],
        as_of=row["as_of"],
        resolved_by=row["resolved_by"],
        research_contributed=row["research_contributed"],
    )


def _effective_slot_from_row(row: dict[str, Any]) -> Slot:
    """Overlay a base slot row with its latest identity-repair assignment."""

    effective = dict(row)
    if effective.get("assignment_state") is not None:
        effective["state"] = effective["assignment_state"]
        effective["fact_ref"] = effective["assignment_fact_ref"]
        effective["resolved_by"] = effective["assignment_resolved_by"]
        effective["research_contributed"] = effective["assignment_research_contributed"]
        effective["as_of"] = effective["assignment_as_of"]
    return _slot_from_row(effective)


def _person_from_row(row: dict[str, Any]) -> Person:
    return Person(
        person_id=PersonId(row["person_id"]),
        household_id=HouseholdId(row["household_id"]),
        full_name=row["full_name"],
        name_variants=row["name_variants"],
        spouse_name=row.get("spouse_name"),
        kind=row["kind"],
        tier=row["tier"],
        join_date=row["join_date"],
        cohort=row["cohort"],
        crm_ref=row["crm_ref"],
        status=row["status"],
        age_band=row["age_band"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _source_ref_from_row(row: dict[str, Any]) -> SourceRecordRef:
    return SourceRecordRef(
        source_kind=row["source_kind"],
        upstream_id=row["upstream_id"],
        observed_at=row["observed_at"],
        payload_fingerprint=row["payload_fingerprint"],
    )


def _identity_hold_from_row(row: dict[str, Any]) -> IdentityHold:
    return IdentityHold(
        hold_id=row["hold_id"],
        existing_person_id=PersonId(row["existing_person_id"]),
        incoming_person_id=PersonId(row["incoming_person_id"]),
        conflicting_fields={key: tuple(value) for key, value in row["conflicting_fields"].items()},
        created_at=row["created_at"],
        status=row["status"],
    )


def _merge_decision_from_row(row: dict[str, Any]) -> MergeDecision:
    return MergeDecision(
        person_id=PersonId(row["person_id"]),
        attached_source=SourceRecordRef(
            source_kind=row["attached_source_kind"],
            upstream_id=row["attached_upstream_id"],
            observed_at=row["attached_observed_at"],
            payload_fingerprint=row["attached_payload_fingerprint"],
        ),
        method=row["method"],
        compared_fields={key: tuple(value) for key, value in row["compared_fields"].items()},
        decided_at=row["decided_at"],
        decided_by=row["decided_by"],
    )


def _tie_from_row(row: dict[str, Any]) -> TieSummary:
    return TieSummary(
        member_id=PersonId(row["member_id"]),
        kind=row["kind"],
        normalized_weight=row["normalized_weight"],
        evidence=TieEvidence(**row["evidence"]),
        evidence_phrase=row["evidence_phrase"],
        edge_id=row["edge_id"],
    )


class _PostgresBase:
    """Connection ownership and private helpers retained below the public facade."""

    def __init__(
        self,
        conn: Connection[Any],
        *,
        inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
        actor: str = "store",
        request_actor: str | None = None,
    ) -> None:
        self._conn = conn
        self._conn.row_factory = dict_row  # type: ignore[assignment]
        self.inventory = inventory
        self.actor = actor
        self.request_actor = request_actor
        # Session advisory locks are re-entrant per PostgreSQL session, so they cannot
        # serialize two threads sharing this connection on their own.  Keep one
        # re-entrant process lock per activation capability; re-entrancy is required by
        # composed effects such as a poll operation which enters the same guard twice.
        self._activation_locks: dict[tuple[str, str | None], Any] = {}
        self._activation_locks_guard = RLock()
        self._first_party_execution_locks: dict[str, Any] = {}
        # Plaintext SMTP send claims live only for the owning locked transaction. They are
        # never persisted or logged; the durable attempt contains only their SHA-256.
        self._smtp_drill_active_claims: dict[str, str] = {}

    if TYPE_CHECKING:

        def research_flags(self, household: HouseholdId) -> ResearchFlags: ...

        def run_detail(self, run: EvaluationRunId) -> EvaluationRunDetail | None: ...

        def correct(self, household: HouseholdId, slot: str, *, reason: str) -> None: ...

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> PostgresStore:
        return cast(PostgresStore, self)

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def _write(self, actor: str | None = None) -> Iterator[None]:
        """One transaction, one actor, and Postgres errors translated on the way out.

        The actor rides in a transaction-local GUC so the ``audit`` trigger can name it
        without every INSERT having to carry it (F9.9).
        """
        with self._conn.transaction():
            self._conn.execute(
                "SELECT set_config('mip.actor', %s, true)",
                (self.request_actor or actor or self.actor,),
            )
            try:
                yield
            except psycopg.Error as exc:
                translated = translate(exc)
                if translated is not None:
                    raise translated from exc
                raise

    @contextmanager
    def transaction(self) -> Iterator[PostgresStore]:
        """Public unit-of-work capability used by research's gate/mapper boundary.

        Individual write APIs keep their own ``_write`` scopes; psycopg turns those into
        savepoints under this outer transaction, so a failed multi-write plan rolls back
        as one unit without changing any component's single-write behavior.
        """
        with self._conn.transaction():
            try:
                yield cast("PostgresStore", self)
            except psycopg.Error as exc:
                translated = translate(exc)
                if translated is not None:
                    raise translated from exc
                raise

    def _require_phase88_writer(self, expected_role: str) -> None:
        """Require one least-privilege Phase 8.8 login and its sole writer group."""
        surfaces = {
            "phase88_watch_writer": (
                (
                    "feed_certification",
                    "recorded_feed_revision",
                    "recorded_feed_observation",
                    "feed_quality_report",
                ),
                (),
            ),
            "phase88_timing_writer": (("feed_timing_sample",), ()),
            "phase88_smtp_writer": (
                ("smtp_drill_attempt", "smtp_drill_result"),
                ("smtp_drill_attempt",),
            ),
        }
        if expected_role not in surfaces:
            raise ValueError("unknown Phase 8.8 writer role")
        relations, update_relations = surfaces[expected_role]
        row = self._conn.execute(
            """
            WITH RECURSIVE reachable_roles(oid) AS (
                SELECT oid
                  FROM pg_catalog.pg_roles
                 WHERE rolname = session_user
                UNION
                SELECT membership.roleid
                  FROM pg_catalog.pg_auth_members AS membership
                  JOIN reachable_roles AS reachable
                    ON reachable.oid = membership.member
            ),
            target_schema(oid) AS (
                SELECT relation.relnamespace
                  FROM pg_catalog.pg_class AS relation
                 WHERE relation.oid = pg_catalog.to_regclass('schema_migrations')
            ),
            identity_posture AS (
                SELECT login.oid AS login_oid,
                       writer.oid AS writer_oid,
                       target_schema.oid AS schema_oid
                  FROM pg_catalog.pg_roles AS login
                  JOIN pg_catalog.pg_roles AS writer ON writer.rolname = %s
                  JOIN pg_catalog.pg_auth_members AS membership
                    ON membership.member = login.oid
                   AND membership.roleid = writer.oid
                   AND membership.inherit_option
                   AND NOT membership.admin_option
                  CROSS JOIN target_schema
                 WHERE login.rolname = session_user
                   AND login.rolcanlogin
                   AND login.rolinherit
                   AND NOT writer.rolcanlogin
                   AND writer.rolinherit
            )
            SELECT
                current_user IN (session_user, %s) AS identity_is_exact,
                (SELECT pg_catalog.count(*) = 2
                          AND pg_catalog.bool_and(
                              role.rolname IN (session_user, %s)
                              AND NOT role.rolsuper
                              AND NOT role.rolcreatedb
                              AND NOT role.rolcreaterole
                              AND NOT role.rolreplication
                              AND NOT role.rolbypassrls
                          )
                   FROM reachable_roles AS reachable
                   JOIN pg_catalog.pg_roles AS role ON role.oid = reachable.oid
                ) AS role_closure_is_exact,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      JOIN pg_catalog.pg_database AS database
                        ON database.datdba = reachable.oid
                ) AS owns_no_database,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      JOIN pg_catalog.pg_namespace AS namespace
                        ON namespace.nspowner = reachable.oid
                ) AS owns_no_schema,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      JOIN pg_catalog.pg_class AS relation
                        ON relation.relowner = reachable.oid
                ) AS owns_no_relation,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      JOIN pg_catalog.pg_proc AS procedure
                        ON procedure.proowner = reachable.oid
                ) AS owns_no_function,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      JOIN pg_catalog.pg_type AS type
                        ON type.typowner = reachable.oid
                ) AS owns_no_type,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_database AS database
                     WHERE pg_catalog.has_database_privilege(
                               reachable.oid, database.oid, 'CREATE'
                           )
                ) AS has_no_database_create,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_database AS database
                     WHERE pg_catalog.has_database_privilege(
                               reachable.oid, database.oid, 'CONNECT WITH GRANT OPTION'
                           )
                        OR pg_catalog.has_database_privilege(
                               reachable.oid, database.oid, 'CREATE WITH GRANT OPTION'
                           )
                        OR pg_catalog.has_database_privilege(
                               reachable.oid, database.oid, 'TEMP WITH GRANT OPTION'
                           )
                ) AS has_no_database_grant_option,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_namespace AS namespace
                     WHERE pg_catalog.left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND pg_catalog.has_schema_privilege(
                               reachable.oid, namespace.oid, 'CREATE'
                           )
                ) AS has_no_schema_create,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_namespace AS namespace
                     WHERE pg_catalog.left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND (
                            pg_catalog.has_schema_privilege(
                                reachable.oid, namespace.oid, 'USAGE WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_schema_privilege(
                                reachable.oid, namespace.oid, 'CREATE WITH GRANT OPTION'
                            )
                       )
                ) AS has_no_schema_grant_option,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_class AS relation
                      JOIN pg_catalog.pg_namespace AS namespace
                        ON namespace.oid = relation.relnamespace
                     WHERE relation.relkind IN ('r', 'p', 'v', 'm', 'f')
                       AND pg_catalog.left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND (
                            (
                                pg_catalog.has_table_privilege(
                                    reachable.oid, relation.oid, 'SELECT'
                                )
                                AND NOT (
                                    relation.relnamespace = posture.schema_oid
                                    AND relation.relname = ANY(%s)
                                )
                            )
                            OR (
                                pg_catalog.has_table_privilege(
                                    reachable.oid, relation.oid, 'INSERT'
                                )
                                AND NOT (
                                    relation.relnamespace = posture.schema_oid
                                    AND relation.relname = ANY(%s)
                                )
                            )
                            OR (
                                pg_catalog.has_table_privilege(
                                    reachable.oid, relation.oid, 'UPDATE'
                                )
                                AND NOT (
                                    relation.relnamespace = posture.schema_oid
                                    AND relation.relname = ANY(%s)
                                )
                            )
                            OR pg_catalog.has_table_privilege(
                                reachable.oid, relation.oid, 'DELETE'
                            )
                            OR pg_catalog.has_table_privilege(
                                reachable.oid, relation.oid, 'TRUNCATE'
                            )
                            OR pg_catalog.has_table_privilege(
                                reachable.oid, relation.oid, 'REFERENCES'
                            )
                            OR pg_catalog.has_table_privilege(
                                reachable.oid, relation.oid, 'TRIGGER'
                            )
                       )
                ) AS relation_authority_is_exact,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_class AS relation
                      JOIN pg_catalog.pg_namespace AS namespace
                        ON namespace.oid = relation.relnamespace
                      JOIN pg_catalog.pg_attribute AS attribute
                        ON attribute.attrelid = relation.oid
                     WHERE attribute.attnum > 0
                       AND NOT attribute.attisdropped
                       AND relation.relkind IN ('r', 'p', 'v', 'm', 'f')
                       AND pg_catalog.left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND (
                            (
                                pg_catalog.has_column_privilege(
                                    reachable.oid, relation.oid, attribute.attnum, 'SELECT'
                                )
                                AND NOT (
                                    relation.relnamespace = posture.schema_oid
                                    AND relation.relname = ANY(%s)
                                )
                            )
                            OR (
                                pg_catalog.has_column_privilege(
                                    reachable.oid, relation.oid, attribute.attnum, 'INSERT'
                                )
                                AND NOT (
                                    relation.relnamespace = posture.schema_oid
                                    AND relation.relname = ANY(%s)
                                )
                            )
                            OR (
                                pg_catalog.has_column_privilege(
                                    reachable.oid, relation.oid, attribute.attnum, 'UPDATE'
                                )
                                AND NOT (
                                    relation.relnamespace = posture.schema_oid
                                    AND relation.relname = ANY(%s)
                                )
                            )
                            OR pg_catalog.has_column_privilege(
                                reachable.oid, relation.oid, attribute.attnum, 'REFERENCES'
                            )
                       )
                ) AS column_authority_is_exact,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_class AS relation
                      JOIN pg_catalog.pg_namespace AS namespace
                        ON namespace.oid = relation.relnamespace
                     WHERE relation.relkind IN ('r', 'p', 'v', 'm', 'f')
                       AND pg_catalog.left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND (
                            pg_catalog.has_table_privilege(
                                reachable.oid, relation.oid, 'SELECT WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_table_privilege(
                                reachable.oid, relation.oid, 'INSERT WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_table_privilege(
                                reachable.oid, relation.oid, 'UPDATE WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_table_privilege(
                                reachable.oid, relation.oid, 'DELETE WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_table_privilege(
                                reachable.oid, relation.oid, 'TRUNCATE WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_table_privilege(
                                reachable.oid, relation.oid, 'REFERENCES WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_table_privilege(
                                reachable.oid, relation.oid, 'TRIGGER WITH GRANT OPTION'
                            )
                       )
                ) AS has_no_relation_grant_option,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_class AS relation
                      JOIN pg_catalog.pg_namespace AS namespace
                        ON namespace.oid = relation.relnamespace
                      JOIN pg_catalog.pg_attribute AS attribute
                        ON attribute.attrelid = relation.oid
                     WHERE attribute.attnum > 0
                       AND NOT attribute.attisdropped
                       AND relation.relkind IN ('r', 'p', 'v', 'm', 'f')
                       AND pg_catalog.left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND (
                            pg_catalog.has_column_privilege(
                                reachable.oid, relation.oid, attribute.attnum,
                                'SELECT WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_column_privilege(
                                reachable.oid, relation.oid, attribute.attnum,
                                'INSERT WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_column_privilege(
                                reachable.oid, relation.oid, attribute.attnum,
                                'UPDATE WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_column_privilege(
                                reachable.oid, relation.oid, attribute.attnum,
                                'REFERENCES WITH GRANT OPTION'
                            )
                       )
                ) AS has_no_column_grant_option,
                NOT EXISTS (
                    SELECT 1
                      FROM pg_catalog.unnest(%s::TEXT[]) AS allowed(relation_name)
                     WHERE NOT pg_catalog.has_table_privilege(
                               session_user,
                               pg_catalog.format(
                                   '%%I.%%I',
                                   posture.schema_oid::pg_catalog.regnamespace,
                                   allowed.relation_name
                               ),
                               'SELECT'
                           )
                ) AS required_select_authority_exists,
                NOT EXISTS (
                    SELECT 1
                      FROM pg_catalog.unnest(%s::TEXT[]) AS allowed(relation_name)
                     WHERE NOT pg_catalog.has_table_privilege(
                               session_user,
                               pg_catalog.format(
                                   '%%I.%%I',
                                   posture.schema_oid::pg_catalog.regnamespace,
                                   allowed.relation_name
                               ),
                               'INSERT'
                           )
                ) AS required_insert_authority_exists,
                NOT EXISTS (
                    SELECT 1
                      FROM pg_catalog.unnest(%s::TEXT[]) AS allowed(relation_name)
                     WHERE NOT pg_catalog.has_table_privilege(
                               session_user,
                               pg_catalog.format(
                                   '%%I.%%I',
                                   posture.schema_oid::pg_catalog.regnamespace,
                                   allowed.relation_name
                               ),
                               'UPDATE'
                           )
                ) AS required_update_authority_exists,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_class AS sequence
                      JOIN pg_catalog.pg_namespace AS namespace
                        ON namespace.oid = sequence.relnamespace
                     WHERE sequence.relkind = 'S'
                       AND pg_catalog.left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND (
                            pg_catalog.has_sequence_privilege(
                                reachable.oid, sequence.oid, 'USAGE'
                            )
                            OR pg_catalog.has_sequence_privilege(
                                reachable.oid, sequence.oid, 'SELECT'
                            )
                            OR pg_catalog.has_sequence_privilege(
                                reachable.oid, sequence.oid, 'UPDATE'
                            )
                       )
                ) AS has_no_sequence_authority,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_class AS sequence
                      JOIN pg_catalog.pg_namespace AS namespace
                        ON namespace.oid = sequence.relnamespace
                     WHERE sequence.relkind = 'S'
                       AND pg_catalog.left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND (
                            pg_catalog.has_sequence_privilege(
                                reachable.oid, sequence.oid, 'USAGE WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_sequence_privilege(
                                reachable.oid, sequence.oid, 'SELECT WITH GRANT OPTION'
                            )
                            OR pg_catalog.has_sequence_privilege(
                                reachable.oid, sequence.oid, 'UPDATE WITH GRANT OPTION'
                            )
                       )
                ) AS has_no_sequence_grant_option,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_proc AS procedure
                      JOIN pg_catalog.pg_namespace AS namespace
                        ON namespace.oid = procedure.pronamespace
                     WHERE procedure.prosecdef
                       AND pg_catalog.left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND pg_catalog.has_function_privilege(
                               reachable.oid, procedure.oid, 'EXECUTE'
                           )
                ) AS has_no_security_definer_authority,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_proc AS procedure
                      JOIN pg_catalog.pg_namespace AS namespace
                        ON namespace.oid = procedure.pronamespace
                     WHERE pg_catalog.left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND pg_catalog.has_function_privilege(
                               reachable.oid, procedure.oid, 'EXECUTE WITH GRANT OPTION'
                           )
                ) AS has_no_function_grant_option,
                NOT EXISTS (
                    SELECT 1
                      FROM reachable_roles AS reachable
                      CROSS JOIN pg_catalog.pg_type AS type
                      JOIN pg_catalog.pg_namespace AS namespace
                        ON namespace.oid = type.typnamespace
                     WHERE pg_catalog.left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND pg_catalog.has_type_privilege(
                               reachable.oid, type.oid, 'USAGE WITH GRANT OPTION'
                           )
                ) AS has_no_type_grant_option,
                pg_catalog.has_schema_privilege(
                    session_user, posture.schema_oid, 'USAGE'
                ) AS required_schema_usage_exists
              FROM identity_posture AS posture
            """,
            (
                expected_role,
                expected_role,
                expected_role,
                list(relations),
                list(relations),
                list(update_relations),
                list(relations),
                list(relations),
                list(update_relations),
                list(relations),
                list(relations),
                list(update_relations),
            ),
        ).fetchone()
        if row is None or not all(bool(value) for value in row.values()):
            raise PermissionError(
                f"Phase 8.8 write requires the isolated {expected_role} principal"
            )

    @contextmanager
    def identity_transaction(self) -> Iterator[PostgresStore]:
        """The ingest-owned atomic boundary for source/person/hold writes.

        It uses the same nested-savepoint behavior as the public research unit of work but
        has a distinct capability name, so in-memory identity atomicity does not advertise
        a research transaction to code that intentionally treats its fake as plan-only.
        """
        with self.transaction():
            yield cast("PostgresStore", self)

    def _fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        return self._conn.execute(sql, params).fetchone()  # type: ignore[return-value]

    def _fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return self._conn.execute(sql, params).fetchall()  # type: ignore[return-value]

    def _next_id(self, sequence: str, prefix: str) -> str:
        row = self._fetchone("SELECT nextval(%s) AS n", (sequence,))
        assert row is not None
        return f"{prefix}-{row['n']:06d}"

    def _lock_vault_provenance(self, path: str | Path) -> None:
        """Serialize owned deed writes and retention for one physical vault artifact."""

        self._conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (str(Path(path).resolve()),),
        )

    def _audit_read(self, action: str, kind: str, object_id: str) -> None:
        """Postgres has no SELECT trigger, so folio *reads* are audited here (F9.9)."""
        self._conn.execute(
            "INSERT INTO audit (actor, action, object_kind, object_id) VALUES (%s,%s,%s,%s)",
            (self.request_actor or self.actor, action, kind, object_id),
        )

    def _insert_person(self, person: Person) -> None:
        """Insert a person without granting a derived id overwrite authority.

        Source resolution decides explicitly when identity fields may change.  A repeated
        create is an idempotent no-op, never an implicit update of a potentially different
        person who happened to receive the same derived id.
        """
        self._conn.execute(
            """
            INSERT INTO person (person_id, household_id, full_name, name_variants, kind,
                                tier, join_date, cohort, crm_ref, status, age_band, spouse_name)
            VALUES (%s,%s,%s,%s,%s::person_kind,%s,%s,%s,%s,%s::person_status,%s,%s)
            ON CONFLICT (person_id) DO NOTHING
            """,
            (
                person.person_id,
                person.household_id,
                person.full_name,
                Jsonb(person.name_variants),
                person.kind.value,
                person.tier,
                person.join_date,
                person.cohort,
                person.crm_ref,
                person.status.value,
                person.age_band,
                person.spouse_name,
            ),
        )

    def _initialize(self, household: HouseholdId, slots: list[Slot]) -> None:
        for slot in slots:
            if slot.state is not SlotState.UNKNOWN:
                raise MonotonicSlotViolation(
                    "slots are initialised UNKNOWN; a resolved slot is the resolver's job"
                )
            self._conn.execute(
                """
                INSERT INTO slot (household_id, person_id, slot_name, family, applicable, value_weight,
                                  cost)
                VALUES (%s,%s,%s,%s::signal_family,%s,%s,%s)
                ON CONFLICT (household_id, person_id, slot_name) DO NOTHING
                """,
                (
                    household,
                    slot.person_id,
                    slot.slot_name,
                    slot.family.value,
                    slot.applicable,
                    slot.value_weight,
                    slot.cost,
                ),
            )

    def _persist_claim(self, claim: ResearchClaim) -> None:
        self._conn.execute(
            """
            INSERT INTO research_claim (claim_id, run_id, category, state, claim, source_url,
                                        source_title, source_date, date_status, confidence, anchors,
                                        corroborating_models, mapped_slot, quarantine_reason, slot,
                                        evidence_record_id, education, contact, family)
            VALUES (%s,%s,%s::claim_category,%s::research_claim_state,%s,%s,%s,%s,
                    %s::date_status,%s::claim_confidence,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (claim_id) DO UPDATE SET
                corroborating_models = EXCLUDED.corroborating_models,
                mapped_slot = EXCLUDED.mapped_slot,
                quarantine_reason = EXCLUDED.quarantine_reason,
                slot = EXCLUDED.slot,
                evidence_record_id = EXCLUDED.evidence_record_id,
                education = EXCLUDED.education,
                contact = EXCLUDED.contact,
                family = EXCLUDED.family,
                source_title = EXCLUDED.source_title
            """,
            (
                claim.claim_id,
                claim.run_id,
                claim.category.value,
                claim.state.value,
                claim.claim,
                claim.source_url,
                claim.source_title,
                claim.source_date,
                claim.date_status.value,
                claim.confidence.value,
                Jsonb(claim.anchors),
                claim.corroborating_models,
                claim.mapped_slot,
                claim.quarantine_reason,
                claim.slot,
                claim.evidence_record_id,
                # Issue #321. The producer's typed schooling, stored so a remap re-reads the
                # same payload the first mapping saw; without it the replay would write a
                # payload-less record and the two would silently disagree.
                Jsonb(claim.education.model_dump(mode="json"))
                if claim.education is not None
                else None,
                Jsonb(claim.contact.model_dump(mode="json")) if claim.contact is not None else None,
                Jsonb(claim.family.model_dump(mode="json")) if claim.family is not None else None,
            ),
        )

    def _run_from_row(self, row: dict[str, Any]) -> ResearchRunRecord:
        claims = [
            ResearchClaim(
                claim_id=claim["claim_id"],
                run_id=claim["run_id"],
                category=claim["category"],
                state=claim["state"],
                claim=claim["claim"],
                source_url=claim["source_url"],
                source_title=claim.get("source_title"),
                source_date=claim["source_date"],
                date_status=claim["date_status"],
                confidence=claim["confidence"],
                anchors=claim["anchors"],
                corroborating_models=claim["corroborating_models"],
                mapped_slot=claim["mapped_slot"],
                quarantine_reason=claim["quarantine_reason"],
                slot=claim["slot"],
                evidence_record_id=claim["evidence_record_id"],
                education=claim["education"],
                contact=claim.get("contact"),
                family=claim.get("family"),
            )
            for claim in self._fetchall(
                "SELECT * FROM research_claim WHERE run_id = %s ORDER BY claim_seq",
                (row["run_id"],),
            )
        ]
        return ResearchRunRecord(
            run_id=RunId(row["run_id"]),
            evaluation_run_id=(
                EvaluationRunId(row["evaluation_run_id"]) if row.get("evaluation_run_id") else None
            ),
            household_id=(HouseholdId(row["household_id"]) if row["household_id"] else None),
            deed_id=DeedId(row["deed_id"]) if row.get("deed_id") else None,
            profile_id=ProfileId(row["profile_id"]) if row.get("profile_id") else None,
            person_id=PersonId(row["person_id"]) if row.get("person_id") else None,
            call_site=row["call_site"],
            prompt_version=row["prompt_version"],
            model=row["model"],
            gateway=row["gateway"],
            search_engine=row["search_engine"],
            identity_status=row["identity_status"],
            identity_anchors_used=row["identity_anchors_used"],
            ambiguous_candidates=row["ambiguous_candidates"],
            footprint_verdict=row["footprint_verdict"],
            source_leads=row["source_leads"],
            outcome=row["outcome"],
            exhaustion_cause=row["exhaustion_cause"],
            searches_used=row["searches_used"],
            tokens_in=row["tokens_in"],
            tokens_out=row["tokens_out"],
            truncation_axis=row.get("truncation_axis"),
            truncation_mode=row.get("truncation_mode"),
            cost=row["cost"],
            claims=claims,
            claims_returned=row["claims_returned"],
            claims_mapped=row["claims_mapped"],
            review_state=row["review_state"],
            review_reasons=row["review_reasons"],
            run_kind=row["run_kind"],
            parent_run_id=row["parent_run_id"],
            cache_key=row["cache_key"],
            narrative=row["narrative"],
            unknowns=row["unknowns"],
            contradictions=row["contradictions"],
            sources_checked_but_empty=row["sources_checked_but_empty"],
            refusal_reason=row["refusal_reason"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
        )

    @staticmethod
    def _delivery_receipt_from_row(row: dict[str, Any]) -> DeliveryReceipt:
        return DeliveryReceipt(
            render_id=RenderId(row["render_id"]),
            channel=row["channel"],
            delivered_at=row["delivered_at"],
            attempt=row["attempt"],
            latency_seconds=(
                float(row["latency_seconds"]) if row["latency_seconds"] is not None else None
            ),
            delivery_key=row["delivery_key"],
            event_id=EventId(row["event_id"]) if row["event_id"] else None,
            transport_message_id=row["transport_message_id"],
            artifact_paths=tuple(row.get("artifact_paths") or ()),
        )

    @classmethod
    def _delivery_claim_from_row(cls, row: dict[str, Any]) -> DeliveryClaim:
        receipt = cls._delivery_receipt_from_row(row) if row["state"] == "delivered" else None
        return DeliveryClaim(
            delivery_key=row["delivery_key"],
            render_id=RenderId(row["render_id"]),
            channel=row["channel"],
            event_id=EventId(row["event_id"]) if row["event_id"] else None,
            state=row["state"],
            claim_token=row["claim_token"],
            lease_until=row["lease_until"],
            attempt=row["attempt"],
            claimed_at=row["claimed_at"],
            finished_at=row["finished_at"],
            retryable=row["retryable"],
            failure=row["failure"],
            receipt=receipt,
            manifest=(
                DeliveryManifest.model_validate(row["manifest"])
                if row.get("manifest") and row["manifest"] != {}
                else None
            ),
            transport_message_id=row.get("transport_message_id"),
            accepted_at=row.get("accepted_at"),
        )

    def _append_evaluation_job_event(
        self,
        job_id: EvaluationJobId,
        run_id: EvaluationRunId,
        state: str,
        detail: dict[str, Any],
    ) -> EvaluationJobEventId:
        """Append inside an existing orchestrator transaction."""
        event_id = EvaluationJobEventId(str(uuid4()))
        self._conn.execute(
            """INSERT INTO evaluation_job_event (event_id,job_id,run_id,state,detail,at)
               VALUES (%s,%s,%s,%s,%s,now())""",
            (event_id, job_id, run_id, state, Jsonb(detail)),
        )
        return event_id

    @staticmethod
    def _correction_intent_from_row(row: dict[str, Any]) -> EvaluationCorrectionIntent:
        return EvaluationCorrectionIntent.model_validate(
            {
                "intent_id": row["intent_id"],
                "run_id": row["run_id"],
                "claim_id": row["claim_id"],
                "render_id": row["render_id"],
                "household_id": row["household_id"],
                "target_slot": row["target_slot"],
                "old_value": row["old_value"],
                "new_value": row["new_value"],
                "correction": row["correction"],
                "derived_request": row["derived_request"],
                "actor": row["actor"],
                "state": row["state"],
                "correction_ref": row["correction_ref"],
                "derived_run_id": row["derived_run_id"],
                "reason": row["reason"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )

    @staticmethod
    def _evaluation_run_from_row(row: dict[str, Any]) -> EvaluationRun:
        sandbox = None
        if row["sandbox_person_id"] and row["sandbox_household_id"]:
            sandbox = EvaluationSandbox(
                run_id=EvaluationRunId(row["run_id"]),
                person_id=PersonId(row["sandbox_person_id"]),
                household_id=HouseholdId(row["sandbox_household_id"]),
            )
        return EvaluationRun.model_validate(
            {
                "run_id": row["run_id"],
                "seed_revision_id": row["seed_revision_id"],
                "experiment_id": row["experiment_id"],
                "mode": row["mode"],
                "state": row["state"],
                "snapshot": row["snapshot"],
                "sandbox": sandbox,
                "retry_of": row["retry_of"],
                "derived_from": row["derived_from"],
                "derivation": row["derivation"],
                "preflight_fingerprint": row["preflight_fingerprint"],
                "request_hash": row.get("request_hash"),
                "failure_reason": row.get("failure_reason"),
                "created_at": row["created_at"],
                "archived_at": row["archived_at"],
            }
        )

    def _update_fastlane_health(self, **values: Any) -> None:
        columns = {"updated_at": _now(), **values}
        names = list(columns)
        with self._write("fastlane"):
            self._conn.execute(
                "INSERT INTO fastlane_health (only_row) VALUES (TRUE) "
                "ON CONFLICT (only_row) DO NOTHING"
            )
            self._conn.execute(
                "UPDATE fastlane_health SET "  # nosec B608
                + ", ".join(f"{name} = %s" for name in names)
                + " WHERE only_row",
                tuple(columns[name] for name in names),
            )

    @staticmethod
    def _fastlane_claim_from_row(row: dict[str, Any]) -> FastlaneProcessingClaim:
        return FastlaneProcessingClaim(
            dedupe_hash=row["dedupe_hash"],
            state=row["state"],
            claim_token=row["claim_token"],
            lease_until=row["lease_until"],
            reason=row["reason"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _match_from_row(row: dict[str, Any]) -> Match:
        return Match(
            match_id=row["match_id"],
            hit_id=row["hit_id"],
            person_id=PersonId(row["person_id"]),
            household_id=HouseholdId(row["household_id"]) if row["household_id"] else None,
            score=float(row["score"]),
            anchors_hit=row["anchors_hit"],
            state=row["state"],
            confirmed_by=row["confirmed_by"],
            confirmed_at=row["confirmed_at"],
        )


__all__ = tuple(name for name in globals() if not name.startswith("__"))

# The runtime export is intentionally derived from the module namespace so the repository
# mixins retain their existing compatibility surface.  Mypy cannot evaluate that dynamic
# expression, so describe the same surface only to the type checker; this has no runtime
# effect and keeps the mixins' existing imports annotation-only for the ratchet.
if TYPE_CHECKING:
    __all__ = (
        "annotations",
        "logging",
        "os",
        "re",
        "sys",
        "Iterator",
        "Sequence",
        "contextmanager",
        "UTC",
        "datetime",
        "timedelta",
        "Decimal",
        "Path",
        "TYPE_CHECKING",
        "Any",
        "uuid4",
        "psycopg",
        "dict_row",
        "Jsonb",
        "AuditRow",
        "CandidateQueueRow",
        "DialValue",
        "EnrichCacheRow",
        "EntryContext",
        "Fact",
        "GraphEdge",
        "GraphSummary",
        "Household",
        "HouseholdSnapshot",
        "NewFact",
        "Person",
        "ResearchFlags",
        "RunStateRow",
        "ScoreRow",
        "Slot",
        "TieEvidence",
        "TieSummary",
        "PersistedRouteEvidence",
        "CandidateEvent",
        "CallSite",
        "DateStatus",
        "EntryKind",
        "FastlaneProcessingState",
        "IdentitySourceKind",
        "IdentityStatus",
        "RenderKind",
        "RenderStatus",
        "ResolvedBy",
        "RunOutcome",
        "SlotState",
        "TTLClass",
        "AppearanceImmutable",
        "CacheKeyConflict",
        "IllegalRenderTransition",
        "MonotonicSlotViolation",
        "NotInMVP",
        "ResearchAbsentForbidden",
        "SlotNotApplicable",
        "SourceRecordImmutable",
        "SupersessionRequired",
        "ArtifactLineage",
        "EvaluationComparison",
        "EvaluationComparisonDetail",
        "EvaluationCorrectionIntent",
        "EvaluationCorrectionLink",
        "EvaluationExperiment",
        "EvaluationGoldenCaseLink",
        "EvaluationHistoryFilter",
        "EvaluationJob",
        "EvaluationJobEvent",
        "EvaluationQualityCohort",
        "EvaluationQualityCohortMembership",
        "EvaluationRun",
        "EvaluationRunDetail",
        "EvaluationRunSummary",
        "EvaluationSandbox",
        "EvaluationStageEvent",
        "EvaluationSubject",
        "FeedbackRecord",
        "ProviderCallAttempt",
        "QualityMetric",
        "SeedRevision",
        "WorkbenchComponentStatus",
        "WorkbenchSystemStatus",
        "canonical_research_seed_json",
        "seed_revision_content_hash",
        "HISTORY_SORT_KEYS",
        "classify_comparison_runs",
        "current_feedback",
        "history_cursor_operator",
        "history_order_direction",
        "is_terminal_evaluation_state",
        "project_evaluation_run_summary_values",
        "project_quality_feedback",
        "IdentityHold",
        "MergeDecision",
        "SourceRecordRef",
        "OriginClass",
        "AuditId",
        "DeedId",
        "EvaluationCohortId",
        "EvaluationComparisonId",
        "EvaluationJobEventId",
        "EvaluationJobId",
        "EvaluationRunId",
        "EvaluationStageEventId",
        "EvaluationSubjectId",
        "EventId",
        "ExperimentId",
        "FactId",
        "FeedbackId",
        "GoldenCaseId",
        "HouseholdId",
        "ModelRef",
        "Money",
        "PersonId",
        "ProviderCallId",
        "RenderId",
        "RunId",
        "SeedRevisionId",
        "DateRange",
        "TerritorialDeedRecord",
        "CallLogEntry",
        "CostReport",
        "BehaviorClass",
        "BehaviorMappingVersion",
        "BehaviorTransition",
        "Correction",
        "FolioEntry",
        "FolioProjection",
        "FolioStatus",
        "OutcomeAppearance",
        "OutcomeEvent",
        "OutcomeQuarantine",
        "OutreachLogEntry",
        "PreTourRequest",
        "RateDecision",
        "RejectionRecord",
        "DeliveryClaim",
        "DeliveryManifest",
        "DeliveryReceipt",
        "RenderDoc",
        "RenderGateProof",
        "RenderPeriod",
        "ResearchClaim",
        "PersistedRejectReason",
        "ResearchRunRecord",
        "RetentionCandidates",
        "RetentionReport",
        "VaultRetentionReference",
        "DEFAULT_SLOT_INVENTORY",
        "SlotSpec",
        "EvidenceScope",
        "ALERT_CODE_GATE_ACTOR",
        "ALERT_CODE_GATE_KIND",
        "ALERT_CODE_GATE_VERSION",
        "RENDER_TRANSITIONS",
        "AnchorIndexRow",
        "FeedCertificationPack",
        "FeedQualityReport",
        "FeedRevisionConflict",
        "FeedRevisionFork",
        "FeedRevisionMissingParent",
        "FeedTimingSample",
        "FastlaneHealthRecord",
        "FastlaneProcessingClaim",
        "IndexStamp",
        "Match",
        "RawHit",
        "RecordedFeedObservation",
        "SmtpDrillAttempt",
        "SmtpDrillResult",
        "WatchEvent",
        "WatchOperatorItem",
        "StoreNotConfigured",
        "translate",
        "apply_migrations",
        "schema_state",
        "logger",
        "DSN_ENV_VAR",
        "MIGRATE_DSN_ENV_VAR",
        "_now",
        "_entity_identity",
        "_municipality_identity",
        "_require_fastlane_actor",
        "resolve_dsn",
        "resolve_migrate_dsn",
        "_announce_runtime_schema",
        "_database_target_identity",
        "_PostgresBase",
        "_effective_fact_from_row",
        "_effective_slot_from_row",
    )
