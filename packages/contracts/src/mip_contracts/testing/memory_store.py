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
from typing import Any
from uuid import uuid4

from mip_contracts.assessment import HouseholdAssessment
from mip_contracts.confidence import undated_confidence_cap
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
    MergeDecisionMethod,
    RenderKind,
    RenderStatus,
    ResolvedBy,
    ReviewState,
    SlotState,
    TieKind,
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
    history_after_cursor,
    order_history_rows,
    project_evaluation_run_summary,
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
    Money,
    PersonId,
    ProviderCallId,
    RenderId,
    RunId,
    SeedRevisionId,
)
from mip_contracts.ingest import DateRange, TerritorialDeedRecord
from mip_contracts.outcomes import Correction, OutcomeEvent, OutreachLogEntry, RejectionRecord
from mip_contracts.person_profile import SlotRef, plan_merge_profile_move, plan_split_profile_move
from mip_contracts.render import (
    DeliveryClaim,
    DeliveryManifest,
    DeliveryReceipt,
    RenderDoc,
    RenderGateProof,
    RenderPeriod,
)
from mip_contracts.render_integrity import validate_review_record, validate_review_transition
from mip_contracts.render_review import ReviewVerdictRecord
from mip_contracts.research import PersistedRejectReason, ResearchRunRecord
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
    FeedCertificationPack,
    FeedQualityReport,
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

from .memory_repositories._base import *  # noqa: F401,F403
from .memory_repositories.activation import ActivationRepo
from .memory_repositories.adoption import AdoptionRepo
from .memory_repositories.affiliation import AffiliationRepo
from .memory_repositories.backtest import BacktestRepo
from .memory_repositories.evaluation import EvaluationRepo
from .memory_repositories.evidence import EvidenceRepo
from .memory_repositories.facts import FactsRepo
from .memory_repositories.features import FeaturesRepo
from .memory_repositories.first_party import FirstPartyRepo
from .memory_repositories.graph import GraphCoreRepo
from .memory_repositories.identity import IdentityRepo
from .memory_repositories.identity_linking import IdentityLinkingRepo
from .memory_repositories.learning import LearningRepo
from .memory_repositories.learning87 import ExplorationLearningRepo
from .memory_repositories.monitor import MonitorRepo
from .memory_repositories.notes import NotesRepo
from .memory_repositories.operational import OperationalRepo
from .memory_repositories.outcomes import OutcomesRepo
from .memory_repositories.profiles import ProfilesRepo
from .memory_repositories.queue import QueueRepo
from .memory_repositories.relationships import ResearchRelationshipRepo
from .memory_repositories.remaps import RemapsRepo
from .memory_repositories.renders import RendersRepo
from .memory_repositories.research import ResearchRepo
from .memory_repositories.retrieval_promotion import RetrievalPromotionRepo
from .memory_repositories.source_chassis import SourceChassisRepo
from .memory_repositories.watch import WatchRepo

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


