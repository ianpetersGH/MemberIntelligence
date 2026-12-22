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
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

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
    TERMINAL_EVALUATION_STATES,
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
    project_evaluation_run_summary_values,
    project_quality_feedback,
)
from mip_contracts.identity import (
    IdentityHold,
    IdentityRepairResult,
    MergeDecision,
    SourceRecordRef,
)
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
from mip_contracts.outcomes import Correction, OutcomeEvent, OutreachLogEntry, RejectionRecord
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileProjectionInput,
    ProfileRepairMove,
    SlotRef,
    plan_merge_profile_move,
    plan_split_profile_move,
)
from mip_contracts.profile_projection import project_household
from mip_contracts.render import (
    DeliveryClaim,
    DeliveryManifest,
    DeliveryReceipt,
    RenderDoc,
    RenderGateProof,
    RenderPeriod,
)
from mip_contracts.research import PersistedRejectReason, ResearchClaim, ResearchRunRecord
from mip_contracts.retention import RetentionCandidates, RetentionReport, VaultRetentionReference
from mip_contracts.seed_identity import project_seed_identity_attributes
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec
from mip_contracts.store import (
    ALERT_CODE_GATE_ACTOR,
    ALERT_CODE_GATE_KIND,
    ALERT_CODE_GATE_VERSION,
    RENDER_TRANSITIONS,
)
from mip_contracts.timeutil import require_aware
from mip_contracts.watch import (
    AnchorIndexRow,
    FastlaneHealthRecord,
    FastlaneProcessingClaim,
    IndexStamp,
    Match,
    RawHit,
    WatchEvent,
    WatchOperatorItem,
)

from .errors import StoreNotConfigured, translate
from .migrations import apply_migrations, schema_state
from .repositories._base import *  # noqa: F401,F403
from .repositories.activation import ActivationRepo
from .repositories.adoption import AdoptionRepo
from .repositories.affiliation import AffiliationRepo
from .repositories.backtest import BacktestRepo
from .repositories.evaluation import EvaluationRepo
from .repositories.evidence import EvidenceRepo
from .repositories.exploration_learning import ExplorationLearningRepo
from .repositories.facts import FactsRepo
from .repositories.features import FeaturesRepo
from .repositories.first_party import FirstPartyRepo
from .repositories.graph import GraphCoreRepo
from .repositories.identity import IdentityRepo
from .repositories.identity_linking import IdentityLinkingRepo
from .repositories.learning import LearningRepo
from .repositories.monitor import MonitorRepo
from .repositories.notes import NotesRepo
from .repositories.operational import OperationalRepo
from .repositories.outcomes import OutcomesRepo
from .repositories.profiles import ProfilesRepo
from .repositories.queue import QueueRepo
from .repositories.relationships import ResearchRelationshipRepo
from .repositories.remaps import RemapsRepo
from .repositories.renders import RendersRepo
from .repositories.research import ResearchRepo
from .repositories.retrieval_promotion import RetrievalPromotionRepo
from .repositories.source_chassis import SourceChassisRepo
from .repositories.watch import WatchRepo

logger = logging.getLogger(__name__)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from psycopg import Connection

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


