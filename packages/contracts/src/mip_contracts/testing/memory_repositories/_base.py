# ruff: noqa: F401, F403, F405, F811
"""``InMemoryStore`` — a conformance-locked mirror of the Postgres store.

Every invariant exists twice in the real system: as a DB constraint/trigger and as a typed
pre-check in the write API (Architecture E.3). This fake implements the *pre-check* half so
that every other agent can unit-test real invariant behaviour without Postgres, and so the
Postgres implementation arriving at step 1 can be held to the identical suite
(:func:`mip_contracts.testing.conformance.check_store_invariants`).

Deliberate step-0 reading, flagged rather than hidden: ``SlotResolver.resolve`` treats
"already resolved to a different state" as a :class:`MonotonicSlotViolation`. Tech §2 says
transitions are monotone *per run*; without a run handle in the protocol signature, the
strictest safe reading is used here. If step 1 needs re-resolution across runs, that is a
store-side refinement plus a suite addition, not a contract change.
"""

from __future__ import annotations

import itertools
import logging
import re
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import BaseModel

from mip_contracts.activation import (
    ActivationGateEvidence,
    ActivationTransition,
    CapabilityKey,
    RequirementPredicateResult,
    SourceUseTerms,
)
from mip_contracts.assessment import HouseholdAssessment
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
)
from mip_contracts.entity_resolution import PersistedRouteEvidence
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import (
    CallSite,
    DateStatus,
    EntryKind,
    EvaluationJobState,
    EvaluationRunState,
    FastlaneProcessingState,
    IdentitySourceKind,
    IdentityStatus,
    RenderKind,
    RenderStatus,
    ResolvedBy,
    ReviewState,
    SlotState,
)
from mip_contracts.errors import (
    AppearanceImmutable,
    CacheKeyConflict,
    IllegalRenderTransition,
    MonotonicSlotViolation,
    ResearchAbsentForbidden,
    SlotNotApplicable,
    SourceRecordImmutable,
    SupersessionRequired,
)
from mip_contracts.evaluation import (
    JOB_TERMINAL_STATES,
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
    classify_comparison_runs,
    current_feedback,
    history_after_cursor,
    history_cursor_operator,
    history_order_direction,
    is_terminal_evaluation_state,
    order_history_rows,
    project_evaluation_run_summary,
    project_quality_feedback,
)
from mip_contracts.first_party import OriginClass
from mip_contracts.identity import IdentityHold, MergeDecision, SourceRecordRef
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
    Money,
    PersonId,
    ProviderCallId,
    RenderId,
    RunId,
    SeedRevisionId,
)
from mip_contracts.ingest import DateRange, TerritorialDeedRecord
from mip_contracts.outcomes import (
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
from mip_contracts.research import PersistedRejectReason, ResearchRunRecord
from mip_contracts.retention import (
    RetentionCandidates,
    RetentionReport,
    VaultRetentionReference,
)
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.store import (
    ALERT_CODE_GATE_ACTOR,
    ALERT_CODE_GATE_KIND,
    ALERT_CODE_GATE_VERSION,
    RENDER_TRANSITIONS,
)
from mip_contracts.watch import (
    AnchorIndexRow,
    FastlaneHealthRecord,
    FastlaneProcessingClaim,
    FeedCertificationPack,
    FeedQualityReport,
    FeedRevisionConflict,
    FeedRevisionFork,
    FeedRevisionMissingParent,
    FeedTimingSample,
    IndexStamp,
    Match,
    RawHit,
    RecordedFeedObservation,
    SmtpDrillAttempt,
    SmtpDrillResult,
    WatchEvent,
    WatchOperatorItem,
)


def _transaction_copy(value: Any) -> Any:
    """Copy frozen Pydantic rows without pickling their nested mapping proxies."""
    if isinstance(value, BaseModel):
        return value.__class__.model_validate_json(value.model_dump_json())
    if type(value) is dict:
        return {_transaction_copy(key): _transaction_copy(item) for key, item in value.items()}
    if type(value) is list:
        return [_transaction_copy(item) for item in value]
    if type(value) is tuple:
        return tuple(_transaction_copy(item) for item in value)
    return deepcopy(value)


#: Sort floor for runs carrying no timestamps at all.
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _entity_identity(value: str) -> str:
    return " ".join(value.casefold().split())


def _municipality_identity(value: str) -> str:
    """Mirror ingest's punctuation-insensitive municipality proposal key."""
    return " ".join(re.sub(r"[^\w\s]", " ", value).casefold().split())


def _require_fastlane_actor(actor: str) -> None:
    if actor != "fastlane":
        raise ValueError("only fastlane may write fastlane health")


def _tie_from_edge(edge: GraphEdge):
    from mip_contracts.domain import TieSummary

    return TieSummary(
        member_id=edge.member_id,
        kind=edge.kind,
        normalized_weight=edge.normalized_weight,
        evidence=edge.evidence,
        evidence_phrase=edge.evidence_phrase,
        edge_id=edge.edge_id,
    )


class _InMemoryBase:
    """State ownership and private helpers retained below the public facade."""

    def __init__(self, *, inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY) -> None:
        self.inventory = inventory
        self.households: dict[HouseholdId, Household] = {}
        self.people: dict[PersonId, Person] = {}
        self.facts: dict[FactId, Fact] = {}
        self.slots: dict[tuple[HouseholdId, str], Slot] = {}
        self.queue: list[CandidateQueueRow] = []
        self.research_runs: dict[RunId, ResearchRunRecord] = {}
        self.enrich_cache: dict[tuple[HouseholdId, str, str], EnrichCacheRow] = {}
        self.territorial_deeds: dict[DeedId, TerritorialDeedRecord] = {}
        self.vault_tombstones: dict[str, datetime] = {}
        self.vault_retention_tombstone_paths: set[str] = set()
        self.retention_runs: list[RetentionReport] = []
        self.route_evidence: dict[tuple[str, str, str, str, str], PersistedRouteEvidence] = {}
        self.renders: dict[RenderId, tuple[RenderDoc, RenderStatus]] = {}
        self.render_gate_proofs: dict[RenderId, RenderGateProof] = {}
        self.delivery_claims: dict[str, DeliveryClaim] = {}
        self.render_rejections: dict[RenderId, tuple[list[str], datetime]] = {}
        self.appearances: list[tuple[HouseholdId, RenderId, datetime]] = []
        self.outcome_events: list[OutcomeEvent] = []
        self.outreach_log: list[OutreachLogEntry] = []
        self.dials: dict[str, DialValue] = {}
        self.events: list[WatchEvent] = []
        self.raw_hits: dict[str, RawHit] = {}
        self.fastlane_claims: dict[str, FastlaneProcessingClaim] = {}
        self._fastlane_health = FastlaneHealthRecord()
        self.health_events: list[dict[str, str | datetime]] = []
        self.matches: dict[str, Match] = {}
        self.edges: list[GraphEdge] = []
        self.scores: list[ScoreRow] = []
        self.anchor_index: list[AnchorIndexRow] = []
        self.index_stamp: IndexStamp | None = None
        self.feed_certification_rows: list[FeedCertificationPack] = []
        self.recorded_feed_revision_rows: dict[tuple[str, str, str], RecordedFeedObservation] = {}
        self.recorded_feed_observation_rows: list[RecordedFeedObservation] = []
        self.feed_timing_sample_rows: list[FeedTimingSample] = []
        self.feed_quality_report_rows: list[FeedQualityReport] = []
        self.smtp_drill_attempt_rows: dict[str, SmtpDrillAttempt] = {}
        self.smtp_drill_attempt_by_request_key: dict[str, str] = {}
        self.smtp_drill_result_rows: dict[str, SmtpDrillResult] = {}
        self._smtp_drill_locks: dict[str, RLock] = {}
        self._smtp_drill_locks_guard = RLock()
        self._bootstrap_batch_locks: dict[str, RLock] = {}
        self._bootstrap_batch_locks_guard = RLock()
        self._smtp_drill_active_claims: dict[str, str] = {}
        self.audit: list[AuditRow] = []
        self.entry_context: dict[HouseholdId, EntryContext] = {}
        self.research_flags: dict[HouseholdId, ResearchFlags] = {}
        self.source_refs: dict[
            tuple[IdentitySourceKind, str], tuple[PersonId, SourceRecordRef]
        ] = {}
        self.identity_holds: dict[str, IdentityHold] = {}
        self.merge_decisions: list[MergeDecision] = []
        self.evaluation_subjects: dict[EvaluationSubjectId, EvaluationSubject] = {}
        self.seed_revisions: dict[SeedRevisionId, SeedRevision] = {}
        self.evaluation_experiments: dict[ExperimentId, EvaluationExperiment] = {}
        self.evaluation_runs: dict[EvaluationRunId, EvaluationRun] = {}
        self.evaluation_jobs: dict[EvaluationJobId, EvaluationJob] = {}
        self.evaluation_job_events: list[EvaluationJobEvent] = []
        self.evaluation_stages: list[EvaluationStageEvent] = []
        self.provider_call_attempts: list[ProviderCallAttempt] = []
        self.evaluation_artifacts: list[ArtifactLineage] = []
        self.evaluation_comparisons: dict[EvaluationComparisonId, EvaluationComparison] = {}
        self.evaluation_feedback: dict[FeedbackId, FeedbackRecord] = {}
        self.evaluation_corrections: list[EvaluationCorrectionLink] = []
        self.evaluation_correction_intents: dict[str, EvaluationCorrectionIntent] = {}
        self.evaluation_quality_metrics: list[QualityMetric] = []
        self.evaluation_quality_cohorts: dict[EvaluationCohortId, EvaluationQualityCohort] = {}
        self.evaluation_quality_members: set[tuple[EvaluationCohortId, EvaluationRunId]] = set()
        self.evaluation_golden_cases: dict[GoldenCaseId, EvaluationGoldenCaseLink] = {}
        self._ids = itertools.count(1)
        self._evaluation_sequence = 0
        self.activation_gate_rows: list[ActivationGateEvidence] = []
        self.activation_transition_rows: list[ActivationTransition] = []
        self.activation_requirement_rows: list[tuple[str, str, RequirementPredicateResult]] = []
        self.activation_source_use_terms_rows: list[tuple[str, str, SourceUseTerms]] = []
        self._activation_event_sequence = 0
        self._activation_locks: dict[CapabilityKey, RLock] = {}
        self._activation_locks_guard = RLock()
        self._activation_operation_owners: dict[CapabilityKey, tuple[int, int]] = {}
        self._request_actor: ContextVar[str | None] = ContextVar(
            f"memory_store_actor_{id(self)}", default=None
        )

    def _next(self, prefix: str) -> str:
        return f"{prefix}-{next(self._ids):06d}"

    def _record_audit(self, actor: str, action: str, kind: str, object_id: str) -> None:
        self.audit.append(
            AuditRow(
                audit_id=AuditId(self._next("audit")),
                actor=self._request_actor.get() or actor,
                action=action,
                object_kind=kind,
                object_id=object_id,
                at=_now(),
            )
        )

    def _next_evaluation_sequence(self) -> int:
        self._evaluation_sequence += 1
        return self._evaluation_sequence

    def _request_key(self, fingerprint: str, request_hash: str | None) -> tuple[str, str] | None:
        return (fingerprint, request_hash) if request_hash is not None else None

    def _live_facts_for(self, fact: NewFact) -> list[Fact]:
        return [
            existing
            for existing in self.facts.values()
            if existing.valid_to is None
            and existing.category == fact.category
            and existing.household_id == fact.household_id
            and existing.person_id == fact.person_id
        ]

    @contextmanager
    def request_context(self, actor: str):
        token = self._request_actor.set(actor)
        try:
            yield self
        finally:
            self._request_actor.reset(token)

    @contextmanager
    def identity_transaction(self):
        """Atomically apply one ingest identity-resolution decision in the test store.

        This is deliberately not named ``transaction``: research's optional transaction
        capability belongs to its own persistence boundary, and existing test doubles use
        that public name to distinguish a real database unit of work from this fake.
        """
        before = (
            deepcopy(self.households),
            deepcopy(self.people),
            deepcopy(self.slots),
            deepcopy(self.audit),
            deepcopy(self.source_refs),
            deepcopy(self.identity_holds),
            deepcopy(self.merge_decisions),
        )
        try:
            yield self
        except BaseException:
            (
                self.households,
                self.people,
                self.slots,
                self.audit,
                self.source_refs,
                self.identity_holds,
                self.merge_decisions,
            ) = before
            raise

    @contextmanager
    def transaction(self):
        """Provide the same rollback-capable unit-of-work shape as Postgres."""
        request_actor = self._request_actor
        before = {
            name: _transaction_copy(value)
            for name, value in self.__dict__.items()
            if name
            not in {
                "_request_actor",
                "_activation_locks",
                "_activation_locks_guard",
                "_source_chassis_lock",
                "_note_lock",
                "_activation_operation_owners",
                "_first_party_lock",
                "_backtest_lock",
                "_learning_lock",
                "_operational_lock",
                "_smtp_drill_locks",
                "_smtp_drill_locks_guard",
                "_smtp_drill_active_claims",
                "_bootstrap_batch_locks",
                "_bootstrap_batch_locks_guard",
                # Phase 8.6: the rebuild lock and its owner are process state, not store
                # state. A rollback must leave a held lease held, not deep-copy an RLock.
                "_graph_lock",
                "_graph_lease_owner",
                "_affiliation_lock",
                "_affiliation_lease_owner",
                "_retention_lock",
            }
        }
        source_chassis_lock = getattr(self, "_source_chassis_lock", None)
        note_lock = getattr(self, "_note_lock", None)
        first_party_lock = getattr(self, "_first_party_lock", None)
        backtest_lock = getattr(self, "_backtest_lock", None)
        learning_lock = getattr(self, "_learning_lock", None)
        operational_lock = getattr(self, "_operational_lock", None)
        graph_lock = getattr(self, "_graph_lock", None)
        graph_lease_owner = getattr(self, "_graph_lease_owner", None)
        affiliation_lock = getattr(self, "_affiliation_lock", None)
        affiliation_lease_owner = getattr(self, "_affiliation_lease_owner", None)
        retention_lock = getattr(self, "_retention_lock", None)
        try:
            yield self
        except BaseException:
            activation_locks = self._activation_locks
            activation_locks_guard = self._activation_locks_guard
            activation_operation_owners = self._activation_operation_owners
            smtp_drill_locks = self._smtp_drill_locks
            smtp_drill_locks_guard = self._smtp_drill_locks_guard
            smtp_drill_active_claims = self._smtp_drill_active_claims
            self.__dict__.clear()
            self.__dict__.update(before)
            self._request_actor = request_actor
            self._activation_locks = activation_locks
            self._activation_locks_guard = activation_locks_guard
            if source_chassis_lock is not None:
                self._source_chassis_lock = source_chassis_lock
            if note_lock is not None:
                self._note_lock = note_lock
            self._activation_operation_owners = activation_operation_owners
            if first_party_lock is not None:
                self._first_party_lock = first_party_lock
            if backtest_lock is not None:
                self._backtest_lock = backtest_lock
            if learning_lock is not None:
                self._learning_lock = learning_lock
            if operational_lock is not None:
                self._operational_lock = operational_lock
            self._smtp_drill_locks = smtp_drill_locks
            self._smtp_drill_locks_guard = smtp_drill_locks_guard
            self._smtp_drill_active_claims = smtp_drill_active_claims
            if graph_lock is not None:
                self._graph_lock = graph_lock
                self._graph_lease_owner = graph_lease_owner
            if affiliation_lock is not None:
                self._affiliation_lock = affiliation_lock
                self._affiliation_lease_owner = affiliation_lease_owner
            if retention_lock is not None:
                self._retention_lock = retention_lock
            raise


__all__ = tuple(name for name in globals() if not name.startswith("__"))

# Keep the runtime namespace-derived export, while giving mypy the explicit names needed by
# the repository mixins' existing wildcard imports.  This block is erased at runtime.
if TYPE_CHECKING:
    __all__ = (
        "annotations",
        "itertools",
        "logging",
        "re",
        "Iterable",
        "Sequence",
        "contextmanager",
        "ContextVar",
        "deepcopy",
        "UTC",
        "datetime",
        "timedelta",
        "Path",
        "Any",
        "uuid4",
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
        "PersistedRouteEvidence",
        "CandidateEvent",
        "CallSite",
        "DateStatus",
        "EntryKind",
        "EvaluationJobState",
        "EvaluationRunState",
        "FastlaneProcessingState",
        "IdentitySourceKind",
        "IdentityStatus",
        "RenderKind",
        "RenderStatus",
        "ResolvedBy",
        "ReviewState",
        "SlotState",
        "AppearanceImmutable",
        "CacheKeyConflict",
        "IllegalRenderTransition",
        "MonotonicSlotViolation",
        "ResearchAbsentForbidden",
        "SlotNotApplicable",
        "SourceRecordImmutable",
        "SupersessionRequired",
        "JOB_TERMINAL_STATES",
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
        "classify_comparison_runs",
        "current_feedback",
        "history_after_cursor",
        "history_cursor_operator",
        "history_order_direction",
        "is_terminal_evaluation_state",
        "order_history_rows",
        "project_evaluation_run_summary",
        "project_quality_feedback",
        "IdentityHold",
        "MergeDecision",
        "SourceRecordRef",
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
        "Money",
        "PersonId",
        "ProviderCallId",
        "RenderId",
        "RunId",
        "SeedRevisionId",
        "DateRange",
        "TerritorialDeedRecord",
        "Correction",
        "OutcomeEvent",
        "OutreachLogEntry",
        "RejectionRecord",
        "DeliveryClaim",
        "DeliveryManifest",
        "DeliveryReceipt",
        "RenderDoc",
        "RenderGateProof",
        "RenderPeriod",
        "PersistedRejectReason",
        "ResearchRunRecord",
        "RetentionCandidates",
        "RetentionReport",
        "VaultRetentionReference",
        "DEFAULT_SLOT_INVENTORY",
        "SlotSpec",
        "ALERT_CODE_GATE_ACTOR",
        "ALERT_CODE_GATE_KIND",
        "ALERT_CODE_GATE_VERSION",
        "RENDER_TRANSITIONS",
        "AnchorIndexRow",
        "FastlaneHealthRecord",
        "FastlaneProcessingClaim",
        "IndexStamp",
        "Match",
        "RawHit",
        "WatchEvent",
        "WatchOperatorItem",
        "_EPOCH",
        "logger",
        "_entity_identity",
        "_municipality_identity",
        "_require_fastlane_actor",
        "_tie_from_edge",
        "_InMemoryBase",
    )