class _LegacyInMemoryStore:
    """An in-memory implementation of every ``store`` write API and read model."""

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
        self.render_review_verdicts: dict[RenderId, ReviewVerdictRecord] = {}
        self.render_review_history: dict[RenderId, list[ReviewVerdictRecord]] = {}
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
        # Keep the write-time stamp explicitly: ``assessment.as_of`` is the durable
        # ``computed_at`` when supplied, otherwise the database defaults it at insert.
        # Re-evaluating ``_now()`` while reading would make the memory implementation's
        # latest-row ordering depend on read timing rather than append order.
        self.assessments: list[tuple[int, datetime, HouseholdAssessment]] = []
        self._assessment_sequence = 0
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
        # Plaintext send claims are ephemeral capabilities scoped to the active lock.
        self._smtp_drill_active_claims: dict[str, str] = {}
        self.audit: list[AuditRow] = []
        self.entry_context: dict[HouseholdId, EntryContext] = {}
        self.research_flags: dict[HouseholdId, ResearchFlags] = {}
        self.source_refs: dict[
            tuple[IdentitySourceKind, str], tuple[PersonId, SourceRecordRef]
        ] = {}
        # Phase 7.5 overlays: first-observation rows and facts remain immutable while their
        # effective attachment can be repaired with a durable, auditable append.
        self.source_assignments: list[tuple[IdentitySourceKind, str, PersonId]] = []
        self.fact_source_refs: dict[FactId, set[tuple[IdentitySourceKind, str]]] = {}
        self.fact_assignments: dict[FactId, tuple[PersonId | None, HouseholdId | None]] = {}
        self.slot_assignments: dict[tuple[HouseholdId, str], Slot] = {}
        self.profile_slot_assignments: dict[SlotRef, Slot] = {}
        # Keep every confirmed research subject. The production table is append-only, so
        # retaining just a latest value here could mask an earlier contradictory identity.
        self.research_identity_subjects: dict[PersonId, set[str]] = {}
        self.identity_tombstones: dict[PersonId, PersonId] = {}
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

    def close(self) -> None:
        """Mirror the production store lifetime boundary; memory owns no external resource."""

    # -- helpers ------------------------------------------------------------------------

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

    def record_health_event(
        self,
        *,
        component: str,
        event_type: str,
        source: str,
        error_type: str,
        at: datetime,
    ) -> None:
        """Keep only stable identifiers and the exception class; never the exception text."""
        self.health_events.append(
            {
                "component": component,
                "event_type": event_type,
                "source": source,
                "error_type": error_type,
                "at": at,
            }
        )
        self._record_audit(component, f"{event_type}:{error_type}", f"{component}_health", source)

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

        The rollback set is hand-listed, so **any collection a repair writes belongs in both
        tuples below**.  Slice 2 left ``profile_supersessions`` out of them, which was safe
        only while no repair wrote one: the moment slice 3 appended a supersession *inside*
        this transaction, a rollback here would have left the row behind while Postgres
        discarded it — one root cause, two faces, which is the #298 shape exactly (Postgres
        raised, the fake silently succeeded).  Slice 3 therefore adds the whole profile
        surface it touches: the lineage map, the profile rows and their person index, the
        person-scoped slots ``person_profile_seed_slots()`` materializes, and the projection
        receipts a repair appends for both affected households.
        """
        self._profile_state()
        before = (
            deepcopy(self.households),
            deepcopy(self.people),
            deepcopy(self.facts),
            deepcopy(self.slots),
            deepcopy(self.audit),
            deepcopy(self.source_refs),
            deepcopy(self.source_assignments),
            deepcopy(self.fact_source_refs),
            deepcopy(self.fact_assignments),
            deepcopy(self.slot_assignments),
            deepcopy(self.profile_slot_assignments),
            deepcopy(self.research_identity_subjects),
            deepcopy(self.identity_tombstones),
            deepcopy(self.identity_holds),
            deepcopy(self.merge_decisions),
            deepcopy(self.profile_supersessions),
            deepcopy(self.person_profiles),
            deepcopy(self._profile_by_person),
            deepcopy(self.profile_slots),
            deepcopy(self._household_projection_receipts),
            deepcopy(self.profile_research_anchors),
        )
        try:
            yield self
        except BaseException:
            (
                self.households,
                self.people,
                self.facts,
                self.slots,
                self.audit,
                self.source_refs,
                self.source_assignments,
                self.fact_source_refs,
                self.fact_assignments,
                self.slot_assignments,
                self.profile_slot_assignments,
                self.research_identity_subjects,
                self.identity_tombstones,
                self.identity_holds,
                self.merge_decisions,
                self.profile_supersessions,
                self.person_profiles,
                self._profile_by_person,
                self.profile_slots,
                self._household_projection_receipts,
                self.profile_research_anchors,
            ) = before
            raise

    # -- Phase 6 workbench mirror ------------------------------------------------------

    def create_subject(self, subject: EvaluationSubject) -> EvaluationSubjectId:
        if subject.subject_id in self.evaluation_subjects:
            raise ValueError("evaluation subject already exists")
        self.evaluation_subjects[subject.subject_id] = subject
        return subject.subject_id

    def append_seed_revision(self, revision: SeedRevision) -> SeedRevisionId:
        if revision.research_seed_json != canonical_research_seed_json(revision.research_seed):
            raise ValueError("research_seed_json must match canonical research seed")
        if revision.content_hash != seed_revision_content_hash(
            identity=revision.identity,
            assertions=revision.assertions,
            research_seed=revision.research_seed,
            candidate_effect_id=revision.candidate_effect_id,
        ):
            raise ValueError("seed revision content hash does not match canonical content")
        if revision.subject_id not in self.evaluation_subjects:
            raise ValueError("evaluation seed revision needs a subject")
        prior = [
            item.version
            for item in self.seed_revisions.values()
            if item.subject_id == revision.subject_id
        ]
        if revision.version != (max(prior, default=0) + 1):
            raise ValueError("seed revision version must append exactly one")
        if revision.version > 1:
            predecessor = next(
                item
                for item in self.seed_revisions.values()
                if item.subject_id == revision.subject_id and item.version == revision.version - 1
            )
            if revision.supersedes_seed_revision_id != predecessor.revision_id:
                raise ValueError("a revised seed must link to the prior immutable revision")
        if any(
            item.subject_id == revision.subject_id and item.content_hash == revision.content_hash
            for item in self.seed_revisions.values()
        ):
            raise ValueError("seed revision content hash already exists for subject")
        self.seed_revisions[revision.revision_id] = revision
        return revision.revision_id

    def seed_revision(self, revision: SeedRevisionId) -> SeedRevision | None:
        return self.seed_revisions.get(revision)

    def seed_revisions_for_subject(self, subject: EvaluationSubjectId) -> list[SeedRevision]:
        return sorted(
            (item for item in self.seed_revisions.values() if item.subject_id == subject),
            key=lambda item: item.version,
        )

    def next_seed_revision_version(self, subject: EvaluationSubjectId) -> int:
        return (
            max(
                (
                    item.version
                    for item in self.seed_revisions.values()
                    if item.subject_id == subject
                ),
                default=0,
            )
            + 1
        )

    def create_experiment(self, experiment: EvaluationExperiment) -> ExperimentId:
        if experiment.subject_id not in self.evaluation_subjects:
            raise ValueError("evaluation experiment needs a subject")
        self.evaluation_experiments[experiment.experiment_id] = experiment
        return experiment.experiment_id

    def create_evaluation_run(self, run: EvaluationRun) -> EvaluationRunId:
        if run.state.value != "created" or run.seed_revision_id not in self.seed_revisions:
            raise ValueError("a new evaluation run needs an existing seed revision")
        if run.run_id in self.evaluation_runs:
            raise ValueError("evaluation run already exists")
        self.evaluation_runs[run.run_id] = run
        return run.run_id

    def _next_evaluation_sequence(self) -> int:
        self._evaluation_sequence += 1
        return self._evaluation_sequence

    def _request_key(self, fingerprint: str, request_hash: str | None) -> tuple[str, str] | None:
        return (fingerprint, request_hash) if request_hash is not None else None

    def _legacy_queue_evaluation(
        self,
        run: EvaluationRun,
        job: EvaluationJob,
        preflight_fingerprint: str | None = None,
        request_hash: str | None = None,
    ) -> EvaluationRunId:
        """Install a run, job, and first lifecycle event as one in-memory unit of work."""
        fingerprint = preflight_fingerprint or run.preflight_fingerprint
        if fingerprint != run.preflight_fingerprint:
            raise ValueError("queue preflight fingerprint does not match the evaluation run")
        request_hash = request_hash or run.request_hash
        if request_hash is not None and run.request_hash not in {None, request_hash}:
            raise ValueError("queue request hash does not match the evaluation run")
        if request_hash is not None:
            for existing in self.evaluation_runs.values():
                if (
                    existing.preflight_fingerprint == fingerprint
                    and existing.request_hash == request_hash
                ):
                    return existing.run_id
        if (
            run.state is not EvaluationRunState.created
            or job.state is not EvaluationJobState.queued
        ):
            raise ValueError("queue_evaluation requires a created run and queued job")
        if run.seed_revision_id not in self.seed_revisions:
            raise ValueError("a queued evaluation run needs an existing seed revision")
        if job.run_id != run.run_id or run.run_id in self.evaluation_runs:
            raise ValueError("queue_evaluation run identity is already persisted")
        if any(existing.run_id == job.run_id for existing in self.evaluation_jobs.values()):
            raise ValueError("evaluation run already has a job")
        sequence = self._next_evaluation_sequence()
        queued_job = job.model_copy(update={"sequence": sequence})
        queued_run = run.model_copy(update={"request_hash": request_hash})
        event = EvaluationJobEvent(
            event_id=EvaluationJobEventId(str(uuid4())),
            job_id=queued_job.job_id,
            run_id=queued_run.run_id,
            state=EvaluationJobState.queued,
            at=_now(),
        )
        # Build first, install last.  No helper call below can expose a half-installed
        # aggregate to a fault-injection proxy.
        new_runs = dict(self.evaluation_runs)
        new_jobs = dict(self.evaluation_jobs)
        new_events = list(self.evaluation_job_events)
        new_runs[queued_run.run_id] = queued_run.model_copy(
            update={"state": EvaluationRunState.queued}
        )
        new_jobs[queued_job.job_id] = queued_job
        new_events.append(event)
        self.evaluation_runs = new_runs
        self.evaluation_jobs = new_jobs
        self.evaluation_job_events = new_events
        return queued_run.run_id

    def attach_evaluation_sandbox(self, sandbox: EvaluationSandbox) -> None:
        run = self.evaluation_runs[sandbox.run_id]
        if run.sandbox is not None:
            raise ValueError("an evaluation sandbox may be attached exactly once")
        self.evaluation_runs[sandbox.run_id] = run.model_copy(update={"sandbox": sandbox})

    def _legacy_submit_evaluation_job(self, job: EvaluationJob) -> EvaluationJobId:
        run = self.evaluation_runs[job.run_id]
        if run.state.value != "created" or job.state.value != "queued":
            raise ValueError("only a created run can receive a queued job")
        if any(row.run_id == job.run_id for row in self.evaluation_jobs.values()):
            raise ValueError("evaluation run already has a job")
        sequence = self._next_evaluation_sequence()
        queued = job.model_copy(update={"sequence": sequence})
        self.evaluation_jobs[queued.job_id] = queued
        self.evaluation_runs[job.run_id] = run.model_copy(
            update={"state": EvaluationRunState.queued}
        )
        self.record_evaluation_job_event(
            EvaluationJobEvent(
                event_id=EvaluationJobEventId(str(uuid4())),
                job_id=queued.job_id,
                run_id=job.run_id,
                state=EvaluationJobState.queued,
                at=_now(),
            )
        )
        return queued.job_id

    def evaluation_run_for_request(
        self, preflight_fingerprint: str, request_hash: str
    ) -> EvaluationRunId | None:
        return next(
            (
                run.run_id
                for run in self.evaluation_runs.values()
                if run.preflight_fingerprint == preflight_fingerprint
                and run.request_hash == request_hash
            ),
            None,
        )

    def recover_orphaned_evaluation_runs(self) -> tuple[EvaluationRunId, ...]:
        recovered: list[EvaluationRunId] = []
        for run in tuple(self.evaluation_runs.values()):
            if run.state is not EvaluationRunState.created:
                continue
            if any(job.run_id == run.run_id for job in self.evaluation_jobs.values()):
                continue
            self.evaluation_runs[run.run_id] = run.model_copy(
                update={
                    "state": EvaluationRunState.failed,
                    "failure_reason": "orphaned_submission",
                }
            )
            self._record_audit(
                "orchestrator", "recover:orphaned_submission", "evaluation_run", str(run.run_id)
            )
            logger.warning("recovered orphaned evaluation run %s", run.run_id)
            recovered.append(run.run_id)
        return tuple(recovered)

    def _legacy_claim_evaluation_job(
        self, worker_id: str, lease_seconds: int
    ) -> EvaluationJob | None:
        now = _now()
        candidates = sorted(self.evaluation_jobs.values(), key=lambda item: item.sequence)
        job = next((item for item in candidates if item.state.value == "queued"), None)
        if job is None:
            return None
        leased = job.model_copy(
            update={
                "state": EvaluationJobState.leased,
                "lease_owner": worker_id,
                "lease_expires_at": now + timedelta(seconds=lease_seconds),
                "updated_at": now,
            }
        )
        self.evaluation_jobs[job.job_id] = leased
        self.evaluation_runs[job.run_id] = self.evaluation_runs[job.run_id].model_copy(
            update={"state": EvaluationRunState.leased}
        )
        self.record_evaluation_job_event(
            EvaluationJobEvent(
                event_id=EvaluationJobEventId(str(uuid4())),
                job_id=job.job_id,
                run_id=job.run_id,
                state=EvaluationJobState.leased,
                detail={"worker_id": worker_id},
                at=now,
            )
        )
        return leased

    def heartbeat_evaluation_job(
        self, job_id: EvaluationJobId, worker_id: str, lease_seconds: int
    ) -> None:
        job = self.evaluation_jobs[job_id]
        if job.lease_owner != worker_id or job.state.value not in {"leased", "running"}:
            raise ValueError("evaluation job lease is not owned by this worker")
        self.evaluation_jobs[job_id] = job.model_copy(
            update={"lease_expires_at": _now() + timedelta(seconds=lease_seconds)}
        )

    def start_evaluation_job(self, job_id: EvaluationJobId, worker_id: str) -> None:
        job = self.evaluation_jobs[job_id]
        if job.state.value != "leased" or job.lease_owner != worker_id:
            raise ValueError("evaluation job cannot start without its lease")
        running = job.model_copy(update={"state": EvaluationJobState.running, "updated_at": _now()})
        self.evaluation_jobs[job_id] = running
        self.evaluation_runs[job.run_id] = self.evaluation_runs[job.run_id].model_copy(
            update={"state": EvaluationRunState.running}
        )
        self.record_evaluation_job_event(
            EvaluationJobEvent(
                event_id=EvaluationJobEventId(str(uuid4())),
                job_id=job.job_id,
                run_id=job.run_id,
                state=EvaluationJobState.running,
                detail={"worker_id": worker_id},
                at=_now(),
            )
        )

    def finish_evaluation_job(
        self,
        job_id: EvaluationJobId,
        worker_id: str,
        state: str,
        *,
        run_state: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        if EvaluationJobState(state) not in JOB_TERMINAL_STATES:
            raise ValueError("evaluation job terminal state required")
        job = self.evaluation_jobs[job_id]
        if job.lease_owner != worker_id:
            raise ValueError("only owning worker may finish job")
        done = job.model_copy(
            update={
                "state": EvaluationJobState(state),
                "lease_owner": None,
                "lease_expires_at": None,
                "updated_at": _now(),
            }
        )
        self.evaluation_jobs[job_id] = done
        resolved_run_state = EvaluationRunState(run_state or state)
        self.record_evaluation_job_event(
            EvaluationJobEvent(
                event_id=EvaluationJobEventId(str(uuid4())),
                job_id=job.job_id,
                run_id=job.run_id,
                state=EvaluationJobState(state),
                detail=detail or {},
                at=_now(),
            )
        )
        self.evaluation_runs[job.run_id] = self.evaluation_runs[job.run_id].model_copy(
            update={"state": resolved_run_state}
        )

    def request_evaluation_cancel(self, run_id: EvaluationRunId) -> None:
        job = next(row for row in self.evaluation_jobs.values() if row.run_id == run_id)
        if job.state.value == "queued":
            self.evaluation_jobs[job.job_id] = job.model_copy(
                update={"state": EvaluationJobState.cancelled, "cancel_requested_at": _now()}
            )
            self.evaluation_runs[run_id] = self.evaluation_runs[run_id].model_copy(
                update={"state": EvaluationRunState.cancelled}
            )
            self.record_evaluation_job_event(
                EvaluationJobEvent(
                    event_id=EvaluationJobEventId(str(uuid4())),
                    job_id=job.job_id,
                    run_id=run_id,
                    state=EvaluationJobState.cancelled,
                    detail={"cancelled_before_lease": True},
                    at=_now(),
                )
            )
        elif job.state.value in {"leased", "running"}:
            self.evaluation_jobs[job.job_id] = job.model_copy(
                update={"cancel_requested_at": _now()}
            )

    def evaluation_cancel_requested(self, job_id: EvaluationJobId) -> bool:
        return self.evaluation_jobs[job_id].cancel_requested_at is not None

    def record_evaluation_stage(self, event: EvaluationStageEvent) -> EvaluationStageEventId:
        if event.run_id not in self.evaluation_runs:
            raise ValueError("stage needs an evaluation run")
        same_attempt = [
            row
            for row in self.evaluation_stages
            if (row.run_id, row.stage, row.attempt) == (event.run_id, event.stage, event.attempt)
        ]
        if event.state.value == "running" and any(
            row.state.value == "running" for row in same_attempt
        ):
            raise ValueError("a stage attempt has exactly one start event")
        if event.state.value not in {"pending", "running"} and any(
            row.state.value not in {"pending", "running"} for row in same_attempt
        ):
            raise ValueError("a stage attempt has exactly one terminal event")
        self.evaluation_stages.append(event)
        return event.event_id

    def record_evaluation_job_event(self, event: EvaluationJobEvent) -> EvaluationJobEventId:
        if event.job_id not in self.evaluation_jobs or event.run_id not in self.evaluation_runs:
            raise ValueError("job lifecycle event requires its durable job and run")
        if any(row.event_id == event.event_id for row in self.evaluation_job_events):
            raise ValueError("job lifecycle events are immutable appends")
        self.evaluation_job_events.append(event)
        return event.event_id

    def record_provider_call_attempt(self, attempt: ProviderCallAttempt) -> ProviderCallId:
        existing = next(
            (row for row in self.provider_call_attempts if row.call_id == attempt.call_id), None
        )
        if existing is None:
            self.provider_call_attempts.append(attempt)
        elif existing.outcome.value == "intended" and attempt.outcome.value != "intended":
            self.provider_call_attempts[self.provider_call_attempts.index(existing)] = attempt
        else:
            raise ValueError("provider attempts allow only intended to terminal transition")
        return attempt.call_id

    def append_artifact_lineage(self, artifact: ArtifactLineage) -> None:
        self.evaluation_artifacts.append(artifact)

    def create_comparison(self, comparison: EvaluationComparison) -> EvaluationComparisonId:
        if any(run not in self.evaluation_runs for run in comparison.run_ids):
            raise ValueError("comparison must name persisted runs")
        self.evaluation_comparisons[comparison.comparison_id] = comparison
        return comparison.comparison_id

    def compare_runs(
        self, run_ids: tuple[EvaluationRunId, ...], *, varied_dimension: str = "profile"
    ) -> EvaluationComparison:
        if len(run_ids) < 2 or len(set(run_ids)) != len(run_ids):
            raise ValueError("a comparison needs two or more distinct run IDs")
        runs = [self.evaluation_runs.get(run_id) for run_id in run_ids]
        if any(run is None for run in runs):
            raise ValueError("comparison must name persisted runs")
        baseline = runs[0]
        assert baseline is not None
        changed: set[str] = set()
        for candidate in runs[1:]:
            assert candidate is not None
            if candidate.seed_revision_id != baseline.seed_revision_id:
                changed.add("seed_revision")
            if candidate.mode != baseline.mode:
                changed.add("run_mode")
            if candidate.snapshot.cache_generation != baseline.snapshot.cache_generation:
                changed.add("cache_generation")
            if candidate.snapshot.config_hash != baseline.snapshot.config_hash:
                changed.add("configuration")
            if candidate.snapshot.prompt_versions != baseline.snapshot.prompt_versions:
                changed.add("prompt_versions")
            if candidate.snapshot.score_version != baseline.snapshot.score_version:
                changed.add("score_version")
            if candidate.snapshot.code_version != baseline.snapshot.code_version:
                changed.add("code_version")
            if candidate.snapshot.schema_version != baseline.snapshot.schema_version:
                changed.add("schema_version")
            if candidate.snapshot.slot_metadata_version != baseline.snapshot.slot_metadata_version:
                changed.add("slot_metadata_version")
            if (
                candidate.snapshot.price_snapshot != baseline.snapshot.price_snapshot
                or candidate.snapshot.pricing_version != baseline.snapshot.pricing_version
            ):
                changed.add("pricing")
            if candidate.snapshot.cache_policy != baseline.snapshot.cache_policy:
                changed.add("cache_policy")
            if candidate.snapshot.profile != baseline.snapshot.profile:
                changed.add("profile")
            if candidate.snapshot.routes != baseline.snapshot.routes:
                changed.add("resolved_routes")
            if candidate.snapshot.prompt_hashes != baseline.snapshot.prompt_hashes:
                changed.add("prompt_hashes")
            if candidate.snapshot.seed_hash != baseline.snapshot.seed_hash:
                changed.add("seed_hash")
            if (
                candidate.snapshot.reason_registry_version
                != baseline.snapshot.reason_registry_version
            ):
                changed.add("reason_registry_version")
            if (
                candidate.snapshot.mode_truth != baseline.snapshot.mode_truth
                or candidate.snapshot.mode_plan != baseline.snapshot.mode_plan
            ):
                changed.add("optional_stages")
            if (
                candidate.derived_from != baseline.derived_from
                or candidate.snapshot.eligible_reused_artifact_ids
                != baseline.snapshot.eligible_reused_artifact_ids
            ):
                changed.add("reuse_lineage")
        allowed = {
            "profile": {"profile", "configuration", "resolved_routes"},
            "seed": {"seed_revision", "seed_hash"},
            "run_mode": {"run_mode"},
            "cache": {"cache_generation", "cache_policy", "reuse_lineage"},
            "prompts": {"prompt_versions", "prompt_hashes"},
            "configuration": {"configuration"},
            "scoring": {"score_version", "reason_registry_version"},
            "code": {"code_version"},
            "schema": {"schema_version", "slot_metadata_version"},
            "pricing": {"pricing"},
            "panel": {"resolved_routes"},
            "optional_stages": {"optional_stages"},
        }
        if varied_dimension not in allowed:
            raise ValueError("unknown comparison varied dimension")
        comparison = EvaluationComparison(
            comparison_id=EvaluationComparisonId(self._next("comparison")),
            run_ids=run_ids,
            varied_dimension=varied_dimension,
            controlled=bool(changed) and changed <= allowed[varied_dimension],
            changed_dimensions=tuple(sorted(changed)),
            created_at=_now(),
        )
        self.create_comparison(comparison)
        return comparison

    def append_feedback(self, feedback: FeedbackRecord) -> FeedbackId:
        if feedback.feedback_id in self.evaluation_feedback:
            raise ValueError("feedback is append-only")
        if feedback.run_id is not None and feedback.run_id not in self.evaluation_runs:
            raise ValueError("feedback run target does not exist")
        if (
            feedback.comparison_id is not None
            and feedback.comparison_id not in self.evaluation_comparisons
        ):
            raise ValueError("feedback comparison target does not exist")
        if feedback.scope.value == "claim":
            claim = next(
                (
                    claim
                    for research in self.research_runs.values()
                    if research.evaluation_run_id == feedback.run_id
                    for claim in research.claims
                    if str(claim.claim_id) == feedback.claim_id
                ),
                None,
            )
            if claim is None:
                raise ValueError(
                    "feedback claim target does not belong to the named evaluation run"
                )
        if feedback.scope.value == "stage" and not any(
            stage.run_id == feedback.run_id and stage.stage == feedback.stage
            for stage in self.evaluation_stages
        ):
            raise ValueError("feedback stage target does not belong to the named evaluation run")
        if feedback.supersedes is not None:
            prior = self.evaluation_feedback.get(feedback.supersedes)
            if prior is None or (
                prior.scope,
                prior.rubric_version,
                prior.run_id,
                prior.comparison_id,
                prior.claim_id,
                prior.stage,
            ) != (
                feedback.scope,
                feedback.rubric_version,
                feedback.run_id,
                feedback.comparison_id,
                feedback.claim_id,
                feedback.stage,
            ):
                raise ValueError("feedback supersession must retain target, scope, and rubric")
        self.evaluation_feedback[feedback.feedback_id] = feedback
        return feedback.feedback_id

    def link_evaluation_correction(self, link: EvaluationCorrectionLink) -> None:
        if link.run_id not in self.evaluation_runs:
            raise ValueError("correction link needs an evaluation run")
        if not any(
            research.evaluation_run_id == link.run_id
            and any(str(claim.claim_id) == link.claim_id for claim in research.claims)
            for research in self.research_runs.values()
        ):
            raise ValueError("correction claim does not belong to the named evaluation run")
        if link.derived_run_id is not None and link.derived_run_id not in self.evaluation_runs:
            raise ValueError("correction link derived run does not exist")
        if link not in self.evaluation_corrections:
            self.evaluation_corrections.append(link)

    def resolve_correction_target(
        self, run_id: EvaluationRunId, claim_id: str, render_id: RenderId
    ) -> dict[str, Any]:
        source = self.run_detail(run_id)
        if source is None:
            raise ValueError("source evaluation run does not exist")
        claim = next(
            (claim for claim in source.research_claims if str(claim.get("claim_id")) == claim_id),
            None,
        )
        if claim is None:
            raise ValueError(f"claim {claim_id} does not belong to evaluation run {run_id}")
        research = next(
            (
                item
                for item in self.research_runs.values()
                if item.evaluation_run_id == run_id
                and any(str(candidate.claim_id) == claim_id for candidate in item.claims)
            ),
            None,
        )
        render = self.renders.get(render_id)
        if research is None or render is None:
            raise ValueError("correction claim/render ownership chain is incomplete")
        doc, _status = render
        if doc.evaluation_run_id != run_id:
            raise ValueError("correction render does not belong to the named evaluation run")
        if doc.household != research.household_id:
            raise ValueError("correction render and claim belong to different households")
        if claim.get("mapped_slot") is None:
            raise ValueError(f"claim {claim_id} is not mapped to a slot")
        slot = self.slots.get((research.household_id, str(claim["mapped_slot"])))
        if slot is None:
            raise ValueError("correction target slot does not belong to the claim household")
        return {
            "claim": claim,
            "household_id": research.household_id,
            "target_slot": str(claim["mapped_slot"]),
            "old_value": slot.model_dump(mode="json"),
        }

    def record_correction_intent(self, intent: EvaluationCorrectionIntent) -> str:
        if intent.intent_id in self.evaluation_correction_intents:
            existing = self.evaluation_correction_intents[intent.intent_id]
            if existing != intent:
                raise ValueError("correction intent ID is already bound to another correction")
            return intent.intent_id
        self.resolve_correction_target(intent.run_id, intent.claim_id, intent.render_id)
        if intent.derived_run_id is not None and intent.derived_run_id not in self.evaluation_runs:
            raise ValueError("correction intent names an unknown derived run")
        self.evaluation_correction_intents[intent.intent_id] = intent
        return intent.intent_id

    def correction_intent(self, intent_id: str) -> EvaluationCorrectionIntent | None:
        return self.evaluation_correction_intents.get(intent_id)

    def update_correction_intent(
        self,
        intent_id: str,
        *,
        state: str,
        correction_ref: str | None = None,
        derived_run_id: EvaluationRunId | None = None,
        reason: str | None = None,
    ) -> EvaluationCorrectionIntent:
        current = self.evaluation_correction_intents.get(intent_id)
        if current is None:
            raise ValueError("correction intent does not exist")
        updated = current.model_copy(
            update={
                "state": state,
                "correction_ref": correction_ref or current.correction_ref,
                "derived_run_id": derived_run_id or current.derived_run_id,
                "reason": reason or current.reason,
                "updated_at": _now(),
            }
        )
        self.evaluation_correction_intents[intent_id] = updated
        return updated

    def apply_correction_mutation(self, intent_id: str) -> str:
        intent = self.evaluation_correction_intents.get(intent_id)
        if intent is None:
            raise ValueError("correction intent does not exist")
        if intent.state in {"mutated", "queued", "linked", "completed"}:
            return intent.correction_ref or f"correction-{intent.intent_id}"
        target = self.resolve_correction_target(intent.run_id, intent.claim_id, intent.render_id)
        slot = self.slots[(target["household_id"], target["target_slot"])]
        if slot.state is not SlotState.UNKNOWN or slot.fact_ref is not None:
            self.correct(
                target["household_id"],
                target["target_slot"],
                reason=intent.correction.note or f"correction {intent.intent_id}",
            )
        correction_ref = intent.correction_ref or f"correction-{intent.intent_id}"
        self.update_correction_intent(intent_id, state="mutated", correction_ref=correction_ref)
        return correction_ref

    def correction_intents_needing_recovery(self) -> tuple[EvaluationCorrectionIntent, ...]:
        return tuple(
            intent
            for intent in self.evaluation_correction_intents.values()
            if intent.state not in {"completed", "abandoned"}
        )

    def run_detail(self, run: EvaluationRunId) -> EvaluationRunDetail | None:
        item = self.evaluation_runs.get(run)
        if item is None:
            return None
        job = next((row for row in self.evaluation_jobs.values() if row.run_id == run), None)
        job_events = tuple(row for row in self.evaluation_job_events if row.run_id == run)
        stages = tuple(row for row in self.evaluation_stages if row.run_id == run)
        calls = tuple(row for row in self.provider_call_attempts if row.run_id == run)
        artifacts = tuple(row for row in self.evaluation_artifacts if row.run_id == run)
        research_run_ids = tuple(
            row.run_id for row in self.research_runs.values() if row.evaluation_run_id == run
        )
        scores = tuple(row for row in self.scores if row.evaluation_run_id == run)
        render_ids = tuple(
            RenderId(artifact.artifact_id)
            for artifact in artifacts
            if artifact.kind.value == "dossier"
        )
        actual = sum(
            (
                row.cost
                for row in calls
                if row.outcome.value not in {"intended", "provider_outcome_unknown"}
            ),
            0,
        )
        possible = sum(
            (
                max(row.cost, row.possible_cost_high)
                for row in calls
                if row.outcome.value == "provider_outcome_unknown"
            ),
            0,
        )
        inherited = 0
        if item.mode.value in {"reuse", "rerender", "replay"} and item.derived_from:
            source = self.run_detail(item.derived_from)
            if source is not None:
                inherited = source.actual_cost + source.inherited_cost
        return EvaluationRunDetail(
            run=item,
            job=job,
            actual_cost=actual,
            inherited_cost=inherited,
            possible_cost=possible,
            actual_models=tuple(dict.fromkeys(row.model for row in calls if row.model is not None)),
            job_events=job_events,
            stages=stages,
            calls=calls,
            artifacts=artifacts,
            research_run_ids=research_run_ids,
            score_count=len(scores),
            render_ids=render_ids,
            research_claims=tuple(
                claim.model_dump(mode="json")
                for research in self.research_runs.values()
                if research.evaluation_run_id == run
                for claim in research.claims
            ),
            slot_values=tuple(
                slot.model_dump(mode="json")
                for slot in self.slots.values()
                if item.sandbox is not None and slot.household_id == item.sandbox.household_id
            ),
            scores=tuple(row.model_dump(mode="json") for row in scores),
            gate_proofs=tuple(
                proof.model_dump(mode="json")
                for render_id, proof in self.render_gate_proofs.items()
                if render_id in {artifact.artifact_id for artifact in artifacts}
            ),
            dossiers=tuple(
                doc.model_dump(mode="json")
                for render_id, (doc, _status) in self.renders.items()
                if render_id in set(render_ids)
            ),
            feedback=tuple(row for row in self.evaluation_feedback.values() if row.run_id == run),
            corrections=tuple(row for row in self.evaluation_corrections if row.run_id == run),
            integrity={
                "job": job is not None,
                "stages": bool(stages),
                "artifacts": bool(artifacts),
            },
        )

    def history(
        self,
        *,
        limit: int = 50,
        cursor: tuple[Any, EvaluationRunId] | None = None,
        filters: EvaluationHistoryFilter | None = None,
    ) -> list[EvaluationRunSummary]:
        def latest_score(run_id: EvaluationRunId):
            matches = [row for row in self.scores if row.evaluation_run_id == run_id]
            return matches[-1] if matches else None

        calls_by_run = {
            run_id: tuple(row for row in self.provider_call_attempts if row.run_id == run_id)
            for run_id in self.evaluation_runs
        }
        jobs_by_run = {job.run_id: job for job in self.evaluation_jobs.values()}
        direct_summaries = {
            run_id: project_evaluation_run_summary(
                run=run,
                job=jobs_by_run.get(run_id),
                calls=calls_by_run[run_id],
            )
            for run_id, run in self.evaluation_runs.items()
        }
        inherited_cache: dict[EvaluationRunId, Money] = {}

        def inherited_cost(
            run_id: EvaluationRunId, visiting: set[EvaluationRunId] | None = None
        ) -> Money:
            if run_id in inherited_cache:
                return inherited_cache[run_id]
            visiting = set() if visiting is None else visiting
            if run_id in visiting:
                raise ValueError("evaluation run lineage contains a cycle")
            run = self.evaluation_runs[run_id]
            if run.mode.value not in {"reuse", "rerender", "replay"} or run.derived_from is None:
                inherited_cache[run_id] = Money(0)
                return Money(0)
            visiting.add(run_id)
            source = run.derived_from
            value = direct_summaries[source].actual_cost + inherited_cost(source, visiting)
            visiting.remove(run_id)
            inherited_cache[run_id] = Money(value)
            return Money(value)

        summary_by_run = {
            run_id: project_evaluation_run_summary(
                run=run,
                job=jobs_by_run.get(run_id),
                calls=calls_by_run[run_id],
                inherited_cost=inherited_cost(run_id),
            )
            for run_id, run in self.evaluation_runs.items()
        }
        duration_by_run = {
            run_id: (
                max(0, int((job.updated_at - job.created_at).total_seconds() * 1000))
                if job.created_at and job.updated_at
                else None
            )
            for run_id, job in jobs_by_run.items()
        }
        render_ids_by_run = {
            run_id: {
                render_id
                for render_id, (document, _status) in self.renders.items()
                if document.evaluation_run_id == run_id
            }
            for run_id in self.evaluation_runs
        }

        def sort_value(run: EvaluationRun):
            score = latest_score(run.run_id)
            field = filters.sort_by if filters else "created_at"
            values = {
                "created_at": run.created_at,
                "duration": duration_by_run.get(run.run_id),
                "known_cost": summary_by_run[run.run_id].actual_cost,
                "possible_cost": summary_by_run[run.run_id].possible_cost,
                "fit": score.fit if score else None,
                "evidence_strength": score.evidence_strength if score else None,
                "capacity": score.capacity_norm if score else None,
                "completeness": score.completeness if score else None,
            }
            return values[field], run.run_id

        descending = not filters or filters.descending
        rows = order_history_rows(
            (
                (value, run_id, run)
                for run in self.evaluation_runs.values()
                for value, run_id in (sort_value(run),)
            ),
            descending=descending,
        )
        result: list[EvaluationRunSummary] = []
        for run in rows:
            revision = self.seed_revisions[run.seed_revision_id]
            if run.archived_at is not None and not (filters and filters.include_archived):
                continue
            if filters and filters.subject_id and revision.subject_id != filters.subject_id:
                continue
            if filters and filters.run_id and run.run_id != filters.run_id:
                continue
            if filters and filters.experiment_id and run.experiment_id != filters.experiment_id:
                continue
            if (
                filters
                and filters.seed_revision_id
                and run.seed_revision_id != filters.seed_revision_id
            ):
                continue
            if filters and filters.state and run.state != filters.state:
                continue
            if filters and filters.mode and run.mode != filters.mode:
                continue
            if filters and filters.profile and run.snapshot.profile != filters.profile:
                continue
            if filters and filters.config_hash and run.snapshot.config_hash != filters.config_hash:
                continue
            if (
                filters
                and filters.code_version
                and run.snapshot.code_version != filters.code_version
            ):
                continue
            if (
                filters
                and filters.score_version
                and run.snapshot.score_version != filters.score_version
            ):
                continue
            if (
                filters
                and filters.cache_generation
                and run.snapshot.cache_generation != filters.cache_generation
            ):
                continue
            if (
                filters
                and filters.prompt_version
                and filters.prompt_version not in run.snapshot.prompt_versions.values()
            ):
                continue
            if (
                filters
                and filters.cache_outcome
                and not any(
                    stage.run_id == run.run_id and stage.cache_outcome == filters.cache_outcome
                    for stage in self.evaluation_stages
                )
            ):
                continue
            if (
                filters
                and filters.reused_source_run_id
                and run.derived_from != filters.reused_source_run_id
            ):
                continue
            if (
                filters
                and filters.created_after
                and (run.created_at or _EPOCH) < filters.created_after
            ):
                continue
            if (
                filters
                and filters.created_before
                and (run.created_at or _EPOCH) > filters.created_before
            ):
                continue
            if filters and filters.actual_model:
                actual = {
                    call.model
                    for call in self.provider_call_attempts
                    if call.run_id == run.run_id
                    and call.outcome.value != "intended"
                    and (filters.actual_task is None or call.task == filters.actual_task)
                }
                if filters.actual_model not in actual:
                    continue
            elif (
                filters
                and filters.actual_task
                and not any(
                    call.run_id == run.run_id
                    and call.task == filters.actual_task
                    and call.outcome.value != "intended"
                    for call in self.provider_call_attempts
                )
            ):
                continue
            value, _ = sort_value(run)
            if not history_after_cursor(value, run.run_id, cursor, descending=descending):
                continue
            summary = summary_by_run[run.run_id]
            duration_ms = duration_by_run.get(run.run_id) or 0
            if (
                filters
                and filters.minimum_duration_ms is not None
                and duration_ms < filters.minimum_duration_ms
            ):
                continue
            if (
                filters
                and filters.maximum_duration_ms is not None
                and duration_ms > filters.maximum_duration_ms
            ):
                continue
            if (
                filters
                and filters.minimum_known_cost is not None
                and summary.actual_cost < filters.minimum_known_cost
            ):
                continue
            if (
                filters
                and filters.maximum_known_cost is not None
                and summary.actual_cost > filters.maximum_known_cost
            ):
                continue
            if (
                filters
                and filters.minimum_possible_cost is not None
                and summary.possible_cost < filters.minimum_possible_cost
            ):
                continue
            if (
                filters
                and filters.maximum_possible_cost is not None
                and summary.possible_cost > filters.maximum_possible_cost
            ):
                continue
            score = latest_score(run.run_id)
            score_filters = (
                ("fit", "fit"),
                ("evidence_strength", "evidence_strength"),
                ("capacity", "capacity_norm"),
                ("completeness", "completeness"),
            )
            rejected = False
            for public, attribute in score_filters:
                low = getattr(filters, f"minimum_{public}") if filters else None
                high = getattr(filters, f"maximum_{public}") if filters else None
                score_value = getattr(score, attribute) if score is not None else None
                if (low is not None and (score_value is None or score_value < low)) or (
                    high is not None and (score_value is None or score_value > high)
                ):
                    rejected = True
            if rejected or (
                filters and filters.tier and (score is None or score.tier.value != filters.tier)
            ):
                continue
            research = [
                row for row in self.research_runs.values() if row.evaluation_run_id == run.run_id
            ]
            if (
                filters
                and filters.identity_outcome
                and not any(
                    row.identity_status.value == filters.identity_outcome for row in research
                )
            ):
                continue
            if (
                filters
                and filters.review_outcome
                and not any(row.review_state.value == filters.review_outcome for row in research)
            ):
                continue
            if filters and filters.gate_outcome:
                render_outcomes = {
                    status.value
                    for render_id, (_doc, status) in self.renders.items()
                    if render_id in render_ids_by_run[run.run_id]
                }
                if (
                    not any(row.review_state.value == filters.gate_outcome for row in research)
                    and filters.gate_outcome not in render_outcomes
                ):
                    continue
            if filters and filters.feedback_label:
                superseded = {
                    row.supersedes for row in self.evaluation_feedback.values() if row.supersedes
                }
                if not any(
                    row.run_id == run.run_id
                    and row.label == filters.feedback_label
                    and row.feedback_id not in superseded
                    for row in self.evaluation_feedback.values()
                ):
                    continue
            if filters and filters.preferred is not None:
                superseded = {
                    row.supersedes for row in self.evaluation_feedback.values() if row.supersedes
                }
                preferred = any(
                    row.scope.value == "comparison"
                    and row.feedback_id not in superseded
                    and row.response.get("preferred_run_id") == run.run_id
                    for row in self.evaluation_feedback.values()
                )
                if preferred != filters.preferred:
                    continue
            result.append(
                project_evaluation_run_summary(
                    run=run,
                    job=summary.job,
                    calls=calls_by_run[run.run_id],
                    inherited_cost=summary.inherited_cost,
                    subject_id=revision.subject_id,
                    subject_label=self.evaluation_subjects[revision.subject_id].display_name,
                )
            )
            if len(result) >= limit:
                break
        return result

    def archive_evaluation_run(self, run_id: EvaluationRunId) -> None:
        run = self.evaluation_runs[run_id]
        if run.state not in TERMINAL_EVALUATION_STATES:
            raise ValueError("only terminal evaluation runs may be archived")
        self.evaluation_runs[run_id] = run.model_copy(
            update={"state": EvaluationRunState.archived, "archived_at": _now()}
        )

    def comparison_detail(
        self, comparison: EvaluationComparisonId
    ) -> EvaluationComparisonDetail | None:
        item = self.evaluation_comparisons.get(comparison)
        if item is None:
            return None
        return EvaluationComparisonDetail(
            comparison=item,
            runs=tuple(
                detail for run_id in item.run_ids if (detail := self.run_detail(run_id)) is not None
            ),
        )

    def create_quality_cohort(
        self,
        cohort: EvaluationQualityCohort,
        members: Sequence[EvaluationQualityCohortMembership | EvaluationRunId] = (),
    ) -> EvaluationCohortId:
        normalized = tuple(
            member
            if isinstance(member, EvaluationQualityCohortMembership)
            else EvaluationQualityCohortMembership(cohort_id=cohort.cohort_id, run_id=member)
            for member in members
        )
        if cohort.cohort_id in self.evaluation_quality_cohorts:
            raise ValueError("quality cohort already exists")
        if any(member.cohort_id != cohort.cohort_id for member in normalized):
            raise ValueError("quality cohort membership names another cohort")
        run_ids = [member.run_id for member in normalized]
        if len(run_ids) != len(set(run_ids)) or any(
            run_id not in self.evaluation_runs for run_id in run_ids
        ):
            raise ValueError("quality cohort membership needs distinct persisted runs")
        new_cohorts = dict(self.evaluation_quality_cohorts)
        new_members = set(self.evaluation_quality_members)
        new_cohorts[cohort.cohort_id] = cohort
        new_members.update((member.cohort_id, member.run_id) for member in normalized)
        self.evaluation_quality_cohorts = new_cohorts
        self.evaluation_quality_members = new_members
        return cohort.cohort_id

    def add_quality_cohort_member(self, member: EvaluationQualityCohortMembership) -> None:
        if (
            member.cohort_id not in self.evaluation_quality_cohorts
            or member.run_id not in self.evaluation_runs
        ):
            raise ValueError("quality cohort membership needs persisted parents")
        self.evaluation_quality_members.add((member.cohort_id, member.run_id))

    def quality_cohort(self, cohort: EvaluationCohortId) -> EvaluationQualityCohort | None:
        return self.evaluation_quality_cohorts.get(cohort)

    def quality_cohort_run_ids(self, cohort: EvaluationCohortId) -> tuple[EvaluationRunId, ...]:
        return tuple(
            sorted(run for cohort_id, run in self.evaluation_quality_members if cohort_id == cohort)
        )

    def link_golden_case(self, link: EvaluationGoldenCaseLink) -> GoldenCaseId:
        self.evaluation_golden_cases[link.golden_case_id] = link
        return link.golden_case_id

    def golden_case(self, golden_case_id: GoldenCaseId) -> EvaluationGoldenCaseLink | None:
        return self.evaluation_golden_cases.get(golden_case_id)

    def quality_cohorts(self) -> tuple[EvaluationQualityCohort, ...]:
        return tuple(self.evaluation_quality_cohorts.values())

    def latest_quality_metric(self, cohort: EvaluationCohortId) -> QualityMetric | None:
        return next(
            (row for row in reversed(self.evaluation_quality_metrics) if row.cohort_id == cohort),
            None,
        )

    def audit_local_download(self, run_id: EvaluationRunId, artifact_id: str) -> None:
        self._record_audit(
            "store", "local_download", "evaluation_artifact", f"{run_id}:{artifact_id}"
        )

    def workbench_system_status(self) -> WorkbenchSystemStatus:
        active_jobs = tuple(
            row for row in self.evaluation_jobs.values() if row.state.value in {"leased", "running"}
        )
        active_job = min(active_jobs, key=lambda row: row.sequence) if active_jobs else None
        active_stages = tuple(
            row
            for row in self.evaluation_stages
            if active_job is not None and row.run_id == active_job.run_id
        )
        return WorkbenchSystemStatus(
            schema_version="memory-test-only",
            queued_jobs=sum(
                1 for row in self.evaluation_jobs.values() if row.state.value == "queued"
            ),
            running_jobs=sum(
                1 for row in self.evaluation_jobs.values() if row.state.value == "running"
            ),
            attention_jobs=sum(
                1
                for row in self.evaluation_jobs.values()
                if row.state.value == "attention_required"
            ),
            active_worker=active_job.lease_owner if active_job else None,
            lease_expires_at=active_job.lease_expires_at if active_job else None,
            active_run_id=active_job.run_id if active_job else None,
            current_stage=next(
                (row.stage for row in reversed(active_stages) if row.state.value == "running"),
                None,
            ),
            completed_stage_count=len(
                {
                    row.stage
                    for row in active_stages
                    if row.state.value not in {"pending", "running"}
                }
            ),
            components=(WorkbenchComponentStatus(name="InMemoryStore", status="unavailable"),),
        )

    def quality_metric(
        self,
        cohort: tuple[EvaluationRunId, ...],
        *,
        cohort_id: EvaluationCohortId | None = None,
        metric_version: str = "phase6-v1",
    ) -> QualityMetric:
        if len(set(cohort)) != len(cohort) or any(
            run not in self.evaluation_runs for run in cohort
        ):
            raise ValueError("quality metric cohort must contain distinct persisted run IDs")
        details = [self.run_detail(run_id) for run_id in cohort]
        projection = project_quality_feedback(
            cohort,
            comparisons=self.evaluation_comparisons.values(),
            feedback=self.evaluation_feedback.values(),
        )
        return QualityMetric(
            cohort_id=cohort_id,
            metric_version=metric_version,
            cohort_run_ids=cohort,
            denominator=len(cohort),
            human_feedback_count=projection.human_feedback_count,
            preferred_count=projection.preferred_count,
            known_cost=sum((item.actual_cost for item in details if item is not None), 0),
            possible_cost=sum((item.possible_cost for item in details if item is not None), 0),
            label_counts=projection.label_counts,
            preference_denominator=projection.preference_denominator,
            comparison_excluded_count=projection.comparison_excluded_count,
        )

    def persist_quality_metric(self, metric: QualityMetric) -> QualityMetric:
        if metric.cohort_id is None:
            raise ValueError("persisted quality metrics require a named cohort")
        if self.quality_cohort_run_ids(metric.cohort_id) != tuple(sorted(metric.cohort_run_ids)):
            raise ValueError(
                "quality metric run IDs must exactly match persisted cohort membership"
            )
        persisted = metric.model_copy(
            update={"metric_id": metric.metric_id or self._next("quality")}
        )
        self.evaluation_quality_metrics.append(persisted)
        return persisted

    # -- identity spine (``ingest`` in production; a convenience here) -------------------

    def create_household(
        self,
        household: HouseholdId,
        label: str,
        *,
        people: list[Person] | None = None,
        applicable: set[str] | None = None,
        municipality: str | None = None,
        geo_anchors: dict[str, Any] | None = None,
    ) -> HouseholdId:
        """Create a household and its slots.

        Every applicable slot is written UNKNOWN at creation. UNKNOWN rows exist from record
        creation; a slot is never implicitly empty and never implicitly zero (F2.6) — the
        rule whose lapse the spec calls "the most likely bug in the whole system".
        """
        self.households[household] = Household(
            household_id=household,
            label=label,
            municipality=municipality,
            geo_anchors=dict(geo_anchors or {}),
        )
        for person in people or []:
            self.people[person.person_id] = person
        self.initialize(
            household,
            [
                Slot(
                    household_id=household,
                    slot_name=spec.slot_name,
                    family=spec.family,
                    value_weight=spec.value_weight,
                    applicable=applicable is None or spec.slot_name in applicable,
                )
                for spec in self.inventory
            ],
        )
        self._record_audit("store", "create", "household", household)
        return household

    def add_person(self, person: Person) -> PersonId:
        """Insert only; source resolution is the sole authority for identity updates."""
        if person.person_id in self.people:
            return person.person_id
        self.people[person.person_id] = person
        self._record_audit("ingest", "create", "person", person.person_id)
        return person.person_id

    def person_by_id(self, person_id: PersonId) -> Person | None:
        return self.people.get(person_id)

    def effective_household_for_person(self, person_id: PersonId) -> HouseholdId | None:
        """Follow identity tombstones for outbound checks without rewriting provenance rows."""
        current = person_id
        seen: set[PersonId] = set()
        while current in self.identity_tombstones and current not in seen:
            seen.add(current)
            current = self.identity_tombstones[current]
        person = self.people.get(current)
        return None if person is None else person.household_id

    def people_for_name_municipality(self, name: str, municipality: str) -> list[Person]:
        """Return municipality candidates; ingest owns the explicit name comparison."""
        normalized = _municipality_identity(municipality)
        return [
            person
            for person in self.people.values()
            if (household := self.households.get(person.household_id)) is not None
            and _municipality_identity(household.municipality or "") == normalized
        ]

    def update_person_from_source(self, person: Person) -> None:
        if person.person_id not in self.people:
            raise ValueError(f"unknown person for source update: {person.person_id}")
        self.people[person.person_id] = person
        self._record_audit("ingest", "update", "person", person.person_id)

    def fill_person_identity_blanks(self, person: Person) -> None:
        existing = self.people.get(person.person_id)
        if existing is None:
            raise ValueError(f"unknown person for blank-fill: {person.person_id}")
        update: dict[str, object] = {}
        if not existing.age_band or existing.age_band == "unknown":
            if person.age_band and person.age_band != "unknown":
                update["age_band"] = person.age_band
        if not existing.spouse_name and person.spouse_name:
            update["spouse_name"] = person.spouse_name
        if update:
            update["updated_at"] = _now()
            self.people[person.person_id] = existing.model_copy(update=update)
            self._record_audit("ingest", "fill_identity_blanks", "person", person.person_id)

    def record_source_ref(self, person_id: PersonId, ref: SourceRecordRef) -> None:
        if person_id not in self.people:
            raise ValueError(f"source record references unknown person: {person_id}")
        key = (ref.source_kind, ref.upstream_id)
        current = self.source_refs.get(key)
        if current is None:
            self.source_refs[key] = (person_id, ref)
            self._record_audit(
                "ingest", "create", "source_record", f"{ref.source_kind}:{ref.upstream_id}"
            )
            return
        if (
            self._effective_source_person(*key) != person_id
            or current[1].payload_fingerprint != ref.payload_fingerprint
        ):
            raise SourceRecordImmutable(
                "source record already exists with different person or fingerprint; "
                "resolve the changed upstream payload explicitly"
            )

    def source_refs_for(self, person_id: PersonId) -> list[SourceRecordRef]:
        return [
            ref
            for (kind, upstream_id), (_linked_person, ref) in self.source_refs.items()
            if self._effective_source_person(kind, upstream_id) == person_id
        ]

    def person_for_source(
        self, source_kind: IdentitySourceKind, upstream_id: str
    ) -> PersonId | None:
        current = self.source_refs.get((source_kind, upstream_id))
        return None if current is None else self._effective_source_person(source_kind, upstream_id)

    def record_identity_hold(self, hold: IdentityHold) -> None:
        if hold.existing_person_id not in self.people or hold.incoming_person_id not in self.people:
            raise ValueError("identity holds must link persisted people")
        self.identity_holds.setdefault(hold.hold_id, hold)
        self._record_audit("ingest", "create", "identity_hold", hold.hold_id)

    def open_identity_holds(self) -> list[IdentityHold]:
        return sorted(
            (hold for hold in self.identity_holds.values() if hold.status == "open"),
            key=lambda hold: (hold.created_at, hold.hold_id),
        )

    def record_merge_decision(self, decision: MergeDecision) -> None:
        if decision.person_id not in self.people:
            raise ValueError("merge decision must reference a persisted person")
        self.merge_decisions.append(decision)
        self._record_audit(
            decision.decided_by,
            "create",
            "merge_decision",
            f"{decision.person_id}:{decision.attached_source.source_kind}:{decision.attached_source.upstream_id}",
        )

    def merge_decisions_for(self, person_id: PersonId) -> list[MergeDecision]:
        # List insertion order mirrors Postgres ``merge_decision.decision_seq``.
        return [item for item in self.merge_decisions if item.person_id == person_id]

    # -- Phase 7.5 operator repair ----------------------------------------------------

    def _effective_source_person(
        self, source_kind: IdentitySourceKind, upstream_id: str
    ) -> PersonId:
        for kind, source_id, person_id in reversed(self.source_assignments):
            if (kind, source_id) == (source_kind, upstream_id):
                return person_id
        return self.source_refs[(source_kind, upstream_id)][0]

    def _effective_fact(self, fact: Fact) -> Fact:
        person_id, household_id = self.fact_assignments.get(
            fact.fact_id, (fact.person_id, fact.household_id)
        )
        return fact.model_copy(update={"person_id": person_id, "household_id": household_id})

    def link_fact_source_refs(self, fact_id: FactId, refs: list[SourceRecordRef]) -> None:
        if fact_id not in self.facts:
            raise ValueError("fact source provenance needs a persisted fact")
        linked = self.fact_source_refs.setdefault(fact_id, set())
        for ref in refs:
            if (ref.source_kind, ref.upstream_id) not in self.source_refs:
                raise ValueError("fact source provenance needs a persisted source record")
            linked.add((ref.source_kind, ref.upstream_id))
        self._record_audit("ingest", "create", "fact_source_record", fact_id)

    def record_research_identity_subject(self, person_id: PersonId, subject: str) -> None:
        if person_id not in self.people or not subject.strip():
            raise ValueError("research subject needs a persisted person and nonempty subject")
        self.research_identity_subjects.setdefault(person_id, set()).add(subject.strip())
        self._record_audit("research", "create", "research_identity_subject", person_id)

    def _effective_slots_for(self, household: HouseholdId) -> list[Slot]:
        return [
            self.slot_assignments.get((slot_household, slot_name), slot)
            for (slot_household, slot_name), slot in self.slots.items()
            if slot_household == household
        ]

    def _refuse_repair_touching_a_profiled_household(self, *households: HouseholdId | None) -> None:
        """Refuse a repair naming any household that already holds a ``PersonProfile``.

        The scope is the **household**, not the named person: the baseline profiles exactly one
        person per household, so a person-scoped guard admits a repair that names only the
        unprofiled people of a household that unambiguously has a profile — and the overlay
        such a repair writes is addressed to whichever person won the household-wide slot
        collapse, which in a migrated household is the origin-profile person.  Postgres
        refuses that write structurally as well (``identity_slot_assignment_fact_owner()``);
        this is the same rail at the API, kept identical in both stores.

        A wider refusal only.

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
        reason, operator = reason.strip(), operator.strip()
        if not reason or not operator:
            raise ValueError("identity repair requires nonempty reason and operator")
        if person_a == person_b or person_a not in self.people or person_b not in self.people:
            raise ValueError("merge needs two distinct persisted people")
        primary_household = self.people[person_a].household_id
        secondary_household = self.people[person_b].household_id
        move = (
            None
            if disposition_ref is None
            else plan_merge_profile_move(
                superseded=self.profile_for_person(secondary_household, person_b),
                existing_successor=self.profile_for_person(primary_household, person_a),
                destination_household_id=primary_household,
                person_id=person_a,
                display_name=self.people[person_a].full_name,
                operator=operator,
                reason=reason,
                disposition_ref=disposition_ref,
                repaired_at=_now(),
            )
        )
        # The waiver is keyed on the **plan**, not on the argument: a disposition reference
        # buys exactly the households the plan adjudicates.  With no profile to move it has
        # bought nothing and the household-scoped refusal stands word for word.  See
        # ``PostgresStore._repair_merge_locked`` for why the two must not be decided apart.
        if move is None:
            self._refuse_repair_touching_a_profiled_household(
                primary_household, secondary_household
            )
        if self.identity_tombstones.get(person_b) == person_a:
            return IdentityRepairResult(
                action="merge",
                applied=False,
                idempotent=True,
                primary_person_id=person_a,
                secondary_person_id=person_b,
            )
        if person_a in self.identity_tombstones or person_b in self.identity_tombstones:
            raise ValueError("merge refuses a non-idempotent tombstoned participant")
        subjects_a = self.research_identity_subjects.get(person_a, set())
        subjects_b = self.research_identity_subjects.get(person_b, set())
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
        moved_facts = [
            fact.fact_id
            for fact in self.facts.values()
            if self._effective_fact(fact).person_id == person_b
        ]
        target_household = primary_household
        source_household = secondary_household
        source_slots = (
            self.effective_slots_for_profile(source_household, person_b)
            if move is not None
            else self._effective_slots_for(source_household)
        )
        moved_slots = [slot for slot in source_slots if slot.fact_ref in moved_facts]
        report = IdentityRepairResult(
            action="merge",
            applied=apply,
            primary_person_id=person_a,
            secondary_person_id=person_b,
            household_id=str(target_household),
            moved_sources=tuple(f"{ref.source_kind.value}:{ref.upstream_id}" for ref in refs),
            moved_fact_ids=tuple(str(fact_id) for fact_id in moved_facts),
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
        with self.identity_transaction():
            self.identity_tombstones[person_b] = person_a
            self._record_audit(operator, "tombstone", "person", person_b)
            for ref in refs:
                self.source_assignments.append((ref.source_kind, ref.upstream_id, person_a))
                self.record_merge_decision(
                    MergeDecision(
                        person_id=person_a,
                        attached_source=ref,
                        method=MergeDecisionMethod.operator,
                        compared_fields={"merged_from": (str(person_b), str(person_a))},
                        decided_at=_now(),
                        decided_by=operator,
                        reason=reason,
                    )
                )
            for fact_id in moved_facts:
                self.fact_assignments[fact_id] = (person_a, target_household)
                self._record_audit(operator, "assign", "identity_fact_assignment", fact_id)
            if source_household != target_household:
                for moved_slot in moved_slots:
                    slot_name = moved_slot.slot_name
                    source = (
                        moved_slot
                        if move is not None
                        else self.slot_assignments.get(
                            (source_household, slot_name),
                            self.slots[(source_household, slot_name)],
                        )
                    )
                    target = self.slot_assignments.get(
                        (target_household, slot_name), self.slots.get((target_household, slot_name))
                    )
                    # ADR-0024 §2: no resolved slot state crosses a person or household
                    # boundary by overlay copy on the profile-aware path.  The successor is
                    # seeded UNKNOWN and the moved facts re-resolve through the ordinary path.  The clear
                    # below still runs, so the origin household stops reading a slot backed
                    # by a fact that has left it.
                    if move is None and (target is None or target.state is SlotState.UNKNOWN):
                        self.slot_assignments[(target_household, slot_name)] = source.model_copy(
                            update={"household_id": target_household, "person_id": person_a}
                        )
                        self._record_audit(
                            operator,
                            "assign",
                            "identity_slot_assignment",
                            f"{target_household}:{slot_name}",
                        )
                    # The base source slot remains immutable. This append-only effective
                    # assignment prevents B's former household from exposing a fact now
                    # attached to A, while unrelated slots continue to read from base.
                    self.slot_assignments[(source_household, slot_name)] = source.model_copy(
                        update={
                            "state": SlotState.UNKNOWN,
                            "fact_ref": None,
                            "resolved_by": None,
                            "research_contributed": False,
                        }
                    )
                    if move is not None:
                        source_ref = SlotRef(
                            household_id=source_household,
                            person_id=person_b,
                            slot_name=slot_name,
                        )
                        self.profile_slot_assignments[source_ref] = self.slot_assignments[
                            (source_household, slot_name)
                        ].model_copy(update={"person_id": person_b})
                    self._record_audit(
                        operator,
                        "clear",
                        "identity_slot_assignment",
                        f"{source_household}:{slot_name}",
                    )
            for hold_id, hold in tuple(self.identity_holds.items()):
                if hold.status == "open" and {hold.existing_person_id, hold.incoming_person_id} == {
                    person_a,
                    person_b,
                }:
                    self.identity_holds[hold_id] = hold.model_copy(
                        update={
                            "status": "closed",
                            "closed_at": _now(),
                            "closed_by": operator,
                            "resolution_reason": reason,
                        }
                    )
                    self._record_audit(operator, "close", "identity_hold", hold_id)
            if move is not None:
                self._apply_profile_repair_move(move)
                restored, restoration_conflicts = self._restore_successor_slots(
                    moved_slots,
                    household=target_household,
                    person=person_a,
                )
                report = report.model_copy(
                    update={
                        "restored_slots": restored,
                        "restoration_conflicts": restoration_conflicts,
                        "reprojected_household_ids": self._reproject_repaired_households(
                            primary_household, secondary_household, computed_at=move.repaired_at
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
        reason, operator = reason.strip(), operator.strip()
        if not reason or not operator or not refs:
            raise ValueError(
                "identity split requires selected sources and nonempty reason/operator"
            )
        if person_id not in self.people:
            raise ValueError("split needs a persisted person")
        move = (
            None
            if disposition_ref is None
            else plan_split_profile_move(
                source_profile=self.profile_for_person(
                    self.people[person_id].household_id, person_id
                ),
                destination_household_id=new_household_id,
                person_id=new_person_id,
                display_name=self.people[person_id].full_name,
                operator=operator,
                reason=reason,
                disposition_ref=disposition_ref,
                repaired_at=_now(),
            )
        )
        # Source *and* destination.  The destination household was previously covered only
        # incidentally, by the compatibility check that runs much later and only when the
        # household already exists; the profile rail never looked at it.  As in the merge
        # above, the waiver is keyed on the plan; a planned split adjudicates only its
        # destination, which must still hold no profile.
        self._refuse_repair_touching_a_profiled_household(
            *(
                (self.people[person_id].household_id, new_household_id)
                if move is None
                else (new_household_id,)
            )
        )
        if person_id in self.identity_tombstones:
            raise ValueError("split refuses a tombstoned source person")
        if new_person_id == person_id:
            raise ValueError("split destination person must be new and distinct from the source")
        selected = {(ref.source_kind, ref.upstream_id) for ref in refs}
        for ref in refs:
            if self.person_for_source(ref.source_kind, ref.upstream_id) not in {
                person_id,
                new_person_id,
            }:
                raise ValueError("split source is not attached to the named person")
        idempotent = all(
            self.person_for_source(ref.source_kind, ref.upstream_id) == new_person_id
            for ref in refs
        )
        destination = self.people.get(new_person_id)
        if destination is not None and new_person_id in self.identity_tombstones:
            raise ValueError("split refuses a tombstoned destination person")
        if destination is not None and not idempotent:
            raise ValueError("split destination person already exists; choose a new person id")
        moved: list[FactId] = []
        mixed: list[FactId] = []
        for fact in self.facts.values():
            if self._effective_fact(fact).person_id != person_id:
                continue
            provenance = self.fact_source_refs.get(fact.fact_id, set())
            if provenance and provenance <= selected:
                moved.append(fact.fact_id)
            elif provenance & selected:
                mixed.append(fact.fact_id)
        source_household = self.people[person_id].household_id
        source_slots = (
            self.effective_slots_for_profile(source_household, person_id)
            if move is not None
            else self._effective_slots_for(source_household)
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
            moved_fact_ids=tuple(str(fact_id) for fact_id in moved),
            moved_slots=tuple(slot.slot_name for slot in moved_slots),
            mixed_provenance_fact_ids=tuple(str(fact_id) for fact_id in mixed),
            successor_profile_id=(str(move.successor_profile_id) if move is not None else None),
        )
        if not apply or idempotent:
            return report
        old = self.people[person_id]
        household = self.households[source_household]
        destination_household = self.households.get(new_household_id)
        if destination_household is not None:
            has_people = any(
                person.household_id == new_household_id for person in self.people.values()
            )
            resolved_slots = any(
                slot.state is not SlotState.UNKNOWN
                for (slot_household, _), slot in self.slots.items()
                if slot_household == new_household_id
            )
            if (
                has_people
                or resolved_slots
                or destination_household.municipality != household.municipality
            ):
                raise ValueError(
                    "split destination household exists and is incompatible; choose a new household id"
                )
        with self.identity_transaction():
            if destination_household is None:
                self.create_household(
                    new_household_id,
                    f"{household.label} (identity split)",
                    municipality=household.municipality,
                )
            self.add_person(
                old.model_copy(
                    update={"person_id": new_person_id, "household_id": new_household_id}
                )
            )
            for ref in refs:
                self.source_assignments.append((ref.source_kind, ref.upstream_id, new_person_id))
                self.record_merge_decision(
                    MergeDecision(
                        person_id=new_person_id,
                        attached_source=ref,
                        method=MergeDecisionMethod.operator,
                        compared_fields={"split_from": (str(person_id), str(new_person_id))},
                        decided_at=_now(),
                        decided_by=operator,
                        reason=reason,
                    )
                )
            for fact_id in moved:
                self.fact_assignments[fact_id] = (new_person_id, new_household_id)
                self._record_audit(operator, "assign", "identity_fact_assignment", fact_id)
            for moved_slot in moved_slots:
                slot_name = moved_slot.slot_name
                source = (
                    moved_slot
                    if move is not None
                    else self.slot_assignments.get(
                        (source_household, slot_name),
                        self.slots[(source_household, slot_name)],
                    )
                )
                # See the merge above: resolved slot state does not cross the boundary by
                # overlay copy on the profile-aware path.
                if move is None:
                    self.slot_assignments[(new_household_id, slot_name)] = source.model_copy(
                        update={"household_id": new_household_id, "person_id": new_person_id}
                    )
                self.slot_assignments[(source_household, slot_name)] = source.model_copy(
                    update={
                        "state": SlotState.UNKNOWN,
                        "fact_ref": None,
                        "resolved_by": None,
                        "research_contributed": False,
                    }
                )
                if move is not None:
                    source_ref = SlotRef(
                        household_id=source_household,
                        person_id=person_id,
                        slot_name=slot_name,
                    )
                    self.profile_slot_assignments[source_ref] = self.slot_assignments[
                        (source_household, slot_name)
                    ].model_copy(update={"person_id": person_id})
                self._record_audit(
                    operator,
                    "assign",
                    "identity_slot_assignment",
                    f"{new_household_id}:{slot_name}",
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
                            source_household, new_household_id, computed_at=move.repaired_at
                        ),
                    }
                )
        return report

    def set_entry_context(self, household: HouseholdId, context: EntryContext) -> None:
        self.entry_context[household] = context

    def set_research_flags(self, household: HouseholdId, flags: ResearchFlags) -> None:
        self.research_flags[household] = flags

    # -- FactWriter ---------------------------------------------------------------------

    def append(self, fact: NewFact) -> FactId:
        """Facts accrete. A superseding write closes the prior row's ``valid_to``; nothing
        is ever overwritten."""
        confidence = fact.confidence
        if fact.date_status is DateStatus.undated:
            confidence = min(confidence, undated_confidence_cap(fact.category))

        now = _now()
        # valid_from := source_date when present (F3.18); the source's date governs.
        valid_from = (
            datetime.combine(fact.source_date, datetime.min.time(), tzinfo=UTC)
            if fact.source_date
            else now
        )

        for existing in self._live_facts_for(fact):
            if existing.valid_to is not None:
                raise SupersessionRequired(
                    "attempted to supersede an already-closed fact row; facts accrete"
                )
            self.facts[existing.fact_id] = existing.model_copy(update={"valid_to": now})

        fact_id = FactId(self._next("fact"))
        stored = Fact(
            **fact.model_dump(),
            fact_id=fact_id,
            valid_from=valid_from,
            retrieved_at=now,
        )
        stored = stored.model_copy(update={"confidence": confidence})
        self.facts[fact_id] = stored
        self._record_audit(fact.created_by, "append", "fact", fact_id)
        return fact_id

    def _live_facts_for(self, fact: NewFact) -> list[Fact]:
        return [
            existing
            for existing in self.facts.values()
            if existing.valid_to is None
            and existing.category == fact.category
            and existing.household_id == fact.household_id
            and existing.person_id == fact.person_id
        ]

    def corroborate(self, fact_id: FactId, run_id: RunId) -> None:
        """A counter, not a new row. Corroboration is counted, not merged (Tech §2)."""
        fact = self.facts[fact_id]
        self.facts[fact_id] = fact.model_copy(
            update={"corroborating_runs": fact.corroborating_runs + 1}
        )
        self._record_audit(str(run_id), "corroborate", "fact", fact_id)

    def facts_for(self, household: HouseholdId, as_of: datetime | None = None) -> list[Fact]:
        out: list[Fact] = []
        for fact in self.facts.values():
            effective = self._effective_fact(fact)
            if effective.household_id != household:
                continue
            if as_of is not None:
                if fact.valid_from > as_of:
                    continue
                if fact.valid_to is not None and fact.valid_to <= as_of:
                    continue
            elif fact.valid_to is not None:
                continue
            out.append(effective)
        return out

    def fact_history(self, household: HouseholdId) -> list[Fact]:
        return [
            self._effective_fact(fact)
            for fact in self.facts.values()
            if self._effective_fact(fact).household_id == household
        ]

    def facts_for_person(self, person: PersonId) -> list[Fact]:
        return [
            self._effective_fact(fact)
            for fact in self.facts.values()
            if self._effective_fact(fact).person_id == person and fact.valid_to is None
        ]

    # -- SlotResolver -------------------------------------------------------------------

    def initialize(self, household: HouseholdId, slots: list[Slot]) -> None:
        for slot in slots:
            if slot.state is not SlotState.UNKNOWN:
                raise MonotonicSlotViolation(
                    "slots are initialised UNKNOWN; a resolved slot is the resolver's job"
                )
            self.slots[(household, slot.slot_name)] = slot

    def resolve(
        self,
        household: HouseholdId,
        slot: str,
        state: SlotState,
        fact_ref: FactId | None,
        resolved_by: ResolvedBy,
    ) -> None:
        if resolved_by is ResolvedBy.research and state is SlotState.ABSENT:
            raise ResearchAbsentForbidden(
                "research can never establish absence (FR8 / Core rail 1). A pass that finds "
                "nothing lowers completeness; it does not write a negative."
            )
        key = (household, slot)
        current = self.slots.get(key)
        if current is None:
            raise SlotNotApplicable(f"slot {slot!r} does not exist for household {household!r}")
        if not current.applicable:
            raise SlotNotApplicable(f"slot {slot!r} is not applicable to household {household!r}")
        if current.state is not SlotState.UNKNOWN and current.state is not state:
            raise MonotonicSlotViolation(
                f"slot {slot!r} is already resolved {current.state}; transitions are monotone "
                "(UNKNOWN -> resolved)"
            )
        # `fact_ref` and `resolved_by` describe ONE event and move together: a resolve from
        # UNKNOWN is the resolution and sets both, a resolve onto the state the slot already
        # holds is corroboration and changes neither (see PostgresStore.resolve).
        is_resolution = current.state is SlotState.UNKNOWN
        self.slots[key] = current.model_copy(
            update={
                "state": state,
                "fact_ref": fact_ref if is_resolution else current.fact_ref,
                "resolved_by": resolved_by if is_resolution else current.resolved_by,
                # Sticky-TRUE on any research touch, in any order (Tech §2). The
                # research-free variant excludes on THIS, not on resolved_by.
                "research_contributed": current.research_contributed
                or resolved_by is ResolvedBy.research,
                "as_of": _now(),
            }
        )
        self._record_audit(resolved_by.value, "resolve", "slot", f"{household}:{slot}")

    def correct(self, household: HouseholdId, slot: str, *, reason: str) -> None:
        """Legally vacate a bad slot resolution while retaining its history."""
        key = (household, slot)
        current = self.slots.get(key)
        if current is None:
            raise SlotNotApplicable(f"slot {slot!r} does not exist for household {household!r}")
        if not reason.strip():
            raise ValueError("slot correction requires a non-empty audit reason")

        now = _now()
        if current.fact_ref is not None:
            fact = self.facts.get(current.fact_ref)
            if fact is not None and fact.valid_to is None:
                self.facts[current.fact_ref] = fact.model_copy(update={"valid_to": now})
        self.slots[key] = current.model_copy(
            update={
                "state": SlotState.UNKNOWN,
                "fact_ref": None,
                "resolved_by": None,
                "as_of": now,
                # Sticky by design: correction must not launder research contribution.
                "research_contributed": current.research_contributed,
            }
        )
        # ASSUMPTION(Phase 4.0): AuditRow has no detail field, so the required correction
        # reason is encoded in its action, matching the Postgres audit row.
        self._record_audit("store", f"correct:{reason.strip()}", "slot", f"{household}:{slot}")

    # -- QueueWriter --------------------------------------------------------------------

    def fire(self, event: CandidateEvent) -> None:
        if event.person is not None and self.effective_household_for_person(event.person) is None:
            return
        if event.evidence_ref is not None and any(
            row.evidence_ref == str(event.evidence_ref) for row in self.queue
        ):
            return
        # A no-cooldown event is the operator's manual escape hatch (MVP §7), so an active
        # detector cooldown must never suppress it.
        active = (
            []
            if event.cooldown_until is None
            else [
                row
                for row in self.queue
                if row.household_id == event.household
                and row.cooldown_until is not None
                and row.cooldown_until > event.fired_at
            ]
        )
        latest = max(active, key=lambda row: row.fired_at, default=None)
        if latest is not None:
            distinct_profile_first_party_reentry = (
                event.first_party_trigger
                and event.person is not None
                and event.person != latest.person_id
            )
            same_entry = latest.entry is event.kind
            stronger_override = (
                event.kind is not latest.entry and event.strength > latest.entry_strength
            )
            if not distinct_profile_first_party_reentry and (same_entry or not stronger_override):
                return
        self.queue.append(
            CandidateQueueRow(
                household_id=event.household,
                person_id=event.person,
                entry=event.kind,
                entry_strength=event.strength,
                surfaced_by=event.surfaced_by,
                fired_at=event.fired_at,
                cooldown_until=event.cooldown_until,
                evidence_ref=str(event.evidence_ref) if event.evidence_ref is not None else None,
                first_party_trigger=event.first_party_trigger,
            )
        )
        self.entry_context[event.household] = EntryContext(
            kind=event.kind,
            strength=event.strength,
            surfaced_by=event.surfaced_by,
            fired_at=event.fired_at,
            territorial_ceiling_armed=event.kind is EntryKind.territorial,
            crossed_into_behavioral=event.kind
            not in {EntryKind.territorial, EntryKind.manual_seed},
        )
        self._record_audit("entry", "fire", "candidate_queue", event.household)

    # -- ResearchRunStore ---------------------------------------------------------------

    def persist(self, run: ResearchRunRecord) -> RunId:
        """Every run, whatever its outcome — refusals and ambiguities are completeness
        information and prompt-tuning signal, not failures to discard (Tech §3)."""
        clash = next(
            (
                existing
                for existing in self.research_runs.values()
                if existing.cache_key == run.cache_key and existing.run_id != run.run_id
            ),
            None,
        )
        if clash is not None:
            raise CacheKeyConflict(
                f"cache_key {run.cache_key!r} already belongs to run {clash.run_id!r}; look up "
                "before calling (F3.15)"
            )
        run = run.model_copy(
            update={
                "review_reasons": [
                    PersistedRejectReason.from_value(reason) for reason in run.review_reasons
                ]
            }
        )
        self.research_runs[run.run_id] = run
        self._record_audit("research", "persist", "research_run", run.run_id)
        return run.run_id

    def lookup(self, cache_key: str) -> ResearchRunRecord | None:
        for run in self.research_runs.values():
            if run.cache_key == cache_key:
                return run
        return None

    def reserve_panel_slot(self, week_key: str, max_count: int) -> bool:
        key = f"panel_week:{week_key}"
        current = self.dials.get(key)
        used = int(current.value) if current is not None else 0
        if used >= max_count:
            return False
        self.dials[key] = DialValue(
            dial=key,
            value=float(used + 1),
            reason="research panel weekly counter (Phase 4.4)",
            set_at=_now(),
        )
        return True

    # -- ResearchRunReader --------------------------------------------------------------

    def latest_run(self, household: HouseholdId, call_site: CallSite) -> ResearchRunRecord | None:
        """The household's most recent run at a call site (Architecture B.7).

        Ordered by ``completed_at``/``started_at`` where they exist and by insertion
        otherwise, which is what the Postgres implementation does with the same columns.
        """
        runs = [
            (index, run)
            for index, run in enumerate(self.research_runs.values())
            if run.household_id == household and run.call_site is call_site
        ]
        if not runs:
            return None
        _, latest = max(
            runs, key=lambda item: (item[1].completed_at or item[1].started_at or _EPOCH, item[0])
        )
        return latest

    def get_run(self, run_id: RunId) -> ResearchRunRecord | None:
        return self.research_runs.get(run_id)

    # -- EnrichCacheStore ---------------------------------------------------------------

    def write_enrich_cache(self, row: EnrichCacheRow) -> None:
        """Upsert on ``(household_id, field_name, source)`` — the table's primary key.

        A MISS caches exactly like a hit. "This source has nothing on them" is the answer
        that stops the system buying the same nothing twice (Core logic 2).
        """
        self.enrich_cache[(row.household_id, row.field_name, row.source)] = row

    def read_enrich_cache(
        self, household: HouseholdId, field_name: str, source: str
    ) -> EnrichCacheRow | None:
        """The row, whatever its age — freshness is the caller's judgement (F3.2)."""
        return self.enrich_cache.get((household, field_name, source))

    # -- TerritorialDeedStore ----------------------------------------------------------

    def write_territorial_deed(self, record: TerritorialDeedRecord) -> DeedId:
        if str(record.deed_id) in self.vault_tombstones:
            existing = self.territorial_deeds.get(record.deed_id)
            if existing is not None:
                record = record.model_copy(update={"vault_path": existing.vault_path})
        else:
            canonical_path = str(Path(record.vault_path).resolve())
            if canonical_path in self.vault_retention_tombstone_paths:
                if not Path(record.vault_path).is_file():
                    raise RuntimeError(
                        "vault artifact was retention-tombstoned; land a fresh artifact before ingest"
                    )
                self.vault_retention_tombstone_paths.remove(canonical_path)
        self.territorial_deeds[record.deed_id] = record
        self._record_audit("ingest", "upsert", "territorial_deed", record.deed_id)
        return record.deed_id

    def read_territorial_deeds(self, since: datetime | None = None) -> list[TerritorialDeedRecord]:
        rows: Iterable[TerritorialDeedRecord] = self.territorial_deeds.values()
        if since is not None:
            rows = (row for row in rows if row.ingested_at >= since)
        return sorted(rows, key=lambda row: (row.recorded_on or datetime.min.date(), row.deed_id))

    def update_household_geo(
        self, household: HouseholdId, *, municipality: str, geo_anchors: dict[str, object]
    ) -> None:
        current = self.households[household]
        merged = {**current.geo_anchors, **geo_anchors}
        self.households[household] = current.model_copy(
            update={"municipality": municipality, "geo_anchors": merged}
        )
        self._record_audit("ingest", "update_geo", "household", household)

    # -- Retention (Tech §9; mirrors PostgresStore's operator seam) -------------------

    def retention_candidates(self, *, now: datetime) -> RetentionCandidates:
        """Plan only explicitly authorized disposal.

        S7 owns persisted decision reads. Until then age, matching state, and legacy
        category metadata do not make ordinary history eligible.
        """

        _ = now
        active_references = tuple(
            VaultRetentionReference(reference_id=str(row.deed_id), path=row.vault_path)
            for row in self.territorial_deeds.values()
            if str(row.deed_id) not in self.vault_tombstones
        )
        return RetentionCandidates(
            raw_hits=0,
            dnt_hits=0,
            vault_references=(),
            active_vault_references=active_references,
        )

    def apply_expired_raw_hits(self, *, now: datetime) -> tuple[int, int]:
        _ = now
        self._record_audit(
            "store",
            "retention:raw=0,dnt=0",
            "retention",
            "raw_hit",
        )
        return 0, 0

    def tombstone_vault_references(
        self,
        references: Sequence[VaultRetentionReference],
        *,
        active_references: Sequence[VaultRetentionReference],
        now: datetime,
    ) -> None:
        """Atomically tombstone one unchanged, fully-eligible physical artifact group."""

        if not references or not active_references:
            raise ValueError("a vault tombstone requires at least one provenance reference")
        target_paths = {Path(reference.path).resolve() for reference in active_references}
        if len(target_paths) != 1:
            raise ValueError("a vault tombstone must name one physical artifact")
        expected = {(reference.reference_id, reference.path) for reference in active_references}
        requested = {(reference.reference_id, reference.path) for reference in references}
        if requested != expected:
            raise RuntimeError(
                "vault provenance is not fully retention-eligible; refusing to tombstone"
            )
        target_path = next(iter(target_paths))
        current = {
            (str(row.deed_id), row.vault_path)
            for row in self.territorial_deeds.values()
            if str(row.deed_id) not in self.vault_tombstones
            and Path(row.vault_path).resolve() == target_path
        }
        if current != expected:
            raise RuntimeError(
                "vault provenance changed while retention was running; refusing to tombstone"
            )
        rows = []
        for reference in references:
            row = self.territorial_deeds.get(DeedId(reference.reference_id))
            if (
                row is None
                or row.vault_path != reference.path
                or reference.reference_id in self.vault_tombstones
            ):
                raise RuntimeError(
                    "vault provenance changed while retention was running; refusing to tombstone"
                )
            rows.append((reference, row))
        for reference, row in rows:
            self.vault_tombstones[reference.reference_id] = now
            self.territorial_deeds[DeedId(reference.reference_id)] = row.model_copy(
                update={
                    "vault_path": f"deleted://retention/territorial_deed/{reference.reference_id}"
                }
            )
            self._record_audit(
                "store", "retention:tombstone", "territorial_deed", reference.reference_id
            )
        self.vault_retention_tombstone_paths.add(str(target_path))

    def tombstone_vault_reference(
        self, reference: VaultRetentionReference, *, now: datetime
    ) -> None:
        """Compatibility wrapper for one provenance row."""

        self.tombstone_vault_references((reference,), active_references=(reference,), now=now)

    def tombstone_unreferenced_vault_path(self, path: str | Path, *, now: datetime) -> None:
        """Mirror the real store's late-reference guard for an unreferenced artifact."""

        target_path = Path(path).resolve()
        if any(
            str(row.deed_id) not in self.vault_tombstones
            and Path(row.vault_path).resolve() == target_path
            for row in self.territorial_deeds.values()
        ):
            raise RuntimeError(
                "vault provenance changed while retention was running; refusing to delete"
            )
        self.vault_retention_tombstone_paths.add(str(target_path))
        self._record_audit(
            "store", "retention:tombstone_unreferenced", "vault_artifact", "unreferenced"
        )

    def record_retention_run(self, report: RetentionReport) -> None:
        self.retention_runs.append(report)
        self._record_audit("store", f"retention:{report.summary()}", "retention", "latest")

    # -- EntityRouteEvidenceStore ------------------------------------------------------

    def record_route_evidence(self, evidence: list[PersistedRouteEvidence]) -> None:
        for row in evidence:
            key = (
                _entity_identity(row.entity_name),
                row.route,
                row.address_join_key,
                row.origin_kind,
                row.origin_ref,
            )
            self.route_evidence[key] = row
            self._record_audit(
                "enrichment", "record_route_evidence", "entity_route_evidence", row.origin_ref
            )

    def route_evidence_for(self, entity_name: str, route: str) -> list[PersistedRouteEvidence]:
        identity = _entity_identity(entity_name)
        return [
            row
            for key, row in sorted(self.route_evidence.items())
            if key[0] == identity and key[1] == route
        ]

    # -- RenderStore --------------------------------------------------------------------

    def create_draft(self, doc: RenderDoc, *, actor: str = "assembler") -> RenderId:
        if actor not in {"assembler", "fastlane"}:
            raise ValueError("only assembler or fastlane may create render drafts")
        if actor == "fastlane" and (
            doc.event_id is None or doc.person_id is None or doc.household is None
        ):
            raise ValueError("fastlane alert drafts require event, person, and household links")
        if doc.kind is not RenderKind.alert and actor == "fastlane":
            raise ValueError("fastlane may create alert drafts only")
        render_id = RenderId(self._next("render"))
        self.renders[render_id] = (
            doc.model_copy(update={"render_id": render_id}),
            RenderStatus.draft,
        )
        self._record_audit(actor, "create_draft", "render", render_id)
        return render_id

    def transition(
        self,
        render_id: RenderId,
        to: RenderStatus,
        by: str,
        *,
        code_gate_passed: bool = False,
        fallback_checksum: str | None = None,
    ) -> None:
        doc, current = self.renders[render_id]
        validate_review_transition(doc, to, by, self.review_verdict(render_id), fallback_checksum)
        allowed = RENDER_TRANSITIONS[current]
        # The one sanctioned fast-lane bypass is still a passed gate: generic review is
        # skipped for latency, never the deterministic alert assertion itself.
        alert_code_path = (
            doc.kind is RenderKind.alert
            and current is RenderStatus.draft
            and to is RenderStatus.review_passed
            and by == ALERT_CODE_GATE_ACTOR
            and code_gate_passed
        )
        if to not in allowed and not alert_code_path:
            raise IllegalRenderTransition(
                f"{current} -> {to} is not a legal render transition; nothing surfaces without "
                "review_passed (Tech §6)"
            )
        self.renders[render_id] = (doc, to)
        if to is RenderStatus.review_pending and render_id in self.render_review_verdicts:
            self.render_review_history.setdefault(render_id, []).append(
                self.render_review_verdicts.pop(render_id)
            )
        if alert_code_path:
            self.render_gate_proofs[render_id] = RenderGateProof(
                render_id=render_id,
                evaluation_run_id=doc.evaluation_run_id,
                gate_kind=ALERT_CODE_GATE_KIND,
                gate_version=ALERT_CODE_GATE_VERSION,
                passed=True,
                checked_at=_now(),
            )
        self._record_audit(by, f"transition:{to}", "render", render_id)

    def render_status(self, render_id: RenderId) -> RenderStatus:
        return self.renders[render_id][1]

    def record_review_verdict(self, render_id: RenderId, record: ReviewVerdictRecord) -> None:
        doc, status = self.renders[render_id]
        validate_review_record(doc, status, self.review_verdict(render_id), record)
        self.render_review_verdicts[render_id] = record

    def review_verdict(self, render_id: RenderId) -> ReviewVerdictRecord | None:
        if render_id not in self.renders:
            raise KeyError(render_id)
        return self.render_review_verdicts.get(render_id)

    def render_doc(self, render_id: RenderId) -> RenderDoc:
        return self.renders[render_id][0]

    def alert_gate_proof(self, render_id: RenderId) -> RenderGateProof | None:
        return self.render_gate_proofs.get(render_id)

    def delivered_digest(self, period: DateRange | RenderPeriod | str) -> RenderId | None:
        from mip_contracts.render import RenderPeriod

        typed_period = (
            RenderPeriod.from_date(period.end) if isinstance(period, DateRange) else period
        )
        title = (
            f"Member Intelligence Digest — {period.start.isoformat()} to {period.end.isoformat()}"
            if isinstance(period, DateRange)
            else period
        )
        for render_id, (doc, status) in reversed(list(self.renders.items())):
            if (
                doc.kind is RenderKind.digest
                and status
                in {RenderStatus.delivered, RenderStatus.actioned, RenderStatus.dismissed}
                and (
                    (doc.period == typed_period or (doc.period is None and doc.title == title))
                    if isinstance(period, DateRange)
                    else (
                        doc.period == typed_period
                        if isinstance(typed_period, RenderPeriod)
                        else doc.period is None and doc.title == title
                    )
                )
            ):
                return render_id
        return None

    def record_render_rejection(self, render_id: RenderId, reasons: list[str]) -> None:
        if render_id not in self.renders:
            raise KeyError(render_id)
        self.render_rejections[render_id] = (list(reasons), _now())

    # -- DeliveryReceiptStore ----------------------------------------------------------

    def claim_delivery(
        self,
        delivery_key: str,
        *,
        render_id: RenderId,
        channel: str,
        event_id: EventId | None,
        now: datetime,
        lease_seconds: int,
    ) -> DeliveryClaim | None:
        require_aware(now)
        doc, _status = self.renders[render_id]
        current = self.delivery_claims.get(delivery_key)
        if current is not None and current.state == "delivered":
            return current
        if (
            current is not None
            and current.state == "claimed"
            and current.lease_until is not None
            and current.lease_until >= now
        ):
            return None
        attempt = (current.attempt if current is not None else 0) + 1
        claim = DeliveryClaim(
            delivery_key=delivery_key,
            render_id=render_id,
            channel=channel,
            event_id=event_id,
            state="claimed",
            claim_token=self._next("delivery-claim"),
            lease_until=now + timedelta(seconds=lease_seconds),
            attempt=attempt,
            claimed_at=now,
            retryable=True,
        )
        self.delivery_claims[delivery_key] = claim
        self._record_audit("delivery", "claim", "delivery_receipt", delivery_key)
        return claim

    def finish_delivery(
        self,
        delivery_key: str,
        claim_token: str,
        *,
        delivered_at: datetime,
        transport_message_id: str | None,
        latency_seconds: float | None,
        artifact_paths: tuple[str, ...] = (),
    ) -> DeliveryReceipt:
        current = self.delivery_claims.get(delivery_key)
        if current is None or current.state != "claimed" or current.claim_token != claim_token:
            raise ValueError("delivery completion requires the active claim token")
        receipt = DeliveryReceipt(
            render_id=current.render_id,
            channel=current.channel,
            delivered_at=delivered_at,
            attempt=current.attempt,
            latency_seconds=latency_seconds,
            delivery_key=delivery_key,
            event_id=current.event_id,
            transport_message_id=transport_message_id,
            artifact_paths=artifact_paths,
        )
        self.delivery_claims[delivery_key] = current.model_copy(
            update={
                "state": "delivered",
                "claim_token": None,
                "lease_until": None,
                "finished_at": delivered_at,
                "retryable": False,
                "receipt": receipt,
            }
        )
        self._record_audit("delivery", "delivered", "delivery_receipt", delivery_key)
        return receipt

    def prepare_delivery(
        self, delivery_key: str, claim_token: str, manifest: DeliveryManifest
    ) -> None:
        current = self.delivery_claims.get(delivery_key)
        if current is None or current.state != "claimed" or current.claim_token != claim_token:
            raise ValueError("delivery preparation requires the active claim token")
        if manifest.delivery_key != delivery_key or manifest.render_id != current.render_id:
            raise ValueError("delivery manifest does not match its claim")
        self.delivery_claims[delivery_key] = current.model_copy(update={"manifest": manifest})
        self._record_audit("delivery", "manifest", "delivery_receipt", delivery_key)

    def mark_delivery_accepted(
        self,
        delivery_key: str,
        claim_token: str,
        *,
        transport_message_id: str,
        accepted_at: datetime,
    ) -> None:
        current = self.delivery_claims.get(delivery_key)
        if current is None or current.state != "claimed" or current.claim_token != claim_token:
            raise ValueError("delivery acceptance requires the active claim token")
        self.delivery_claims[delivery_key] = current.model_copy(
            update={
                "transport_message_id": transport_message_id,
                "accepted_at": accepted_at,
            }
        )
        self._record_audit("delivery", "accepted", "delivery_receipt", delivery_key)

    def fail_delivery(
        self, delivery_key: str, claim_token: str, *, reason: str, retryable: bool, now: datetime
    ) -> None:
        current = self.delivery_claims.get(delivery_key)
        if current is None or current.state != "claimed" or current.claim_token != claim_token:
            raise ValueError("delivery failure requires the active claim token")
        self.delivery_claims[delivery_key] = current.model_copy(
            update={
                "state": "failed",
                "claim_token": None,
                "lease_until": None,
                "finished_at": now,
                "failure": reason,
                "retryable": retryable,
            }
        )
        self._record_audit("delivery", "failed", "delivery_receipt", delivery_key)

    def delivery_receipt(self, delivery_key: str) -> DeliveryReceipt | None:
        current = self.delivery_claims.get(delivery_key)
        return None if current is None else current.receipt

    def delivery_claims_for_recovery(self, *, channel: str, now: datetime) -> list[DeliveryClaim]:
        return [
            claim
            for claim in self.delivery_claims.values()
            if claim.channel == channel
            and claim.state == "claimed"
            and (
                claim.accepted_at is not None
                or claim.lease_until is None
                or claim.lease_until < now
            )
        ]

    def release_delivery(
        self, delivery_key: str, claim_token: str, *, reason: str, now: datetime
    ) -> None:
        current = self.delivery_claims.get(delivery_key)
        if current is None or current.state != "claimed" or current.claim_token != claim_token:
            raise ValueError("delivery release requires the active claim token")
        self.delivery_claims[delivery_key] = current.model_copy(
            update={
                "state": "failed",
                "claim_token": None,
                "lease_until": None,
                "finished_at": now,
                "failure": reason,
                "retryable": True,
                "transport_message_id": None,
                "accepted_at": None,
            }
        )
        self._record_audit("delivery", "released", "delivery_receipt", delivery_key)

    def delivery_artifacts(self, render_id: RenderId, *, channel: str) -> tuple[str, ...]:
        for claim in self.delivery_claims.values():
            if claim.render_id == render_id and claim.channel == channel and claim.receipt:
                return claim.receipt.artifact_paths
        return ()

    # -- OutcomeStore -------------------------------------------------------------------

    def record_appearance(self, household: HouseholdId, render_id: RenderId, at: datetime) -> None:
        if any(h == household and r == render_id for h, r, _ in self.appearances):
            raise AppearanceImmutable(
                "digest_appearance_ts is an immutable append (FR5); the system's job is "
                "timestamps, not advocacy"
            )
        self.appearances.append((household, render_id, at))

    def record_outcome(self, event: OutcomeEvent) -> None:
        self.outcome_events.append(event)

    def subscribed_households(self) -> list[HouseholdId]:
        return sorted({household for household, _, _ in self.appearances})

    def record_outreach(self, correction: Correction) -> str:
        log_id = self._next("outreach")
        self.outreach_log.append(
            OutreachLogEntry(
                log_id=log_id,
                render_id=correction.render_id,
                disposition=correction.disposition,
                claim_ref=correction.claim_ref,
                note=correction.note,
                noted_at=_now(),
            )
        )
        return log_id

    def outreach_for(self, render_id: RenderId) -> list[OutreachLogEntry]:
        return [row for row in self.outreach_log if row.render_id == render_id]

    def recent_digest_ranked_row_counts(self, limit: int) -> list[int]:
        rows: list[int] = []
        for doc, status in reversed(list(self.renders.values())):
            if doc.kind is not RenderKind.digest or status not in {
                RenderStatus.delivered,
                RenderStatus.actioned,
                RenderStatus.dismissed,
            }:
                continue
            # ASSUMPTION(Phase 4.6): "ranked rows" means the two sections selected with
            # completeness-aware ranking, not promising_thin's deliberately separate list.
            rows.append(
                sum(
                    len(section.rows)
                    for section in doc.sections
                    if section.name in {"rated_inbound", "rated_leads", "net_new"}
                )
            )
            if len(rows) == limit:
                break
        return rows

    def rejection_records(self, since: datetime | None = None) -> list[RejectionRecord]:
        records = [
            RejectionRecord(
                depth="research",
                reason=PersistedRejectReason.from_value(reason).code,
                ref=str(run.run_id),
                rejected_at=run.completed_at,
            )
            for run in self.research_runs.values()
            for reason in run.review_reasons
            if run.review_state is ReviewState.rejected
            and (since is None or run.completed_at is None or run.completed_at >= since)
        ]
        records.extend(
            RejectionRecord(
                depth="render",
                reason=reason.split(":", 1)[0],
                ref=str(render_id),
                rejected_at=at,
            )
            for render_id, (reasons, at) in self.render_rejections.items()
            for reason in reasons
            if since is None or at >= since
        )
        return records

    # -- DialStore ----------------------------------------------------------------------

    def set(self, dial: str, value: float | bool, reason: str) -> None:
        if not reason.strip():
            raise ValueError("dial writes require a non-empty reason (F8.7)")
        self.dials[dial] = DialValue(dial=dial, value=value, reason=reason, set_at=_now())

    def get(self, dial: str) -> DialValue | None:
        return self.dials.get(dial)

    def list_dials(self) -> list[DialValue]:
        return [self.dials[name] for name in sorted(self.dials)]

    # -- EventStore / GraphStore / ScoreStore / AnchorIndexStore ------------------------

    def record(self, event: WatchEvent, *, actor: str = "watch") -> EventId:
        if actor not in {"watch", "fastlane"}:
            raise ValueError("only watch or fastlane may record events")
        if self.effective_household_for_person(event.person_id) is None:
            raise PermissionError("unresolved person cannot record an event")
        event_id = EventId(self._next("event"))
        self.events.append(event.model_copy(update={"event_id": event_id}))
        self._record_audit(actor, "record", "event", event_id)
        return event_id

    def events_for_digest(self) -> list[WatchEvent]:
        return [
            event
            for event in self.events
            if self.effective_household_for_person(event.person_id) is not None
        ]

    def record_raw_hit(self, hit: RawHit, *, actor: str = "watch") -> bool:
        if actor not in {"watch", "fastlane"}:
            raise ValueError("only watch or fastlane may record raw hits")
        if any(existing.dedupe_hash == hit.dedupe_hash for existing in self.raw_hits.values()):
            return False
        self.raw_hits[str(hit.hit_id)] = hit
        self._record_audit(actor, "record", "raw_hit", hit.hit_id)
        return True

    def record_match(self, match: Match, *, actor: str = "watch") -> None:
        if actor not in {"watch", "fastlane"}:
            raise ValueError("only watch or fastlane may record matches")
        if self.effective_household_for_person(match.person_id) is None:
            raise PermissionError("unresolved person cannot record a match")
        self.matches[str(match.match_id)] = match
        self._record_audit(actor, "record", "match", match.match_id)

    def ensure_fastlane_pending(self, dedupe_hash: str, *, now: datetime) -> None:
        if dedupe_hash not in self.fastlane_claims:
            self.fastlane_claims[dedupe_hash] = FastlaneProcessingClaim(
                dedupe_hash=dedupe_hash,
                state=FastlaneProcessingState.pending,
                updated_at=now,
            )
            self._record_audit("fastlane", "pending", "fastlane_processing", dedupe_hash)

    def claim_fastlane_hit(
        self, dedupe_hash: str, *, now: datetime, lease_seconds: int
    ) -> FastlaneProcessingClaim | None:
        current = self.fastlane_claims.get(dedupe_hash)
        if current is not None and current.state in {
            FastlaneProcessingState.delivered,
            FastlaneProcessingState.operator_bucketed,
            FastlaneProcessingState.gate_rejected,
            FastlaneProcessingState.source_defect,
            FastlaneProcessingState.unmatched,
        }:
            return None
        if (
            current is not None
            and current.state is FastlaneProcessingState.processing
            and current.lease_until is not None
            and current.lease_until >= now
        ):
            return None
        claim = FastlaneProcessingClaim(
            dedupe_hash=dedupe_hash,
            state=FastlaneProcessingState.processing,
            claim_token=self._next("fastlane-claim"),
            lease_until=now + timedelta(seconds=lease_seconds),
            updated_at=now,
        )
        self.fastlane_claims[dedupe_hash] = claim
        self._record_audit("fastlane", "claim", "fastlane_processing", dedupe_hash)
        return claim

    def finish_fastlane_hit(
        self,
        dedupe_hash: str,
        claim_token: str,
        state: str,
        *,
        reason: str = "",
        now: datetime,
    ) -> None:
        current = self.fastlane_claims.get(dedupe_hash)
        if current is None or current.claim_token != claim_token:
            raise ValueError("fastlane completion requires the active claim token")
        final = FastlaneProcessingState(state)
        if final in {FastlaneProcessingState.pending, FastlaneProcessingState.processing}:
            raise ValueError("fastlane completion requires a terminal state")
        self.fastlane_claims[dedupe_hash] = current.model_copy(
            update={
                "state": final,
                "lease_until": None,
                "reason": reason,
                "updated_at": now,
            }
        )
        self._record_audit("fastlane", f"finish:{final}", "fastlane_processing", dedupe_hash)

    def fastlane_processing(self, dedupe_hash: str) -> FastlaneProcessingClaim | None:
        return self.fastlane_claims.get(dedupe_hash)

    def record_fastlane_heartbeat(self, *, at: datetime, actor: str = "fastlane") -> None:
        _require_fastlane_actor(actor)
        self._fastlane_health = self._fastlane_health.model_copy(update={"last_heartbeat_at": at})
        self._record_audit("fastlane", "heartbeat", "fastlane_health", "fastlane")

    def record_fastlane_sla_breach(
        self, *, reason: str, at: datetime, actor: str = "fastlane"
    ) -> None:
        _require_fastlane_actor(actor)
        self._fastlane_health = self._fastlane_health.model_copy(
            update={"last_sla_breach_at": at, "last_sla_breach_reason": reason}
        )
        self._record_audit("fastlane", "sla_breach", "fastlane_health", "fastlane")

    def record_fastlane_latency(
        self, *, latency_seconds: float, at: datetime, actor: str = "fastlane"
    ) -> None:
        _require_fastlane_actor(actor)
        self._fastlane_health = self._fastlane_health.model_copy(
            update={"last_push_latency_seconds": latency_seconds}
        )
        self._record_audit("fastlane", "latency", "fastlane_health", "fastlane")

    def fastlane_health(self) -> FastlaneHealthRecord:
        return self._fastlane_health

    def possible_matches(self) -> list[Match]:
        return [
            match
            for match in self.matches.values()
            if match.state.value == "possible"
            and self.effective_household_for_person(match.person_id) is not None
        ]

    def operator_bucket(self) -> list[WatchOperatorItem]:
        items: list[WatchOperatorItem] = []
        for match in self.possible_matches():
            hit = self.raw_hits.get(str(match.hit_id))
            items.append(
                WatchOperatorItem(
                    match=match,
                    seen_at=(hit.fetched_at or hit.published_at) if hit is not None else None,
                )
            )
        return items

    def run_state_rows(self) -> list[RunStateRow]:
        """The in-memory store has no durable run-state table; composition uses JSON state."""
        return []

    def replace_edges(self, edges: list[GraphEdge]) -> None:
        self.edges = list(edges)

    def record_score(self, row: ScoreRow) -> None:
        self.scores.append(row)

    def replace_anchor_index(self, rows: list[AnchorIndexRow]) -> IndexStamp:
        self.anchor_index = list(rows)
        self.index_stamp = IndexStamp(
            built_at=_now(),
            folio_count=len(
                {row.household_id or HouseholdId(f"person:{row.person_id}") for row in rows}
            ),
            anchor_count=len(rows),
        )
        return self.index_stamp

    def read_anchor_index(self) -> tuple[list[AnchorIndexRow], IndexStamp | None]:
        return list(self.anchor_index), self.index_stamp

    def list_households(self) -> list[HouseholdId]:
        return sorted(self.households.keys())

    # -- SnapshotReader -----------------------------------------------------------------

    def snapshot(self, household: HouseholdId, as_of: datetime | None = None) -> HouseholdSnapshot:
        record = self.households.get(household)
        label = record.label if record else str(household)
        slots = self._effective_slots_for(household)
        people = [
            p
            for p in self.people.values()
            if p.household_id == household and p.person_id not in self.identity_tombstones
        ]
        # Phase 8.6: a forged ``copresence`` row is excluded on the read path as well as
        # at write time, so the layered gate holds even against a projection written
        # directly (spec §5).
        allow_copresence = self.copresence_capability_active()
        readable = [
            edge
            for edge in self.edges
            if edge.household_id == household
            and (edge.kind is not TieKind.copresence or allow_copresence)
        ]
        strongest = min(
            readable,
            key=lambda e: (-e.normalized_weight, e.kind.value, str(e.member_id)),
            default=None,
        )
        graph = GraphSummary(
            strongest_tie=None if strongest is None else _tie_from_edge(strongest),
            tie_count=len(readable),
        )
        self._record_audit("store", "read", "household", household)
        facts = self.facts_for(household, as_of)
        seed_attributes = project_seed_identity_attributes(people, facts)
        if record is not None and record.municipality:
            seed_attributes["municipality"] = record.municipality
        return HouseholdSnapshot(
            household_id=household,
            label=label,
            as_of=as_of,
            people=people,
            slots=slots,
            facts=facts,
            graph=graph,
            entry=self.entry_context.get(household),
            research=self.research_flags.get(household, ResearchFlags()),
            attributes=seed_attributes,
        )

    def seed_from_snapshot(self, snapshot: HouseholdSnapshot) -> None:
        """Load a golden snapshot wholesale, bypassing the write APIs.

        Test scaffolding only — it deliberately does *not* go through the invariant checks,
        which is why it is named for what it is.
        """
        self.households[snapshot.household_id] = Household(
            household_id=snapshot.household_id, label=snapshot.label
        )
        for person in snapshot.people:
            self.people[person.person_id] = person
        for slot in snapshot.slots:
            self.slots[(snapshot.household_id, slot.slot_name)] = slot
        for fact in snapshot.facts:
            self.facts[fact.fact_id] = fact
        if snapshot.entry:
            self.entry_context[snapshot.household_id] = snapshot.entry
        self.research_flags[snapshot.household_id] = snapshot.research

    def park_ambiguous(self, household: HouseholdId, run_id: RunId) -> None:
        """AMBIGUOUS parks; NOT_FOUND deliberately does not (F3.12)."""
        self.research_flags[household] = ResearchFlags(
            research_blocked_ambiguous=True, last_run_id=run_id
        )

    def apply_research_outcome(self, run: ResearchRunRecord) -> None:
        """The one place the AMBIGUOUS / NOT_FOUND split is expressed in the fake, so other
        agents can assert against it before ``research`` exists."""
        if run.household_id is None:
            return
        flags = self.research_flags.get(run.household_id, ResearchFlags())
        update: dict[str, Any] = {"last_run_id": run.run_id}
        if run.identity_status is IdentityStatus.AMBIGUOUS:
            update["research_blocked_ambiguous"] = True
        if run.outcome in {run.outcome.refused, run.outcome.exhausted}:
            update["research_exhausted"] = True
        self.research_flags[run.household_id] = flags.model_copy(update=update)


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


class InMemoryStore(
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
    _LegacyInMemoryStore,
    _InMemoryBase,
):
    """The decomposed in-memory facade with the Phase 7.5--7.10 rails retained."""

    def __init__(self, *, inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY) -> None:
        super().__init__(inventory=inventory)
        self._note_state()
        self._source_state()
        self._learning_state()
        self._adoption_state()
        self._first_party_state()
        self._operational_state()
        self._evidence_state()
        self._research_relationship_state()
        self._remap_state()
        self._profile_state()
        self._bootstrap_research_state()
        self._retrieval_promotion_state()
        self._monitor_state()


__all__ = ["InMemoryStore"]