class PostgresStore(
    AdoptionRepo,
    AffiliationRepo,
    NotesRepo,
    ActivationRepo,
    SourceChassisRepo,
    FirstPartyRepo,
    IdentityLinkingRepo,
    GraphCoreRepo,
    BacktestRepo,
    ExplorationLearningRepo,
    OperationalRepo,
    ProfilesRepo,
    EvidenceRepo,
    FeaturesRepo,
    ResearchRelationshipRepo,
    IdentityRepo,
    RemapsRepo,
    FactsRepo,
    QueueRepo,
    ResearchRepo,
    RetrievalPromotionRepo,
    RendersRepo,
    OutcomesRepo,
    WatchRepo,
    EvaluationRepo,
    LearningRepo,
    MonitorRepo,
    _PostgresBase,
):
    """The single Postgres 16 store, behind the owned write APIs of Architecture C.2."""

    @classmethod
    def connect(
        cls,
        dsn: str | None = None,
        *,
        inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
        migrate: bool = True,
        migrate_dsn: str | None = None,
        actor: str = "store",
    ) -> PostgresStore:
        """Open a runtime connection and, only with separate authority, migrate it.

        Absence of ``MIP_PG_MIGRATE_DSN`` never grants the runtime login implicit DDL
        authority. We instead make a read-only schema-state check and refuse startup if
        it is behind. Local throwaway development may intentionally point both variables
        at the same DSN, but that remains an explicit composition choice.
        """

        runtime_dsn = resolve_dsn(dsn)
        migration_dsn = resolve_migrate_dsn(migrate_dsn)
        conn = psycopg.connect(runtime_dsn, autocommit=True, row_factory=dict_row)
        try:
            conn.execute("SET TIME ZONE 'UTC'")
            if migrate and migration_dsn is not None:
                migration_conn = psycopg.connect(
                    migration_dsn, autocommit=True, row_factory=dict_row
                )
                try:
                    migration_conn.execute("SET TIME ZONE 'UTC'")
                    if _database_target_identity(conn) != _database_target_identity(migration_conn):
                        raise StoreNotConfigured(
                            "runtime and migration DSNs must target the same database"
                        )
                    apply_migrations(migration_conn)
                finally:
                    migration_conn.close()
            if migrate:
                version, pending = schema_state(conn)
                if migration_dsn is None:
                    _announce_runtime_schema(version, len(pending))
                if pending:
                    if migration_dsn is not None:
                        raise StoreNotConfigured(
                            f"migration DSN left runtime schema {version or 'none'} with "
                            f"{len(pending)} pending migration(s); verify both DSNs target the same database"
                        )
                    raise StoreNotConfigured(
                        f"schema version {version or 'none'} has {len(pending)} pending migration(s); "
                        f"provide {MIGRATE_DSN_ENV_VAR} to apply them"
                    )
            return cls(conn, inventory=inventory, actor=actor)
        except BaseException:
            conn.close()
            raise

    def open_phase88_writer(self, dsn: str, *, expected_role: str, actor: str) -> PostgresStore:
        """Open an isolated component writer against this exact database target."""
        writer = type(self).connect(
            dsn,
            inventory=self.inventory,
            migrate=False,
            actor=actor,
        )
        try:
            if _database_target_identity(self._conn) != _database_target_identity(writer._conn):
                raise StoreNotConfigured(
                    "Phase 8.8 runtime and writer DSNs must target the same database"
                )
            if self._conn.info.user == writer._conn.info.user:
                raise StoreNotConfigured("Phase 8.8 writer must use a distinct service principal")
            writer._require_phase88_writer(expected_role)
            return writer
        except BaseException:
            writer.close()
            raise

    def __enter__(self) -> PostgresStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- transaction plumbing -----------------------------------------------------------

    # ==================================================================================
    # Identity spine — ``ingest`` owns *when*; store owns whether the write is legal.
    # ==================================================================================

    def effective_household_for_person(self, person_id: PersonId) -> HouseholdId | None:
        """Resolve a tombstoned provenance person to its current outbound household."""
        row = self._fetchone(
            """WITH RECURSIVE canonical AS (
                   SELECT person_id, household_id, identity_tombstone_for, 0 AS depth
                     FROM person WHERE person_id = %s
                   UNION ALL
                   SELECT person.person_id, person.household_id, person.identity_tombstone_for,
                          canonical.depth + 1
                     FROM person JOIN canonical
                       ON person.person_id = canonical.identity_tombstone_for
                    WHERE canonical.depth < 32
               )
               SELECT household_id FROM canonical
                WHERE identity_tombstone_for IS NULL
                ORDER BY depth DESC LIMIT 1""",
            (person_id,),
        )
        return None if row is None else HouseholdId(row["household_id"])

    # -- Phase 7.4 identity source records and decisions -------------------------------

    # -- Phase 7.5 repair overlays -----------------------------------------------------

    def link_fact_source_refs(self, fact_id: FactId, refs: list[SourceRecordRef]) -> None:
        """Append an explicit source trace; fact body and first observation remain immutable."""
        with self._write("ingest"):
            for ref in refs:
                exists = self._fetchone(
                    "SELECT 1 AS found FROM source_record WHERE source_kind = %s::identity_source_kind AND upstream_id = %s",
                    (ref.source_kind.value, ref.upstream_id),
                )
                if exists is None:
                    raise ValueError("fact source provenance needs a persisted source record")
                self._conn.execute(
                    """INSERT INTO fact_source_record (fact_id, source_kind, upstream_id)
                         VALUES (%s, %s::identity_source_kind, %s) ON CONFLICT DO NOTHING""",
                    (fact_id, ref.source_kind.value, ref.upstream_id),
                )

    def record_research_identity_subject(self, person_id: PersonId, subject: str) -> None:
        subject = subject.strip()
        if not subject or self.person_by_id(person_id) is None:
            raise ValueError("research subject needs a persisted person and nonempty subject")
        with self._write("research"):
            self._conn.execute(
                """INSERT INTO research_identity_subject (person_id, subject)
                     VALUES (%s, %s) ON CONFLICT (person_id, subject) DO NOTHING""",
                (person_id, subject),
            )

    def _research_subjects(self, person_id: PersonId) -> set[str]:
        """Return the complete append-only confirmed-subject history for a person."""
        return {
            str(row["subject"])
            for row in self._fetchall(
                "SELECT subject FROM research_identity_subject WHERE person_id = %s",
                (person_id,),
            )
        }

    def _effective_fact_rows(self, where: str, params: Sequence[Any]) -> list[dict[str, Any]]:
        return self._fetchall(
            f"""SELECT f.*, COALESCE(assignment.person_id, f.person_id) AS effective_person_id,
                       COALESCE(assignment.household_id, f.household_id) AS effective_household_id
                  FROM fact AS f
             LEFT JOIN LATERAL (
                 SELECT person_id, household_id FROM identity_fact_assignment AS source_assignment
                  WHERE source_assignment.fact_id = f.fact_id
                  ORDER BY source_assignment.assignment_seq DESC LIMIT 1
             ) AS assignment ON TRUE
                 WHERE {where}""",  # nosec B608
            params,
        )

    def _effective_slots_for(self, household: HouseholdId) -> list[Slot]:
        rows = self._fetchall(
            """SELECT DISTINCT ON (s.slot_name) s.*, assignment.state AS assignment_state,
                       assignment.fact_ref AS assignment_fact_ref,
                       assignment.resolved_by AS assignment_resolved_by,
                       assignment.research_contributed AS assignment_research_contributed,
                       assignment.as_of AS assignment_as_of
                  FROM slot AS s
             LEFT JOIN LATERAL (
                 SELECT state, fact_ref, resolved_by, research_contributed, as_of
                   FROM identity_slot_assignment AS source_assignment
                  WHERE source_assignment.household_id = s.household_id
                    AND source_assignment.person_id = s.person_id
                    AND source_assignment.slot_name = s.slot_name
                  ORDER BY source_assignment.assignment_seq DESC LIMIT 1
             ) AS assignment ON TRUE
                 WHERE s.household_id = %s
                 ORDER BY s.slot_name,
                   CASE COALESCE(assignment.state,s.state)
                     WHEN 'CONFIRMED' THEN 3 WHEN 'CONTRADICTED' THEN 2
                     WHEN 'ABSENT' THEN 1 ELSE 0 END DESC,
                   COALESCE(assignment.research_contributed,s.research_contributed) DESC,
                   s.person_id DESC""",
            (household,),
        )
        return [_effective_slot_from_row(row) for row in rows]

    @contextmanager
    def _identity_repair_transaction(self, operator: str) -> Iterator[None]:
        """Serialize one complete repair plan and its append-only writes.

        Repair reads cannot be a preview outside the write transaction: otherwise two
        inverse repairs can each observe an active pair and create a tombstone cycle.  The
        explicit serializable transaction combines deterministic row/advisory locks below
        with a final database-level serialization check for inputs introduced concurrently.
        """
        with self._conn.transaction():
            self._conn.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
            self._conn.execute("SELECT set_config('mip.actor', %s, true)", (operator,))
            try:
                yield
            except psycopg.Error as exc:
                translated = translate(exc)
                if translated is not None:
                    raise translated from exc
                raise

    def _lock_identity_repair_keys(self, keys: Sequence[str]) -> None:
        """Lock missing as well as persisted repair destinations in a stable order."""
        for key in sorted(set(keys)):
            self._conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))

    def _lock_identity_repair_people(
        self, person_ids: Sequence[PersonId]
    ) -> dict[PersonId, Person]:
        ids = sorted({str(person_id) for person_id in person_ids})
        rows = self._fetchall(
            "SELECT * FROM person WHERE person_id = ANY(%s) ORDER BY person_id FOR UPDATE",
            (ids,),
        )
        return {PersonId(str(row["person_id"])): _person_from_row(row) for row in rows}

    def _lock_identity_repair_inputs(
        self, person_ids: Sequence[PersonId], household_ids: Sequence[HouseholdId]
    ) -> None:
        """Lock every row whose state determines a repair plan.

        Participant ``FOR UPDATE`` locks block new FK-backed source, fact, and research
        rows.  Locking the existing effective overlays, slots, and holds also makes direct
        store callers wait rather than changing the plan half way through its calculation.
        """
        people = sorted({str(person_id) for person_id in person_ids})
        households = sorted({str(household_id) for household_id in household_ids})
        self._lock_identity_repair_keys(
            [f"identity-repair:household:{household}" for household in households]
        )
        self._fetchall(
            "SELECT household_id FROM household WHERE household_id = ANY(%s) "
            "ORDER BY household_id FOR UPDATE",
            (households,),
        )
        self._fetchall(
            "SELECT source_kind, upstream_id FROM source_record AS source "
            "WHERE source.person_id = ANY(%s) OR EXISTS ("
            "SELECT 1 FROM source_record_assignment AS assignment "
            "WHERE assignment.source_kind = source.source_kind "
            "AND assignment.upstream_id = source.upstream_id "
            "AND assignment.person_id = ANY(%s)) "
            "ORDER BY source_kind, upstream_id FOR UPDATE",
            (people, people),
        )
        self._fetchall(
            "SELECT assignment_seq FROM source_record_assignment AS assignment "
            "WHERE assignment.person_id = ANY(%s) OR EXISTS ("
            "SELECT 1 FROM source_record AS source "
            "WHERE source.source_kind = assignment.source_kind "
            "AND source.upstream_id = assignment.upstream_id "
            "AND source.person_id = ANY(%s)) "
            "ORDER BY assignment_seq FOR UPDATE",
            (people, people),
        )
        self._fetchall(
            "SELECT fact_id FROM fact AS fact "
            "LEFT JOIN LATERAL (SELECT person_id FROM identity_fact_assignment AS assignment "
            "WHERE assignment.fact_id = fact.fact_id ORDER BY assignment_seq DESC LIMIT 1) "
            "AS assignment ON TRUE "
            "WHERE COALESCE(assignment.person_id, fact.person_id) = ANY(%s) "
            "ORDER BY fact_id FOR UPDATE OF fact",
            (people,),
        )
        self._fetchall(
            "SELECT assignment_seq FROM identity_fact_assignment AS assignment "
            "WHERE assignment.person_id = ANY(%s) OR EXISTS ("
            "SELECT 1 FROM fact AS fact WHERE fact.fact_id = assignment.fact_id "
            "AND fact.person_id = ANY(%s)) ORDER BY assignment_seq FOR UPDATE",
            (people, people),
        )
        self._fetchall(
            "SELECT household_id, person_id, slot_name FROM slot WHERE household_id = ANY(%s) "
            "ORDER BY household_id, person_id, slot_name FOR UPDATE",
            (households,),
        )
        self._fetchall(
            "SELECT assignment_seq FROM identity_slot_assignment WHERE household_id = ANY(%s) "
            "ORDER BY assignment_seq FOR UPDATE",
            (households,),
        )
        self._fetchall(
            "SELECT confirmation_seq FROM research_identity_subject WHERE person_id = ANY(%s) "
            "ORDER BY confirmation_seq FOR UPDATE",
            (people,),
        )
        self._fetchall(
            "SELECT hold_id FROM identity_hold WHERE existing_person_id = ANY(%s) "
            "OR incoming_person_id = ANY(%s) ORDER BY hold_id FOR UPDATE",
            (people, people),
        )

    def _lock_identity_repair_sources(self, refs: Sequence[SourceRecordRef]) -> None:
        """Lock caller-selected source rows before split provenance classification."""
        for ref in sorted(refs, key=lambda item: (item.source_kind.value, item.upstream_id)):
            self._lock_identity_repair_keys(
                [f"identity-repair:source:{ref.source_kind.value}:{ref.upstream_id}"]
            )
            self._fetchall(
                "SELECT source_kind FROM source_record WHERE source_kind = %s::identity_source_kind "
                "AND upstream_id = %s FOR UPDATE",
                (ref.source_kind.value, ref.upstream_id),
            )
            self._fetchall(
                "SELECT assignment_seq FROM source_record_assignment "
                "WHERE source_kind = %s::identity_source_kind AND upstream_id = %s "
                "ORDER BY assignment_seq FOR UPDATE",
                (ref.source_kind.value, ref.upstream_id),
            )

    def repair_merge(
        self,
        person_a: PersonId,
        person_b: PersonId,
        *,
        reason: str,
        operator: str,
        apply: bool = False,
        disposition_ref: str | None = None,
    ) -> IdentityRepairResult:
        """Plan and apply a merge under one serializable, input-locked transaction."""
        operator = operator.strip()
        with self._identity_repair_transaction(operator or self.actor):
            self._lock_identity_repair_keys(
                [f"identity-repair:person:{person_a}", f"identity-repair:person:{person_b}"]
            )
            people = self._lock_identity_repair_people([person_a, person_b])
            if person_a in people and person_b in people:
                self._lock_identity_repair_inputs(
                    [person_a, person_b],
                    [people[person_a].household_id, people[person_b].household_id],
                )
            return self._repair_merge_locked(
                person_a,
                person_b,
                reason=reason,
                operator=operator,
                apply=apply,
                disposition_ref=disposition_ref,
            )

    # -- the guarded profile move (ADR-0024 slice 3, a baseline rail) ---------------------

    def _apply_profile_repair_move(self, move: ProfileRepairMove) -> PersonProfile:
        """Run the whole profile half of a repair through the one guarded SQL function.

        It runs inside the caller's already-open serializable transaction and opens none of
        its own: supersession, successor instantiation and the cadence write either all
        happen with the source/fact reassignment around them, or none of them does.
        """

        row = self._fetchone(
            "SELECT identity_repair_profile_move(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) AS move",
            (
                move.repair_kind.value,
                move.superseded_profile_id,
                move.successor_profile_id,
                move.destination_household_id,
                move.person_id,
                move.display_name,
                move.operator,
                move.reason,
                move.disposition_ref,
                move.repaired_at,
                move.research_posture.value if move.research_posture is not None else None,
                move.last_research_attempt_at,
                move.next_refresh_due_at,
            ),
        )
        assert row is not None
        return PersonProfile.model_validate(row["move"]["successor"])

    def _restore_successor_slots(
        self,
        source_slots: Sequence[Slot],
        *,
        household: HouseholdId,
        person: PersonId,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Re-resolve moved facts through the ordinary guarded profile-slot path."""

        targets = {
            slot.slot_name: slot for slot in self.effective_slots_for_profile(household, person)
        }
        restored: list[str] = []
        conflicts: list[str] = []
        for source in sorted(source_slots, key=lambda slot: slot.slot_name):
            if source.fact_ref is None or source.resolved_by is None:
                continue
            target = targets.get(source.slot_name)
            if target is not None and target.state is not SlotState.UNKNOWN:
                # Same-state resolution is an intentional no-op in the ordinary resolver.
                # Compare the fact first so CONFIRMED(A) cannot be reported as a successful
                # restoration of CONFIRMED(B).
                if target.state is source.state and target.fact_ref == source.fact_ref:
                    continue
                conflicts.append(source.slot_name)
                continue
            if source.resolved_by is ResolvedBy.research and source.state is SlotState.ABSENT:
                conflicts.append(source.slot_name)
                continue
            try:
                self.resolve_profile_slot(
                    SlotRef(
                        household_id=household,
                        person_id=person,
                        slot_name=source.slot_name,
                    ),
                    source.state,
                    source.fact_ref,
                    source.resolved_by,
                )
            except MonotonicSlotViolation:
                conflicts.append(source.slot_name)
            else:
                restored.append(source.slot_name)
        return tuple(restored), tuple(conflicts)

    def _reproject_repaired_household(
        self, household: HouseholdId, *, computed_at: datetime
    ) -> bool:
        """Append the household's next projection version, or say it has no profiles.

        ADR-0024 §2: a repair "must append a new projection version for both affected
        households inside the same transaction, or refuse.  A repair that leaves a household
        unable to describe itself is a half-done repair."  There is one household shape that
        cannot describe itself at all — one with no profile — and appending a receipt for it
        is not possible rather than merely skipped: ``HouseholdProjection`` requires at least
        one contributing profile and ``household_projection_append()`` refuses an empty set.

        A **superseded** profile contributes nothing.  Its own slot rows are frozen as of
        supersession and are never rewritten — that is the point of the freeze — but the
        evidence that resolved them has left, and a receipt is a statement about the
        household *now*.  Crediting a retired profile with a fact whose effective owner is
        another household's person is the same cross-profile claim the repair exists to
        avoid, and it would also disagree with ``_effective_slots_for``, which the repair's
        own overlay clear has already brought to UNKNOWN.  The base rows stay exactly where
        they are; only this derived view declines to read them.
        """

        profiles = self.profiles_for_household(household)
        if not profiles:
            return False
        inputs = tuple(
            ProfileProjectionInput(
                profile=profile,
                slots=tuple(self.effective_slots_for_profile(household, profile.person_id)),
            )
            for profile in profiles
        )
        self.append_household_projection(
            project_household(household, inputs), computed_at=computed_at
        )
        return True

    def _reproject_repaired_households(
        self, *households: HouseholdId, computed_at: datetime
    ) -> tuple[str, ...]:
        return tuple(
            household
            for household in sorted({str(item) for item in households})
            if self._reproject_repaired_household(HouseholdId(household), computed_at=computed_at)
        )

    def _refuse_repair_touching_a_profiled_household(self, *households: HouseholdId | None) -> None:
        """Refuse a repair naming any household that already holds a ``PersonProfile``.

        The scope is the **household**, not the named person.  The baseline profiles exactly one
        person per household, so an ordinary post-ingest household — a candidate plus a
        spouse added through ``add_person`` — has one profiled person and one unprofiled
        one.  A person-scoped guard lets a repair naming only the unprofiled people through,
        and the merge overlay it then writes is addressed to whichever person won
        ``_effective_slots_for``'s collapse across the household: in a migrated household,
        the origin-profile person.  That write resolves one profile's slot with another
        person's fact, and it surfaces only later, as a household
        ``household_projection_append()`` will no longer accept a receipt for.

        Refusing at household scope closes that path from the front.  It is deliberately a
        *wider refusal* and nothing more: profile-aware repair stays unimplemented pending
        ADR-0024's acceptance, and no repair gains the ability to move a profile.

        **Counts retired profiles too, deliberately** (issue #295 slice 5).  Every other
        household-scoped reader in the cadence and bench population now filters superseded
        rows out, and this one must not: a household that holds a retired profile has still
        had a profile instantiated in it, its person-scoped slot rows are still there, and
        the baseline's cross-profile rails still apply to them.  Filtering here would
        reopen exactly the transfer path this refusal exists to close, on the households most
        likely to be repaired again.
        """

        for household in households:
            if household is None:
                continue
            if self.profiles_for_household(household):
                raise ValueError(
                    "identity repair must complete before PersonProfile instantiation; "
                    "profile-owned slot evidence cannot be transferred across people "
                    f"(refused: household {household} already holds a PersonProfile)"
                )

    def _repair_merge_locked(
        self,
        person_a: PersonId,
        person_b: PersonId,
        *,
        reason: str,
        operator: str,
        apply: bool = False,
        disposition_ref: str | None = None,
    ) -> IdentityRepairResult:
        reason, operator = reason.strip(), operator.strip()
        if not reason or not operator:
            raise ValueError("identity repair requires nonempty reason and operator")
        primary, secondary = self.person_by_id(person_a), self.person_by_id(person_b)
        if primary is None or secondary is None or person_a == person_b:
            raise ValueError("merge needs two distinct persisted people")
        move = (
            None
            if disposition_ref is None
            else plan_merge_profile_move(
                superseded=self.profile_for_person(secondary.household_id, person_b),
                existing_successor=self.profile_for_person(primary.household_id, person_a),
                destination_household_id=primary.household_id,
                person_id=person_a,
                display_name=primary.full_name,
                operator=operator,
                reason=reason,
                disposition_ref=disposition_ref,
                repaired_at=datetime.now(UTC),
            )
        )
        # The waiver is keyed on the **plan**, not on the argument.  A disposition reference
        # buys exactly the households the plan adjudicates and nothing else: when there is no
        # profile to move, the reference has bought nothing and the household-scoped refusal
        # stands word for word.  Keying it on `disposition_ref is not None` instead let
        # "nothing to move" and "refusal skipped" be true at the same time, so a repair
        # naming only the unprofiled people of profiled households ran the legacy
        # cross-boundary path — the exact shape ADR-0024's Context names and slice 1 widened
        # the guard to close from the front.
        if move is None:
            self._refuse_repair_touching_a_profiled_household(
                primary.household_id, secondary.household_id
            )
        tombstone = self._fetchone(
            "SELECT identity_tombstone_for FROM person WHERE person_id = %s", (person_b,)
        )
        if tombstone and tombstone["identity_tombstone_for"] == person_a:
            return IdentityRepairResult(
                action="merge",
                applied=False,
                idempotent=True,
                primary_person_id=person_a,
                secondary_person_id=person_b,
            )
        if (
            primary_tombstone := self._fetchone(
                "SELECT identity_tombstone_for FROM person WHERE person_id = %s", (person_a,)
            )
        ) and primary_tombstone["identity_tombstone_for"] is not None:
            raise ValueError("merge refuses a non-idempotent tombstoned participant")
        if tombstone and tombstone["identity_tombstone_for"] is not None:
            raise ValueError("merge refuses a non-idempotent tombstoned participant")
        subjects_a, subjects_b = (
            self._research_subjects(person_a),
            self._research_subjects(person_b),
        )
        if (
            subjects_a
            and subjects_b
            and (len(subjects_a) != 1 or len(subjects_b) != 1 or subjects_a != subjects_b)
        ):
            return IdentityRepairResult(
                action="merge",
                applied=False,
                primary_person_id=person_a,
                secondary_person_id=person_b,
                refusal="refused: research-confirmed identities point at distinct subjects",
            )
        refs = self.source_refs_for(person_b)
        if not refs:
            raise ValueError("merge needs at least one source record to retain decision evidence")
        fact_rows = self._effective_fact_rows(
            "COALESCE(assignment.person_id, f.person_id) = %s", (person_b,)
        )
        moved_facts = [FactId(str(row["fact_id"])) for row in fact_rows]
        source_slots = (
            self.effective_slots_for_profile(secondary.household_id, person_b)
            if move is not None
            else self._effective_slots_for(secondary.household_id)
        )
        moved_slots = [slot for slot in source_slots if slot.fact_ref in moved_facts]
        report = IdentityRepairResult(
            action="merge",
            applied=apply,
            primary_person_id=person_a,
            secondary_person_id=person_b,
            household_id=str(primary.household_id),
            moved_sources=tuple(f"{ref.source_kind.value}:{ref.upstream_id}" for ref in refs),
            moved_fact_ids=tuple(str(item) for item in moved_facts),
            moved_slots=tuple(slot.slot_name for slot in moved_slots),
            superseded_profile_id=(
                str(move.superseded_profile_id)
                if move is not None and move.superseded_profile_id is not None
                else None
            ),
            successor_profile_id=(str(move.successor_profile_id) if move is not None else None),
        )
        if not apply:
            return report
        with self.identity_transaction(), self._write(operator):
            self._conn.execute(
                "UPDATE person SET identity_tombstone_for = %s WHERE person_id = %s",
                (person_a, person_b),
            )
            for ref in refs:
                self._conn.execute(
                    """INSERT INTO source_record_assignment
                           (source_kind, upstream_id, person_id, operation, reason, operator)
                         VALUES (%s::identity_source_kind, %s, %s, 'merge', %s, %s)""",
                    (ref.source_kind.value, ref.upstream_id, person_a, reason, operator),
                )
                self._insert_operator_decision(
                    person_a, ref, person_b, reason, operator, "merged_from"
                )
            for fact_id in moved_facts:
                self._conn.execute(
                    """INSERT INTO identity_fact_assignment
                           (fact_id, person_id, household_id, operation, reason, operator)
                         VALUES (%s, %s, %s, 'merge', %s, %s)""",
                    (fact_id, person_a, primary.household_id, reason, operator),
                )
            if secondary.household_id != primary.household_id:
                target_slots = {
                    slot.slot_name: slot for slot in self._effective_slots_for(primary.household_id)
                }
                for source in source_slots:
                    if source not in moved_slots:
                        continue
                    target = target_slots.get(source.slot_name)
                    # ADR-0024 §2, and the sentence the refusal this slice replaces is made
                    # of: **no copying of resolved slot state across a person or household
                    # boundary, ever**.  On the profile-aware path the successor's slots are
                    # born UNKNOWN through ``person_profile_seed_slots()`` and the moved
                    # facts re-resolve through the ordinary path, so ``slot_profile_fact_owner()``
                    # adjudicates every one of them instead of being handed a finished answer.
                    # The *clear* below still runs: without it the origin household would go
                    # on reading a resolved slot backed by a fact that has left it.
                    if move is None and (target is None or target.state is SlotState.UNKNOWN):
                        self._insert_slot_assignment(
                            primary.household_id,
                            source.model_copy(
                                update={
                                    "person_id": target.person_id
                                    if target is not None
                                    else person_a
                                }
                            ),
                            "merge",
                            reason,
                            operator,
                        )
                    self._insert_slot_assignment(
                        secondary.household_id,
                        source.model_copy(
                            update={
                                "state": SlotState.UNKNOWN,
                                "fact_ref": None,
                                "resolved_by": None,
                                "research_contributed": False,
                            }
                        ),
                        "merge",
                        reason,
                        operator,
                    )
            self._conn.execute(
                """UPDATE identity_hold SET status = 'closed', closed_at = now(), closed_by = %s,
                       resolution_reason = %s
                     WHERE status = 'open' AND ((existing_person_id = %s AND incoming_person_id = %s)
                       OR (existing_person_id = %s AND incoming_person_id = %s))""",
                (operator, reason, person_a, person_b, person_b, person_a),
            )
            if move is not None:
                self._apply_profile_repair_move(move)
                restored, restoration_conflicts = self._restore_successor_slots(
                    moved_slots,
                    household=primary.household_id,
                    person=person_a,
                )
                report = report.model_copy(
                    update={
                        "restored_slots": restored,
                        "restoration_conflicts": restoration_conflicts,
                        "reprojected_household_ids": self._reproject_repaired_households(
                            primary.household_id,
                            secondary.household_id,
                            computed_at=move.repaired_at,
                        ),
                    }
                )
        return report

    def repair_split(
        self,
        person_id: PersonId,
        refs: list[SourceRecordRef],
        *,
        reason: str,
        operator: str,
        new_person_id: PersonId,
        new_household_id: HouseholdId,
        apply: bool = False,
        disposition_ref: str | None = None,
    ) -> IdentityRepairResult:
        """Plan and apply a split under one serializable, input-locked transaction."""
        operator = operator.strip()
        with self._identity_repair_transaction(operator or self.actor):
            self._lock_identity_repair_keys(
                [
                    f"identity-repair:person:{person_id}",
                    f"identity-repair:person:{new_person_id}",
                ]
            )
            people = self._lock_identity_repair_people([person_id, new_person_id])
            original = people.get(person_id)
            if original is not None:
                self._lock_identity_repair_sources(refs)
                self._lock_identity_repair_inputs(
                    [person_id, new_person_id], [original.household_id, new_household_id]
                )
            return self._repair_split_locked(
                person_id,
                refs,
                reason=reason,
                operator=operator,
                new_person_id=new_person_id,
                new_household_id=new_household_id,
                apply=apply,
                disposition_ref=disposition_ref,
            )

    def _repair_split_locked(
        self,
        person_id: PersonId,
        refs: list[SourceRecordRef],
        *,
        reason: str,
        operator: str,
        new_person_id: PersonId,
        new_household_id: HouseholdId,
        apply: bool = False,
        disposition_ref: str | None = None,
    ) -> IdentityRepairResult:
        reason, operator = reason.strip(), operator.strip()
        if not reason or not operator or not refs:
            raise ValueError(
                "identity split requires selected sources and nonempty reason/operator"
            )
        original = self.person_by_id(person_id)
        if original is None:
            raise ValueError("split needs a persisted person")
        move = (
            None
            if disposition_ref is None
            else plan_split_profile_move(
                source_profile=self.profile_for_person(original.household_id, person_id),
                destination_household_id=new_household_id,
                person_id=new_person_id,
                display_name=original.full_name,
                operator=operator,
                reason=reason,
                disposition_ref=disposition_ref,
                repaired_at=datetime.now(UTC),
            )
        )
        # Source *and* destination.  A split's destination was previously covered only
        # incidentally, by the `has_people`/`resolved_slots`/municipality compatibility check
        # far below and only when the household already exists; the profile rail itself never
        # looked at it.  As in the merge above, the waiver is keyed on the plan: with no
        # profile to move the disposition reference has bought nothing, and both households
        # are refused exactly as before.  A planned split adjudicates only its destination —
        # the source profile is deliberately not superseded (`0072`'s header) — so the
        # destination is still refused if it already holds a profile.
        self._refuse_repair_touching_a_profiled_household(
            *((original.household_id, new_household_id) if move is None else (new_household_id,))
        )
        source_tombstone = self._fetchone(
            "SELECT identity_tombstone_for FROM person WHERE person_id = %s", (person_id,)
        )
        if source_tombstone and source_tombstone["identity_tombstone_for"] is not None:
            raise ValueError("split refuses a tombstoned source person")
        if new_person_id == person_id:
            raise ValueError("split destination person must be new and distinct from the source")
        selected = {(ref.source_kind, ref.upstream_id) for ref in refs}
        current = [self.person_for_source(ref.source_kind, ref.upstream_id) for ref in refs]
        if any(item not in {person_id, new_person_id} for item in current):
            raise ValueError("split source is not attached to the named person")
        idempotent = bool(current) and all(item == new_person_id for item in current)
        destination = self._fetchone(
            "SELECT identity_tombstone_for FROM person WHERE person_id = %s", (new_person_id,)
        )
        if destination and destination["identity_tombstone_for"] is not None:
            raise ValueError("split refuses a tombstoned destination person")
        if destination and not idempotent:
            raise ValueError("split destination person already exists; choose a new person id")
        fact_rows = self._effective_fact_rows(
            "COALESCE(assignment.person_id, f.person_id) = %s", (person_id,)
        )
        moved: list[FactId] = []
        mixed: list[FactId] = []
        for row in fact_rows:
            fact_id = FactId(str(row["fact_id"]))
            provenance = {
                (IdentitySourceKind(item["source_kind"]), item["upstream_id"])
                for item in self._fetchall(
                    "SELECT source_kind, upstream_id FROM fact_source_record WHERE fact_id = %s",
                    (fact_id,),
                )
            }
            if provenance and provenance <= selected:
                moved.append(fact_id)
            elif provenance & selected:
                mixed.append(fact_id)
        source_slots = (
            self.effective_slots_for_profile(original.household_id, person_id)
            if move is not None
            else self._effective_slots_for(original.household_id)
        )
        moved_slots = [slot for slot in source_slots if slot.fact_ref in moved]
        report = IdentityRepairResult(
            action="split",
            applied=apply and not idempotent,
            idempotent=idempotent,
            primary_person_id=person_id,
            secondary_person_id=new_person_id,
            household_id=str(new_household_id),
            moved_sources=tuple(f"{ref.source_kind.value}:{ref.upstream_id}" for ref in refs),
            moved_fact_ids=tuple(str(item) for item in moved),
            moved_slots=tuple(item.slot_name for item in moved_slots),
            mixed_provenance_fact_ids=tuple(str(item) for item in mixed),
            successor_profile_id=(str(move.successor_profile_id) if move is not None else None),
        )
        if not apply or idempotent:
            return report
        old_household = self.household(original.household_id)
        assert old_household is not None
        destination_household = self.household(new_household_id)
        if destination_household is not None:
            # A pre-profile empty household carries only the temporary compatibility
            # owner for its UNKNOWN inventory.  It remains semantically empty and can be
            # the declared split destination; the first real person below adopts that
            # inventory atomically.
            has_people = self._fetchone(
                """SELECT 1 AS hit FROM person
                     WHERE household_id=%s AND person_id<>%s LIMIT 1""",
                (new_household_id, self._unprofiled_origin_person_id(new_household_id)),
            )
            resolved_slots = any(
                slot.state is not SlotState.UNKNOWN
                for slot in self._effective_slots_for(new_household_id)
            )
            if (
                has_people is not None
                or resolved_slots
                or destination_household.municipality != old_household.municipality
            ):
                raise ValueError(
                    "split destination household exists and is incompatible; choose a new household id"
                )
        split_person = original.model_copy(
            update={"person_id": new_person_id, "household_id": new_household_id}
        )
        with self.identity_transaction(), self._write(operator):
            if destination_household is None:
                self._conn.execute(
                    """INSERT INTO household (household_id, label, municipality, geo_anchors)
                         VALUES (%s, %s, %s, %s)""",
                    (
                        new_household_id,
                        f"{old_household.label} (identity split)",
                        old_household.municipality,
                        Jsonb(old_household.geo_anchors),
                    ),
                )
            self._insert_person(split_person)
            if destination_household is None:
                self._initialize(
                    new_household_id,
                    [
                        Slot(
                            household_id=new_household_id,
                            person_id=new_person_id,
                            slot_name=spec.slot_name,
                            family=spec.family,
                            value_weight=spec.value_weight,
                        )
                        for spec in self.inventory
                    ],
                )
            else:
                self._adopt_unprofiled_origin_slots(new_household_id, new_person_id)
            for ref in refs:
                self._conn.execute(
                    """INSERT INTO source_record_assignment
                           (source_kind, upstream_id, person_id, operation, reason, operator)
                         VALUES (%s::identity_source_kind, %s, %s, 'split', %s, %s)""",
                    (ref.source_kind.value, ref.upstream_id, new_person_id, reason, operator),
                )
                self._insert_operator_decision(
                    new_person_id, ref, person_id, reason, operator, "split_from"
                )
            for fact_id in moved:
                self._conn.execute(
                    """INSERT INTO identity_fact_assignment
                           (fact_id, person_id, household_id, operation, reason, operator)
                         VALUES (%s, %s, %s, 'split', %s, %s)""",
                    (fact_id, new_person_id, new_household_id, reason, operator),
                )
            for slot in moved_slots:
                # See the merge above: on the profile-aware path resolved slot state does
                # not cross the boundary.  The successor is seeded UNKNOWN and re-resolves
                # from the moved facts through the ordinary path; only the origin's clear
                # is written, so it stops reading a slot backed by a departed fact.
                if move is None:
                    self._insert_slot_assignment(
                        new_household_id,
                        slot.model_copy(update={"person_id": new_person_id}),
                        "split",
                        reason,
                        operator,
                    )
                self._insert_slot_assignment(
                    original.household_id,
                    slot.model_copy(
                        update={
                            "state": SlotState.UNKNOWN,
                            "fact_ref": None,
                            "resolved_by": None,
                            "research_contributed": False,
                        }
                    ),
                    "split",
                    reason,
                    operator,
                )
            if move is not None:
                self._apply_profile_repair_move(move)
                restored, restoration_conflicts = self._restore_successor_slots(
                    moved_slots,
                    household=new_household_id,
                    person=new_person_id,
                )
                report = report.model_copy(
                    update={
                        "restored_slots": restored,
                        "restoration_conflicts": restoration_conflicts,
                        "reprojected_household_ids": self._reproject_repaired_households(
                            original.household_id,
                            new_household_id,
                            computed_at=move.repaired_at,
                        ),
                    }
                )
        return report

    def _insert_operator_decision(
        self,
        person_id: PersonId,
        ref: SourceRecordRef,
        from_person: PersonId,
        reason: str,
        operator: str,
        field: str,
    ) -> None:
        self._conn.execute(
            """INSERT INTO merge_decision
                   (merge_decision_id, person_id, attached_source_kind, attached_upstream_id,
                    attached_observed_at, attached_payload_fingerprint, method, compared_fields,
                    decided_at, decided_by, reason)
                 VALUES (%s, %s, %s::identity_source_kind, %s, %s, %s, 'operator', %s,
                         now(), %s, %s)""",
            (
                str(uuid4()),
                person_id,
                ref.source_kind.value,
                ref.upstream_id,
                ref.observed_at,
                ref.payload_fingerprint,
                Jsonb({field: [str(from_person), str(person_id)]}),
                operator,
                reason,
            ),
        )

    def _insert_slot_assignment(
        self, household_id: HouseholdId, slot: Slot, operation: str, reason: str, operator: str
    ) -> None:
        if slot.person_id is None:
            raise SlotNotApplicable("identity slot assignments require a person-addressed slot")
        self._conn.execute(
            """INSERT INTO identity_slot_assignment
                   (household_id, person_id, slot_name, state, fact_ref, resolved_by, research_contributed,
                    as_of, operation, reason, operator)
                 VALUES (%s, %s, %s, %s::slot_state, %s, %s::resolved_by, %s, %s, %s, %s, %s)""",
            (
                household_id,
                slot.person_id,
                slot.slot_name,
                slot.state.value,
                slot.fact_ref,
                slot.resolved_by.value if slot.resolved_by else None,
                slot.research_contributed,
                slot.as_of,
                operation,
                reason,
                operator,
            ),
        )

    # -- research flags ------------------------------------------------------------------

    # ==================================================================================
    # FactWriter
    # ==================================================================================

    # ==================================================================================
    # SlotResolver
    # ==================================================================================

    # ==================================================================================
    # QueueWriter — ``entry`` only
    # ==================================================================================

    # ==================================================================================
    # ResearchRunStore — ``research`` only
    # ==================================================================================

    # ==================================================================================
    # RenderStore — the state machine lives here
    # ==================================================================================

    # ----------------------------------------------------------------------------------
    # EnrichCacheStore (C.2) — ``enrich_cache`` is ``enrichment``'s table
    # ----------------------------------------------------------------------------------

    # ==================================================================================
    # TerritorialDeedStore — ingest writes, entry reads
    # ==================================================================================

    # ==================================================================================
    # Retention — only recorded concrete dispositions; age never supplies authority
    # ==================================================================================

    # ==================================================================================
    # EntityRouteEvidenceStore — enrichment writes, entity resolution reads
    # ==================================================================================

    # ==================================================================================
    # DeliveryReceiptStore — atomic claims before SMTP, receipts after transport
    # ==================================================================================

    # ==================================================================================
    # OutcomeStore
    # ==================================================================================

    # ==================================================================================
    # ScoreStore / run_state
    # ==================================================================================

    # -- Phase 6 evaluation workbench -------------------------------------------------

    # These APIs deliberately use exact opaque IDs.  There is no household/time fallback:
    # that would make same-name experiments and overlapping runs unreconstructable.

    def _legacy_queue_evaluation(
        self,
        run: EvaluationRun,
        job: EvaluationJob,
        preflight_fingerprint: str | None = None,
        request_hash: str | None = None,
    ) -> EvaluationRunId:
        """Insert the run, job, sequence, and queued event in one transaction.

        ``request_hash`` is optional only for legacy direct callers.  The application
        queue always supplies it, making replay safe even after the in-process preflight
        cache has been consumed.
        """
        fingerprint = preflight_fingerprint or run.preflight_fingerprint
        if fingerprint != run.preflight_fingerprint:
            raise ValueError("queue preflight fingerprint does not match the evaluation run")
        request_hash = request_hash or run.request_hash
        if request_hash is not None and run.request_hash not in {None, request_hash}:
            raise ValueError("queue request hash does not match the evaluation run")
        if run.state.value != "created" or job.state.value != "queued":
            raise ValueError("queue_evaluation requires a created run and queued job")
        if job.run_id != run.run_id:
            raise ValueError("evaluation job must name the queued run")
        with self._write("orchestrator"):
            if request_hash is not None:
                existing = self._fetchone(
                    """SELECT run_id FROM evaluation_run
                       WHERE preflight_fingerprint=%s AND request_hash=%s
                       FOR UPDATE""",
                    (fingerprint, request_hash),
                )
                if existing is not None:
                    return EvaluationRunId(existing["run_id"])
            inserted = self._conn.execute(
                """INSERT INTO evaluation_run
                   (run_id,seed_revision_id,experiment_id,mode,state,snapshot,sandbox_person_id,
                    sandbox_household_id,retry_of,derived_from,derivation,preflight_fingerprint,
                    request_hash,failure_reason,created_at,archived_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,now()),%s)
                   ON CONFLICT (preflight_fingerprint,request_hash)
                   WHERE request_hash IS NOT NULL DO NOTHING
                   RETURNING run_id""",
                (
                    run.run_id,
                    run.seed_revision_id,
                    run.experiment_id,
                    run.mode.value,
                    run.state.value,
                    Jsonb(run.snapshot.model_dump(mode="json")),
                    run.sandbox.person_id if run.sandbox else None,
                    run.sandbox.household_id if run.sandbox else None,
                    run.retry_of,
                    run.derived_from,
                    run.derivation.value if run.derivation else None,
                    fingerprint,
                    request_hash,
                    run.failure_reason,
                    run.created_at,
                    run.archived_at,
                ),
            ).fetchone()
            if inserted is None:
                existing = self._fetchone(
                    """SELECT run_id FROM evaluation_run
                       WHERE preflight_fingerprint=%s AND request_hash=%s FOR UPDATE""",
                    (fingerprint, request_hash),
                )
                if (
                    existing is None
                ):  # pragma: no cover - concurrent conflict disappears only on corruption
                    raise RuntimeError("queue idempotency conflict has no existing evaluation run")
                return EvaluationRunId(existing["run_id"])
            self._conn.execute(
                """INSERT INTO evaluation_job (job_id,run_id,state,sequence,lease_owner,lease_expires_at,
                   cancel_requested_at,possible_cost,created_at,updated_at)
                   VALUES (%s,%s,%s,nextval('evaluation_job_sequence'),%s,%s,%s,%s,
                           COALESCE(%s,now()),COALESCE(%s,now()))""",
                (
                    job.job_id,
                    run.run_id,
                    job.state.value,
                    job.lease_owner,
                    job.lease_expires_at,
                    job.cancel_requested_at,
                    job.possible_cost,
                    job.created_at,
                    job.updated_at,
                ),
            )
            self._append_evaluation_job_event(job.job_id, run.run_id, "queued", {})
            self._conn.execute(
                "UPDATE evaluation_run SET state='queued' WHERE run_id=%s AND state='created'",
                (run.run_id,),
            )
        return run.run_id

    def _legacy_submit_evaluation_job(self, job: EvaluationJob) -> EvaluationJobId:
        if job.state.value != "queued":
            raise ValueError("submitted evaluation jobs start queued")
        with self._write("orchestrator"):
            updated = self._conn.execute(
                "UPDATE evaluation_run SET state='queued' WHERE run_id=%s AND state='created'",
                (job.run_id,),
            )
            if updated.rowcount != 1:
                raise ValueError("only a created evaluation run may be queued")
            self._conn.execute(
                """INSERT INTO evaluation_job (job_id,run_id,state,sequence,lease_owner,lease_expires_at,
                   cancel_requested_at,possible_cost,created_at,updated_at)
                   VALUES (%s,%s,%s,nextval('evaluation_job_sequence'),%s,%s,%s,%s,COALESCE(%s,now()),COALESCE(%s,now()))""",
                (
                    job.job_id,
                    job.run_id,
                    job.state.value,
                    job.lease_owner,
                    job.lease_expires_at,
                    job.cancel_requested_at,
                    job.possible_cost,
                    job.created_at,
                    job.updated_at,
                ),
            )
            self._append_evaluation_job_event(job.job_id, job.run_id, "queued", {})
        return job.job_id

    def _legacy_claim_evaluation_job(
        self, worker_id: str, lease_seconds: int
    ) -> EvaluationJob | None:
        """Atomically claim the ordered job and the singleton global execution lease."""
        with self._write("orchestrator"):
            # A running job with a durable provider intent crossed the uncertainty boundary.
            # Once its lease expires there is no honest automatic replay: park it for
            # operator attention.  A job with no intent has only deterministic/local work
            # behind it and can resume from persisted ``run_state`` rows.
            unknown = self._fetchall(
                """SELECT job_id,run_id FROM evaluation_job job
                   WHERE state='running' AND lease_expires_at < now()
                     AND EXISTS (SELECT 1 FROM evaluation_provider_call call
                                 WHERE call.run_id=job.run_id AND call.outcome='intended')
                   FOR UPDATE"""
            )
            for stale in unknown:
                self._conn.execute(
                    """UPDATE evaluation_provider_call
                       SET outcome='provider_outcome_unknown', completed_at=now(),
                           possible_cost_high=GREATEST(possible_cost_high, cost)
                       WHERE run_id=%s AND outcome='intended'""",
                    (stale["run_id"],),
                )
                possible = self._fetchone(
                    """SELECT COALESCE(sum(possible_cost_high),0) AS possible
                       FROM evaluation_provider_call
                       WHERE run_id=%s AND outcome='provider_outcome_unknown'""",
                    (stale["run_id"],),
                )
                self._conn.execute(
                    "UPDATE evaluation_job SET state='attention_required',lease_owner=NULL,lease_expires_at=NULL,possible_cost=%s,updated_at=now() WHERE job_id=%s",
                    (possible["possible"] if possible else 0, stale["job_id"]),
                )
                self._append_evaluation_job_event(
                    stale["job_id"],
                    stale["run_id"],
                    "attention_required",
                    {"reason": "expired lease with unmatched dispatched provider attempt"},
                )
                self._conn.execute(
                    "UPDATE evaluation_run SET state='attention_required' WHERE run_id=%s",
                    (stale["run_id"],),
                )
            safe = self._fetchall(
                """SELECT job_id,run_id FROM evaluation_job job
                   WHERE state='running' AND lease_expires_at < now()
                     AND NOT EXISTS (SELECT 1 FROM evaluation_provider_call call
                                     WHERE call.run_id=job.run_id AND call.outcome='intended')
                   FOR UPDATE"""
            )
            for stale in safe:
                self._conn.execute(
                    """UPDATE evaluation_job SET state='queued',lease_owner=NULL,
                       lease_expires_at=NULL,updated_at=now() WHERE job_id=%s""",
                    (stale["job_id"],),
                )
                self._conn.execute(
                    "UPDATE evaluation_run SET state='queued' WHERE run_id=%s", (stale["run_id"],)
                )
                self._append_evaluation_job_event(
                    stale["job_id"],
                    stale["run_id"],
                    "queued",
                    {"reason": "expired safe lease reclaimed"},
                )
            # Materialise and lock the singleton *before* selecting a queue row. Two fresh
            # workers otherwise see no row, each lease a different job, and only discover
            # the conflict while upserting the singleton -- exactly the read-before-act
            # race this queue exists to avoid.
            self._conn.execute(
                "INSERT INTO evaluation_execution_lease (only_row,updated_at) VALUES (true,now()) "
                "ON CONFLICT (only_row) DO NOTHING"
            )
            lease = self._fetchone(
                "SELECT * FROM evaluation_execution_lease WHERE only_row=true FOR UPDATE"
            )
            if (
                lease is not None
                and lease["expires_at"] is not None
                and lease["expires_at"] > _now()
            ):
                return None
            row = self._fetchone(
                """SELECT * FROM evaluation_job
                   WHERE state='queued' OR (state = 'leased' AND lease_expires_at < now())
                   ORDER BY sequence FOR UPDATE SKIP LOCKED LIMIT 1"""
            )
            if row is None:
                return None
            expires = _now() + timedelta(seconds=lease_seconds)
            self._conn.execute(
                """UPDATE evaluation_job SET state='leased',lease_owner=%s,lease_expires_at=%s,
                   updated_at=now() WHERE job_id=%s""",
                (worker_id, expires, row["job_id"]),
            )
            self._conn.execute(
                """INSERT INTO evaluation_execution_lease (only_row,job_id,owner,expires_at)
                   VALUES (true,%s,%s,%s)
                   ON CONFLICT (only_row) DO UPDATE SET job_id=EXCLUDED.job_id,owner=EXCLUDED.owner,
                   expires_at=EXCLUDED.expires_at,updated_at=now()""",
                (row["job_id"], worker_id, expires),
            )
            self._conn.execute(
                "UPDATE evaluation_run SET state='leased' WHERE run_id=%s", (row["run_id"],)
            )
            self._append_evaluation_job_event(
                row["job_id"], row["run_id"], "leased", {"worker_id": worker_id}
            )
            return EvaluationJob.model_validate(
                {**row, "state": "leased", "lease_owner": worker_id, "lease_expires_at": expires}
            )

    # ==================================================================================
    # DialStore is real at Phase 4.6; the remaining surfaces below are still stubs.
    #
    # Reads answer (empty is an answer); writes refuse, because a write that silently did
    # nothing would let a caller believe work happened (MVP plan §2, store row).
    # ==================================================================================

    # ==================================================================================
    # SnapshotReader
    # ==================================================================================

    def snapshot(self, household: HouseholdId, as_of: datetime | None = None) -> HouseholdSnapshot:
        """Slots + facts + graph summary + entry context, optionally ``as_of``.

        Reading a folio is an audited event (F9.9); Postgres has no SELECT trigger, so the
        audit row is written here.
        """
        record = self._fetchone("SELECT * FROM household WHERE household_id = %s", (household,))
        label = record["label"] if record else str(household)
        people = [
            _person_from_row(row)
            for row in self._fetchall(
                """SELECT * FROM person WHERE household_id = %s
                     AND identity_tombstone_for IS NULL ORDER BY person_id""",
                (household,),
            )
        ]
        # Phase 8.6: a forged ``copresence`` row is excluded here as well as at write
        # time, so the layered gate holds even against a direct INSERT into the flat
        # projection (spec §5). ``graph_copresence_gates_open()`` is the database's own
        # answer, the same one the write-path trigger consults.
        edges = self._fetchall(
            """SELECT * FROM graph_edge
                WHERE household_id = %s
                  AND (kind <> 'copresence' OR graph_copresence_gates_open())
                ORDER BY normalized_weight DESC, kind, member_id""",
            (household,),
        )
        graph = GraphSummary(
            strongest_tie=_tie_from_row(edges[0]) if edges else None,
            tie_count=len(edges),
        )
        entry_row = self._fetchone(
            "SELECT * FROM candidate_queue WHERE household_id = %s ORDER BY queue_seq DESC LIMIT 1",
            (household,),
        )
        entry = (
            None
            if entry_row is None
            else EntryContext(
                kind=entry_row["entry"],
                strength=entry_row["entry_strength"],
                surfaced_by=entry_row["surfaced_by"],
                fired_at=entry_row["fired_at"],
                triggering_profile_id=(
                    ProfileId(entry_row["triggering_profile_id"])
                    if entry_row.get("triggering_profile_id")
                    else None
                ),
                territorial_ceiling_armed=entry_row["entry"] == EntryKind.territorial.value,
                crossed_into_behavioral=entry_row["entry"]
                not in {
                    EntryKind.territorial.value,
                    EntryKind.manual_seed.value,
                },
            )
        )
        self._audit_read("read", "household", household)
        facts = self.facts_for(household, as_of)
        seed_attributes = project_seed_identity_attributes(people, facts)
        if record is not None and record.get("municipality"):
            seed_attributes["municipality"] = record["municipality"]
        return HouseholdSnapshot(
            household_id=household,
            label=label,
            as_of=as_of,
            people=people,
            slots=self.slots_for(household),
            facts=facts,
            graph=graph,
            entry=entry,
            research=self.research_flags(household),
            attributes=seed_attributes,
        )

    @property
    def audit(self) -> list[AuditRow]:
        return [
            AuditRow(
                audit_id=AuditId(str(row["audit_id"])),
                actor=row["actor"],
                action=row["action"],
                object_kind=row["object_kind"],
                object_id=row["object_id"],
                at=row["at"],
            )
            for row in self._fetchall("SELECT * FROM audit ORDER BY audit_id")
        ]

    def audit_for(self, object_kind: str, object_id: str) -> list[AuditRow]:
        return [
            AuditRow(
                audit_id=AuditId(str(row["audit_id"])),
                actor=row["actor"],
                action=row["action"],
                object_kind=row["object_kind"],
                object_id=row["object_id"],
                at=row["at"],
            )
            for row in self._fetchall(
                "SELECT * FROM audit WHERE object_kind = %s AND object_id = %s ORDER BY audit_id",
                (object_kind, object_id),
            )
        ]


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
        closed_at=row.get("closed_at"),
        closed_by=row.get("closed_by"),
        resolution_reason=row.get("resolution_reason"),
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
        reason=row.get("reason"),
    )


def _tie_from_row(row: dict[str, Any]) -> TieSummary:
    return TieSummary(
        member_id=PersonId(row["member_id"]),
        kind=row["kind"],
        normalized_weight=row["normalized_weight"],
        evidence=TieEvidence(**row["evidence"]),
        evidence_phrase=row.get("evidence_phrase"),
        edge_id=row.get("edge_id"),
    )


__all__ = [
    "DOCUMENTED_DIVERGENCES",
    "DSN_ENV_VAR",
    "MIGRATE_DSN_ENV_VAR",
    "NOT_IN_MVP_SURFACES",
    "PostgresStore",
    "resolve_dsn",
    "resolve_migrate_dsn",
]
