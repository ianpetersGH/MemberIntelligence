"""Store write APIs (Architecture C.2).

Single-writer discipline: reads stay open (the substrate-sharing *is* the product thesis),
writes go through owned APIs only. Every cross-component invariant is enforced inside
``store`` — once — so a rule change lands in one place and every caller inherits it.
Components own *when and what* to write; ``store`` owns *whether the write is legal*.

Errors are the :class:`~mip_contracts.errors.InvariantViolation` subclasses, so callers can
test against them using ``contracts`` fixtures and ``InMemoryStore`` without Postgres.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractContextManager
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from .activation import (
    ActivationGateEvidence,
    ActivationGateEvidenceRequest,
    ActivationPrincipalPosture,
    ActivationTransition,
    ActivationTransitionRequest,
    CapabilityKey,
    RequirementPredicateResult,
    SourceUseTerms,
)
from .affiliation import AffiliationPath, AffiliationRebuildReceipt
from .assessment import HouseholdAssessment
from .bootstrap_research import BootstrapResearchBatchStore
from .calibration import FeatureAdmissionEvent
from .confidence import UndatedConfidencePolicy
from .domain import (
    CandidateQueueRow,
    DialValue,
    EnrichCacheRow,
    Fact,
    GraphEdge,
    HouseholdSnapshot,
    NewFact,
    Person,
    ResearchFlags,
    RunStateRow,
    ScoreRow,
    Slot,
)
from .entity_resolution import PersistedRouteEvidence
from .entry import CandidateEvent
from .enums import (
    ActivationGateKind,
    CallSite,
    ClaimCategory,
    IdentitySourceKind,
    IdentityStatus,
    RenderStatus,
    RequirementPredicateKind,
    ResolvedBy,
    SlotState,
)
from .evidence import EvidenceRecord
from .features import MeasurementSet
from .first_party import (
    FamilyRelationshipFact,
    FirstPartyStore,
    FirstPartySubjectAssignment,
    OriginClass,
)
from .graph_core import (
    ExpiredGraphEdge,
    GraphCoreEdge,
    GraphExpiryReason,
    GraphRebuildReceipt,
)
from .identity import IdentityHold, IdentityRepairResult, MergeDecision, SourceRecordRef
from .ids import DeedId, EventId, FactId, HitId, HouseholdId, PersonId, ProfileId, RenderId, RunId
from .ingest import DateRange, TerritorialDeedRecord
from .llm import CallLogEntry
from .operational import DrillReceipt, OperationalStore
from .outcomes import (
    BehaviorMappingVersion,
    BehaviorTransition,
    Correction,
    FolioEntry,
    FolioProjection,
    OutcomeAppearance,
    OutcomeEvent,
    OutcomeQuarantine,
    OutreachLogEntry,
    PreTourRequest,
    RateDecision,
    RejectionRecord,
)
from .person_profile import (
    AwareDatetime,
    HouseholdProjection,
    HouseholdProjectionReceipt,
    PersonProfile,
    ProfileResearchPosture,
    ProfileSupersession,
)
from .person_profile import (
    SlotRef as PersonSlotRef,
)
from .relationships import ResearchRelationshipFact
from .render import (
    DeliveryClaim,
    DeliveryManifest,
    DeliveryReceipt,
    RenderDoc,
    RenderGateProof,
    RenderPeriod,
)
from .research import ResearchRunRecord
from .research_anchor import ResearchAnchor
from .retrieval_promotion import RetrievalPromotion
from .slot_semantics import ClaimRemapRecord
from .source_chassis import EvidenceScope, SourceChassisStore
from .watch import (
    AnchorIndexRow,
    FastlaneHealthRecord,
    FastlaneProcessingClaim,
    FeedCertificationPack,
    FeedQualityReport,
    FeedTimingSample,
    IndexStamp,
    Match,
    MonitorCycleReceipt,
    MonitorSubjectResultCheckpoint,
    MonitorSubjectSchedule,
    RawHit,
    RecordedFeedObservation,
    SmtpDrillAttempt,
    SmtpDrillResult,
    WatchEvent,
    WatchOperatorItem,
)

if TYPE_CHECKING:
    from .render_review import ReviewVerdictRecord


@runtime_checkable
class FactWriter(Protocol):
    """Enforces: supersession (``valid_to`` set on the superseded row, never overwrite);
    ``valid_from := source_date`` when present (F3.18); ``llm_research`` implies run_id +
    url (CHECK); ``dnt`` sensitivity rejected (trigger); undated implies confidence capped
    (F3.18)."""

    def append(self, fact: NewFact) -> FactId: ...

    def corroborate(self, fact_id: FactId, run_id: RunId) -> None:
        """A counter, not a new row (Tech §2). Corroboration is counted, not merged."""
        ...


@runtime_checkable
class SlotResolver(Protocol):
    """Enforces: monotone per run (UNKNOWN -> resolved); research + ABSENT unrepresentable
    (FR8 CHECK); ``research_contributed`` goes sticky-TRUE on any research touch, in any
    order (Tech §2)."""

    def resolve(
        self,
        household: HouseholdId,
        slot: str,
        state: SlotState,
        fact_ref: FactId | None,
        resolved_by: ResolvedBy,
    ) -> None: ...

    def initialize(self, household: HouseholdId, slots: list[Slot]) -> None:
        """Create the household's applicable slots. Every one starts UNKNOWN — a slot is
        never implicitly empty (F2.6)."""
        ...

    def correct(self, household: HouseholdId, slot: str, *, reason: str) -> None:
        """Supersede a bad resolution back to UNKNOWN without clearing the sticky
        ``research_contributed`` history (F4.9)."""
        ...


@runtime_checkable
class PersonProfileStore(Protocol):
    """Append-only profile origins plus the person-addressed canonical-slot surface."""

    def instantiate_profile(self, profile: PersonProfile) -> PersonProfile:
        """Write a profile once. Re-basing and deletion are intentionally absent."""
        ...

    def profiles_for_household(self, household: HouseholdId) -> tuple[PersonProfile, ...]:
        """Every profile row of this household, retired ones included.

        Deliberately unfiltered (issue #295 slice 5). ``person_profile`` is append-only and
        ``household_projection_append()`` proves a declaration against *this* set, so silently
        dropping superseded rows here would make the Python and SQL notions of a household's
        profile set disagree.

        A caller asking "who is a live research subject here" filters with
        ``supersessions_for_household`` instead; a caller asking "what does this household
        declare" wants this set exactly as it is.
        """
        ...

    def profile(self, profile_id: ProfileId) -> PersonProfile | None: ...

    def profile_for_person(
        self, household: HouseholdId, person: PersonId
    ) -> PersonProfile | None: ...

    def record_profile_research_posture(
        self,
        profile_id: str,
        posture: ProfileResearchPosture,
        *,
        attempted_at: AwareDatetime | None = None,
        next_refresh_due_at: AwareDatetime | None = None,
    ) -> PersonProfile:
        """The only legal profile mutation: research posture and cadence.

        Profile-local by construction and correctly so (issue #295 slice 5): it writes the
        clock of the one profile that was just attempted. A repair moves a clock *forward*
        onto a successor once, inside the baseline's guarded move; nothing here should ever
        write through a lineage link, because that would let a research attempt on one
        profile silently restate another profile's posture.
        """
        ...

    def slots_for_profile(self, household: HouseholdId, person: PersonId) -> list[Slot]:
        """Return the profile's frozen base rows.

        This historical surface is useful for corrections and audit assertions. Receipts,
        scores, and other descriptions of current household state must use
        :meth:`effective_slots_for_profile` instead.
        """
        ...

    def effective_slots_for_profile(self, household: HouseholdId, person: PersonId) -> list[Slot]:
        """Return one profile's current slot state after identity repair.

        Each base slot is overlaid by the latest identity-slot assignment for the same
        ``(household, person, slot_name)``. A superseded profile contributes only UNKNOWN
        slots with no fact, resolver, or research contribution. An unknown profile returns
        no slots. This is the canonical read for receipts, scoring, and any other view that
        describes a household now.
        """
        ...

    def resolve_profile_slot(
        self,
        ref: PersonSlotRef,
        state: SlotState,
        fact_ref: FactId | None,
        resolved_by: ResolvedBy,
    ) -> None: ...

    def correct_profile_slot(self, ref: PersonSlotRef, *, reason: str) -> None: ...


@runtime_checkable
class ResearchAnchorStore(Protocol):
    """Durable, auditable hints for parked profile identity resolution (issue #429)."""

    def append_research_anchor(self, anchor: ResearchAnchor) -> ResearchAnchor:
        """Idempotent append: (profile_id, class, value_norm, origin_ref) returns existing row."""
        ...

    def research_anchors_for_profile(self, profile_id: ProfileId) -> tuple[ResearchAnchor, ...]:
        """Every row, recorded_at ascending; the caller derives the effective set."""
        ...

    def parked_profiles(
        self,
        *,
        posture: ProfileResearchPosture,
        with_new_anchor_since_last_attempt: bool = False,
    ) -> tuple[PersonProfile, ...]:
        """Live, non-superseded profiles at that posture.

        The flag restricts to profiles with an effective anchor recorded after
        person_profile.last_research_attempt_at.
        """
        ...


@runtime_checkable
class RetrievalPromotionStore(Protocol):
    """Append-only bridge dispositions plus their one-time evidence receipt (#525)."""

    def append_retrieval_promotion(self, promotion: RetrievalPromotion) -> RetrievalPromotion:
        """Append once per (retrieval batch, profile), returning an identical retry."""
        ...

    def retrieval_promotion_for(
        self, retrieval_batch_id: str, profile_id: ProfileId
    ) -> RetrievalPromotion | None: ...

    def retrieval_promotions_for_batch(
        self, retrieval_batch_id: str
    ) -> tuple[RetrievalPromotion, ...]: ...

    def retrieval_promotions_for_rerun_batch(
        self, rerun_batch_id: str
    ) -> tuple[RetrievalPromotion, ...]: ...

    def record_evidence_promotion(
        self,
        promotion_id: str,
        *,
        promoted_at: datetime,
        evidence_record_ids: tuple[str, ...],
    ) -> RetrievalPromotion:
        """Record the evidence receipt once; a second call always refuses."""
        ...


@runtime_checkable
class PersonProfileLineageStore(Protocol):
    """Append-only profile lineage (ADR-0024 §1, issue #295 slice 2).

    A profile never moves. A repair supersedes it and instantiates a successor, and this is
    the durable, explicit link between the two. The surface is append-only in the schema —
    no ``UPDATE``, no ``DELETE``, no second supersession of the same profile — so a
    "correction" to a repair is another repair superseding forward, never a rewrite.

    Nothing in this protocol performs a repair. Slice 3 is what makes the guarded move; a
    lineage row written without one is a claim about a repair that did not happen.
    """

    def supersede_profile(self, record: ProfileSupersession) -> ProfileSupersession:
        """Append one lineage link, or return the identical row a retry already wrote.

        Replay is idempotence, not compensation (ADR-0024 §4): an exact-match retry returns
        the stored row, and a *different* claim about an already-superseded profile is
        refused. The successor must already be instantiated.
        """
        ...

    def supersession_for(self, profile_id: ProfileId) -> ProfileSupersession | None:
        """The link superseding this profile, or ``None`` while it is still live."""
        ...

    def supersessions_for_household(
        self, household: HouseholdId
    ) -> tuple[ProfileSupersession, ...]:
        """Every lineage row that supersedes a profile **of this household**, oldest first.

        The bulk form of :meth:`supersession_for`, and the read the whole cadence/bench
        population uses (issue #295 slice 5). Those consumers are household-scoped: they
        enumerate ``profiles_for_household`` and then ask, of each row, "is this still a
        live research subject, and if not, who carries its clock now?". One query answers
        both, deterministically ordered by ``superseded_profile_id``.

        Scoped by the **superseded** side on purpose. A row whose successor is in another
        household is still returned, because retiring this household's profile is what the
        row asserts; a row retiring *another* household's profile is not, because this
        household's profile set is not what it speaks about.

        This is a single-level read of the lineage edge, not a recursive walk, so it cannot
        truncate. A merge chain converges on one live tip and every retired member of it
        carries its own row, which is all a "who is due" or "who does this bench measure"
        question needs; :meth:`profile_lineage` remains the whole-chain read.
        """
        ...

    def profile_lineage(self, profile_id: ProfileId) -> tuple[ProfileId, ...]:
        """The whole chain containing this profile, oldest first, or ``()`` if unknown.

        A consumer of "this person's history" walks this rather than reading one profile
        row — the lineage walk ADR-0024's Consequences name as the most likely place for a
        future bug, and the reason slice 5 exists.

        **Raises rather than truncating.** The walk is bounded so it terminates without
        depending on an argument about which shapes the write guard excludes, and slice 5
        rules that reaching the bound is a bug worth failing loudly on rather than a long
        history worth answering partially: a truncated walk is precisely the input that
        makes a consumer read a live successor as never-researched. Both stores raise.
        """
        ...


@runtime_checkable
class HouseholdProjectionStore(Protocol):
    """Append-only materialized household projections; never a mutable cache."""

    def append_household_projection(
        self, projection: HouseholdProjection, *, computed_at: AwareDatetime
    ) -> HouseholdProjectionReceipt: ...

    def latest_household_projection(
        self, household: HouseholdId
    ) -> HouseholdProjectionReceipt | None: ...

    def household_projection(
        self, household: HouseholdId, projection_version: int
    ) -> HouseholdProjectionReceipt | None: ...


@runtime_checkable
class QueueWriter(Protocol):
    """``entry`` only. Applies the cooldown / stronger-entry-override rules' persistence."""

    def fire(self, event: CandidateEvent) -> None: ...


@runtime_checkable
class QueueReader(Protocol):
    """The durable candidate queue projection consumed by orchestration."""

    def queued_candidates(self) -> list[CandidateQueueRow]: ...


@runtime_checkable
class ResearchRunStore(Protocol):
    """``research`` only."""

    def persist(self, run: ResearchRunRecord) -> RunId:
        """Every run, whatever its outcome (Tech §3)."""
        ...

    def lookup(self, cache_key: str) -> ResearchRunRecord | None:
        """F3.15 — called before any model call."""
        ...

    def reserve_panel_slot(self, week_key: str, max_count: int) -> bool:
        """Atomically claim one durable panel allowance for an ISO week (F3.16)."""
        ...

    def latest_run(self, household: HouseholdId, call_site: CallSite) -> ResearchRunRecord | None:
        """The most recent persisted run for a household and call site.

        Household-scoped, so lineage is irrelevant to it (issue #295 slice 5): it asks when
        *this household* last ran a call site, and a repair never moves a run out of the
        household that performed it. The R4 rotation in ``cadence._rotation_slice`` is its
        consumer and is asking exactly that question.
        """
        ...

    def latest_profile_run(
        self, profile_id: ProfileId, call_site: CallSite
    ) -> ResearchRunRecord | None:
        """The most recent run for one explicit profile and call site.

        **Deliberately profile-local, and it stays that way** (issue #295 slice 5). ADR-0024
        §2 rules that run attribution does not move: ``research_run_profile_owner()`` requires
        a run's household to be its profile's household, so a lineage-walking version of this
        read would have to return runs belonging to another household and let a caller decide
        after the fact whether that was allowed. The walk belongs to the caller, which knows
        whether crossing a household boundary is legitimate for what it is answering — see
        ``mip_orchestrator.bridges._latest_run_through_lineage``, which walks and stays inside
        one household.
        """
        ...

    def get_run(self, run_id: RunId) -> ResearchRunRecord | None:
        """Read one persisted run by its durable identifier."""
        ...

    def research_runs_for_household(self, household: HouseholdId) -> tuple[ResearchRunRecord, ...]:
        """Read every persisted run for a household in stable run-id order.

        Unlike ``latest_run``, this includes older and fully quarantined runs which have
        no fact or evidence-record reference from which their identifiers could be found.
        """
        ...


@runtime_checkable
class EvidenceRecordStore(Protocol):
    """Repeatable research evidence, attached to a household and a claim category.

    ``research`` only, and deliberately narrow: append and read. There is no update, no
    delete and no resolve — a record is append-only (ADR-0021), and no method here can
    move a canonical slot, which is what keeps the scoring projection singleton while the
    evidence layer is repeatable.
    """

    def append_evidence_record(self, record: EvidenceRecord) -> EvidenceRecord:
        """Append one record. Idempotent for an identical record under the same derived
        identity; :class:`~mip_contracts.errors.EvidenceRecordImmutable` for a different
        one, because that would be a rewrite rather than an append."""
        ...

    def evidence_records_for(
        self, household: HouseholdId, *, category: ClaimCategory | None = None
    ) -> tuple[EvidenceRecord, ...]:
        """Every record for a household, oldest first, optionally narrowed to one
        category. Deterministically ordered so a dossier render is reproducible."""
        ...


@runtime_checkable
class FeatureMeasurementStore(Protocol):
    """Persisted #618 named-feature measurements (issue #618 S3).

    Append and read only, like :class:`EvidenceRecordStore`. Identity for an idempotent
    append is ``(household_id, person_id, feature_key, feature_version, computed_as_of)``;
    different content under that identity is
    :class:`~mip_contracts.errors.FeatureMeasurementImmutable` rather than a rewrite.
    """

    def append_feature_measurements(self, measurements: MeasurementSet) -> MeasurementSet:
        """Append every measurement in the set. Idempotent per-row; a row whose identity
        already exists with different content raises
        :class:`~mip_contracts.errors.FeatureMeasurementImmutable`."""
        ...

    def feature_measurements_for(
        self,
        household: HouseholdId,
        *,
        as_of: date | None = None,
        feature_version: int | None = None,
    ) -> MeasurementSet:
        """The measurement live for each ``(person_id, feature_key)`` at ``as_of`` (or the
        most recent, with ``as_of=None``), optionally narrowed to one ``feature_version``.
        See :func:`mip_contracts.features.select_live_measurements` for the selection
        rule both stores share."""
        ...


@runtime_checkable
class FeatureAdmissionStore(Protocol):
    """The #618/#622 automatic feature admission ledger (issue #618 S3 persistence).

    #622 owns the trial/adopt/rollback judgment; this is the durable, append-only,
    compare-and-set record of its effect. Two writers racing the same
    ``expected_sequence`` can only ever have one succeed.
    """

    def record_feature_admission(
        self, event: FeatureAdmissionEvent, *, expected_sequence: int
    ) -> FeatureAdmissionEvent:
        """Append one ledger entry if the ledger for ``event.feature_key`` is currently at
        ``expected_sequence``; otherwise raise
        :class:`~mip_contracts.errors.FeatureAdmissionConcurrentTransition`."""
        ...

    def feature_admission_events(self, feature_key: str) -> tuple[FeatureAdmissionEvent, ...]:
        """Every recorded transition for one feature_key, oldest first."""
        ...

    def current_feature_admissions(self) -> dict[str, FeatureAdmissionEvent]:
        """The latest ledger entry per feature_key, for every feature_key with history."""
        ...


@runtime_checkable
class ResearchRelationshipStore(Protocol):
    """Research-derived relationship edges (ADR-0020 Open Point 7, Option B).

    Append and read, and nothing else. The rows live in ``family_relationship_fact``
    alongside the first-party ones, but this protocol reaches only the research-origin
    half: :meth:`research_relationships_for` never returns a
    :class:`~mip_contracts.first_party.FamilyRelationshipFact`, and
    :meth:`~mip_contracts.first_party.FirstPartyStore.family_relationships` never returns a
    :class:`~mip_contracts.relationships.ResearchRelationshipFact`. The two origins are
    separate at the type level precisely so a consumer of one cannot silently start seeing
    the other — ADR-0020 Open Point 7's condition 4.

    There is no update and no delete: an edge is retired by appending a row that names it
    (ADR-0020 §6.3), and the table's immutability triggers refuse anything else.
    """

    def append_research_relationship(
        self, fact: ResearchRelationshipFact
    ) -> ResearchRelationshipFact:
        """Append one edge. Idempotent for an identical edge under the same derived
        identity; :class:`~mip_contracts.errors.ResearchRelationshipImmutable` for a
        different one."""
        ...

    def research_relationships_for(
        self, household: HouseholdId, *, include_superseded: bool = False
    ) -> tuple[ResearchRelationshipFact, ...]:
        """Every research-origin edge for a household, oldest first.

        Superseded edges are excluded by default: ADR-0020 §6.3 says a superseded edge
        stops feeding renders, aggregations and scoring, so the *default* read is the one
        that holds that rule and seeing the tombstones takes an explicit ask.
        """
        ...


@runtime_checkable
class EvidencePolicyStore(Protocol):
    """Append-only remap audit and the active undated-confidence policy."""

    def append_claim_remap_record(self, record: ClaimRemapRecord) -> ClaimRemapRecord: ...

    def claim_remap_records_for(self, run_id: RunId) -> tuple[ClaimRemapRecord, ...]: ...

    def undated_confidence_policy(self) -> UndatedConfidencePolicy: ...


@runtime_checkable
class ResearchRunReader(Protocol):
    """A **read**, for components that must not call into ``research`` (Architecture B.7).

    Additive at Phase 2 step 2.8. The enrichment planner targets Stage-2/3 spend on R1's
    footprint verdict (F3.9, Functional §3 "targeted by R1's verdict, not blind"), and it
    consumes that verdict as *data* — a row of ``research_run`` — rather than by calling
    the research component. One direction: ``enrichment`` reads the store; nothing reaches
    back the other way.
    """

    def latest_run(self, household: HouseholdId, call_site: CallSite) -> ResearchRunRecord | None:
        """The household's most recent run at a call site, or ``None``.

        ``None`` means "no such run", never "no footprint". Absence of a triage is a gap in
        the pipeline's coverage, not a statement about the person (FR8).
        """
        ...

    def get_run(self, run_id: RunId) -> ResearchRunRecord | None: ...


@runtime_checkable
class CallLogReader(Protocol):
    """The attributed read over ``call_log`` (issue #597 S3).

    ``cost_report()`` answers "everything, all time" and ``research_spend()`` rolls up in
    SQL by run. Neither answers "what did *these* runs and *these* renders actually cost",
    which is the question a release roll-up asks, and it is the question the two
    attribution columns landed for (#103 research runs, #186 renders).

    The two arguments are separate populations rather than one id list because the columns
    mean different things: ``research_run_id`` is a pre-dispatch correlation id that may
    name a run whose record never landed, while ``render_id`` is an enforced foreign key on
    a render that was committed before the reviewer was paid. A row carrying only
    ``render_id`` therefore attributes to the render and to nothing else — asking for its
    research runs must not return it, because no research run bought it.

    A read, and only a read: it computes no total, spends nothing, and reports the
    ``cost_source`` each row was written with rather than reconciling them.
    """

    def call_log_rows_for(
        self,
        *,
        research_run_ids: Sequence[RunId] = (),
        render_ids: Sequence[RenderId] = (),
    ) -> tuple[CallLogEntry, ...]:
        """Rows attributed to any named research run or any named render, in write order.

        Empty on both arguments returns no rows: "roll up nothing" is the honest answer to
        an empty question, and is never the whole log.
        """
        ...


@runtime_checkable
class EnrichCacheStore(Protocol):
    """``enrichment`` only (writer registry: ``enrich_cache`` → ``enrichment``).

    Additive at Phase 2 step 2.0 — the table has existed since migration 0001 and this is
    its first writer. The cache is what makes "never pay twice per season" (Core logic 2)
    enforceable rather than aspirational, so a **MISS caches too**: a source that had
    nothing on this household last week still has nothing today, and re-asking is the
    expensive way to learn that.
    """

    def write_enrich_cache(self, row: EnrichCacheRow) -> None: ...

    def read_enrich_cache(
        self, household: HouseholdId, field_name: str, source: str
    ) -> EnrichCacheRow | None:
        """The row, whatever its age. **TTL is the caller's judgement**, not the store's —
        the days live in ``AppConfig.ttls`` and a store that expired rows itself would put
        a config value inside the database (F3.2)."""
        ...


@runtime_checkable
class ResearchFlagsWriter(Protocol):
    """The research-owned household flag write boundary."""

    def set_research_flags(self, household: HouseholdId, flags: ResearchFlags) -> None: ...


@runtime_checkable
class HealthEventWriter(Protocol):
    """Redacted operational events for expected degradation paths."""

    def record_health_event(
        self,
        *,
        component: str,
        event_type: str,
        source: str,
        error_type: str,
        at: datetime,
    ) -> None: ...


@runtime_checkable
class TerritorialDeedStore(Protocol):
    """``ingest`` writes; ``entry`` reads.

    This is deliberately separate from ``FactWriter``: entity grantees have no lawful
    person/household attachment until entity resolution confirms one.
    """

    def write_territorial_deed(self, record: TerritorialDeedRecord) -> DeedId: ...

    def read_territorial_deeds(
        self, since: datetime | None = None
    ) -> list[TerritorialDeedRecord]: ...

    def update_household_geo(
        self, household: HouseholdId, *, municipality: str, geo_anchors: dict[str, object]
    ) -> None: ...


@runtime_checkable
class EntityRouteEvidenceStore(Protocol):
    """Sanitised route evidence written by enrichment and read by entity resolution."""

    def record_route_evidence(self, evidence: list[PersistedRouteEvidence]) -> None: ...

    def route_evidence_for(self, entity_name: str, route: str) -> list[PersistedRouteEvidence]: ...


@runtime_checkable
class RenderStore(Protocol):
    """The render state machine is enforced here. Delivery from anything but
    ``review_passed`` raises (the ``kind=alert`` path is excepted by policy, still audited)."""

    def create_draft(self, doc: RenderDoc, *, actor: str = "assembler") -> RenderId: ...

    def transition(
        self,
        render_id: RenderId,
        to: RenderStatus,
        by: str,
        *,
        code_gate_passed: bool = False,
        fallback_checksum: str | None = None,
    ) -> None: ...

    def render_doc(self, render_id: RenderId) -> RenderDoc: ...

    def render_status(self, render_id: RenderId) -> RenderStatus: ...

    def latest_digest_render_status(self) -> RenderStatus | None:
        """The persisted status of the most recently created digest, if any."""
        ...

    def record_review_verdict(self, render_id: RenderId, record: ReviewVerdictRecord) -> None: ...

    def review_verdict(self, render_id: RenderId) -> ReviewVerdictRecord | None: ...

    def delivered_digest(self, period: DateRange | RenderPeriod | str) -> RenderId | None:
        """The delivered digest for a typed period, cadence range, or legacy title key."""
        ...

    def record_render_rejection(self, render_id: RenderId, reasons: list[str]) -> None: ...

    def alert_gate_proof(self, render_id: RenderId) -> RenderGateProof | None: ...


@runtime_checkable
class DeliveryReceiptStore(Protocol):
    """Delivery-owned atomic claims and durable receipts."""

    def claim_delivery(
        self,
        delivery_key: str,
        *,
        render_id: RenderId,
        channel: str,
        event_id: EventId | None,
        now: datetime,
        lease_seconds: int,
    ) -> DeliveryClaim | None: ...

    def finish_delivery(
        self,
        delivery_key: str,
        claim_token: str,
        *,
        delivered_at: datetime,
        transport_message_id: str | None,
        latency_seconds: float | None,
        artifact_paths: tuple[str, ...] = (),
    ) -> DeliveryReceipt: ...

    def prepare_delivery(
        self, delivery_key: str, claim_token: str, manifest: DeliveryManifest
    ) -> None: ...

    def mark_delivery_accepted(
        self,
        delivery_key: str,
        claim_token: str,
        *,
        transport_message_id: str,
        accepted_at: datetime,
    ) -> None: ...

    def fail_delivery(
        self, delivery_key: str, claim_token: str, *, reason: str, retryable: bool, now: datetime
    ) -> None: ...

    def delivery_receipt(self, delivery_key: str) -> DeliveryReceipt | None: ...

    def delivery_claims_for_recovery(
        self, *, channel: str, now: datetime
    ) -> list[DeliveryClaim]: ...

    def release_delivery(
        self, delivery_key: str, claim_token: str, *, reason: str, now: datetime
    ) -> None: ...

    def list_uncertain_deliveries(self) -> list[DeliveryClaim]: ...

    def resolve_delivery(
        self, delivery_key: str, *, sent: bool, note: str = ""
    ) -> DeliveryClaim: ...

    def delivery_artifacts(self, render_id: RenderId, *, channel: str) -> tuple[str, ...]: ...


@runtime_checkable
class OutcomeStore(Protocol):
    def record_appearance(self, household: HouseholdId, render_id: RenderId, at: datetime) -> None:
        """Append-only (FR5). The system's job is timestamps, not advocacy."""
        ...

    def record_outcome(self, event: OutcomeEvent) -> None: ...

    def subscribed_households(self) -> list[HouseholdId]: ...

    def record_outreach(self, correction: Correction) -> str: ...

    def outreach_for(self, render_id: RenderId) -> list[OutreachLogEntry]: ...

    def recent_digest_ranked_row_counts(self, limit: int) -> list[int]: ...

    def rejection_records(self, since: datetime | None = None) -> list[RejectionRecord]: ...

    # Phase 8.5: immutable interpretations of canonical CRM facts.  No CRM mutation or
    # parallel sales-state write appears on this protocol.
    def persist_behavior_mapping(
        self, mapping: BehaviorMappingVersion
    ) -> BehaviorMappingVersion: ...

    def rate_decision(self, decision_id: str) -> RateDecision | None: ...

    def rate_decisions(
        self,
        *,
        source_id: str | None = None,
        evidence_scope: EvidenceScope | None = None,
        mapping_version: str | None = None,
    ) -> tuple[RateDecision, ...]: ...

    def record_outcome_appearance(self, appearance: OutcomeAppearance) -> OutcomeAppearance: ...

    def outcome_appearance(self, appearance_id: str) -> OutcomeAppearance | None: ...

    def behavior_transitions(
        self,
        *,
        source_id: str | None = None,
        evidence_scope: EvidenceScope | None = None,
        mapping_version: str | None = None,
    ) -> tuple[BehaviorTransition, ...]: ...

    def outcome_quarantines(
        self,
        *,
        source_id: str | None = None,
        evidence_scope: EvidenceScope | None = None,
        mapping_version: str | None = None,
    ) -> tuple[OutcomeQuarantine, ...]: ...

    def folios(self) -> tuple[FolioProjection, ...]: ...

    def pretour_requests(self, *, current_only: bool = True) -> tuple[PreTourRequest, ...]: ...

    def complete_rate_outcome_sync(
        self,
        *,
        source_id: str,
        evidence_scope: EvidenceScope,
        origin_class: OriginClass,
        mapping_version: str,
        cutoff: datetime,
        decisions: tuple[RateDecision, ...],
        transitions: tuple[BehaviorTransition, ...],
        quarantines: tuple[OutcomeQuarantine, ...],
        folio_entries: tuple[FolioEntry, ...],
        pretour_requests: tuple[PreTourRequest, ...],
    ) -> None: ...


@runtime_checkable
class DialStore(Protocol):
    def set(self, dial: str, value: float | bool, reason: str) -> None: ...

    def get(self, dial: str) -> DialValue | None: ...

    # Phase 5.4: the operator health surface needs every persisted tuning and daemon row,
    # including namespaced panel/fastlane dials that cannot be enumerated from DialName.
    def list_dials(self) -> list[DialValue]: ...


@runtime_checkable
class RunStateReader(Protocol):
    """The global read for cadence recency; run-state writes stay orchestrator-owned."""

    # Phase 5.4: ``run_state_for`` is a single-record resumability seam. Status needs an
    # additive all-row read to report cadence across fresh processes.
    def run_state_rows(self) -> list[RunStateRow]: ...


@runtime_checkable
class TransactionalStore(Protocol):
    """A store unit-of-work context manager.

    Postgres yields the store while its database transaction is open. Test stores expose
    the same boundary and roll back the in-memory state if the block raises.
    """

    def transaction(self) -> AbstractContextManager[object]: ...


@runtime_checkable
class SnapshotReader(Protocol):
    def snapshot(self, household: HouseholdId, as_of: datetime | None = None) -> HouseholdSnapshot:
        """``as_of`` walks supersession history — the backtest's point-in-time query."""
        ...


@runtime_checkable
class ActivationReader(Protocol):
    """Read-only projection over append-only Phase 8.1 activation history."""

    def activation_target_identity(self) -> tuple[str, str, int | None] | None:
        """Non-secret database/endpoint identity, or ``None`` for process-local stores."""
        ...

    def activation_principal_posture(self) -> ActivationPrincipalPosture | None:
        """Non-secret principal identity and fail-closed runtime/activation posture."""
        ...

    def activation_history_durable(self) -> bool:
        """Whether activation history survives this process and may be used operationally."""
        ...

    def activation_operation(self, capability: CapabilityKey) -> AbstractContextManager[None]:
        """Serialize authorization plus one effect against activation changes."""
        ...

    def activation_gate_evidence(
        self, capability: CapabilityKey
    ) -> tuple[ActivationGateEvidence, ...]: ...

    def latest_activation_gate_evidence(
        self, capability: CapabilityKey, gate: ActivationGateKind
    ) -> ActivationGateEvidence | None: ...

    def activation_transitions(
        self, capability: CapabilityKey
    ) -> tuple[ActivationTransition, ...]: ...

    def latest_activation_transition(
        self, capability: CapabilityKey
    ) -> ActivationTransition | None: ...


@runtime_checkable
class ActivationWriter(Protocol):
    """Append-only writes; transition requests compare their expected prior state."""

    def require_activation_operator(self) -> None:
        """Refuse unless the store is using the dedicated activation mutation authority."""
        ...

    def append_activation_gate_evidence(
        self, request: ActivationGateEvidenceRequest
    ) -> ActivationGateEvidence: ...

    def append_activation_transition(
        self, request: ActivationTransitionRequest
    ) -> ActivationTransition: ...


@runtime_checkable
class ActivationStore(ActivationReader, ActivationWriter, Protocol):
    """Promotable store capability; kept separate until both implementations land."""


@runtime_checkable
class ActivationRequirementReader(Protocol):
    """Read-side contract for scoped requirement observations and source-use terms."""

    def requirement_observations(
        self, capability: CapabilityKey
    ) -> tuple[RequirementPredicateResult, ...]: ...

    def latest_requirement_observation(
        self, capability: CapabilityKey, kind: RequirementPredicateKind
    ) -> RequirementPredicateResult | None: ...

    def source_use_terms(self, capability: CapabilityKey) -> tuple[SourceUseTerms, ...]: ...

    def latest_source_use_terms(self, capability: CapabilityKey) -> SourceUseTerms | None: ...


@runtime_checkable
class ActivationRequirementWriter(Protocol):
    """Append-side contract implemented durably by the S4 persistence slice."""

    def append_requirement_observation(
        self, result: RequirementPredicateResult
    ) -> RequirementPredicateResult: ...

    def append_source_use_terms(self, terms: SourceUseTerms) -> SourceUseTerms: ...


@runtime_checkable
class ActivationRequirementStore(
    ActivationRequirementReader, ActivationRequirementWriter, Protocol
):
    """Scoped activation-fact store, separate until both implementations land in S4."""


@runtime_checkable
class HouseholdReader(Protocol):
    """The enumerated folio read used by deterministic cross-folio instruments."""

    # Phase 5.2: DOS and hypothesis-index routes must inspect already-stored public facts
    # across households. This additive read exposes no new write surface or raw address.
    def list_households(self) -> list[HouseholdId]: ...


class HouseholdFacts(BaseModel):
    """Read model of household facts for stratified release cohort selection (#597 S2)."""

    model_config = ConfigDict(frozen=True)

    household_id: HouseholdId
    profile_count: int = 0
    research_runs_count: int = 0
    identity_status: IdentityStatus | str | None = None
    evidence_count: int = 0
    undated_count: int = 0
    property_address_present: bool = False
    typed_contact_fields: tuple[str, ...] = ()
    relationship_records_count: int = 0
    education_records_count: int = 0
    conflict_count: int = 0
    correction_count: int = 0

    @property
    def is_ambiguous(self) -> bool:
        return self.identity_status == IdentityStatus.AMBIGUOUS or (
            self.identity_status is not None and "ambiguous" in str(self.identity_status).lower()
        )

    @property
    def research_runs(self) -> int:
        return self.research_runs_count

    @property
    def property_address(self) -> bool:
        return self.property_address_present

    @property
    def has_property_address(self) -> bool:
        return self.property_address_present

    @property
    def has_typed_contact(self) -> bool:
        return bool(self.typed_contact_fields)

    @property
    def relationship_education_count(self) -> int:
        return self.relationship_records_count + self.education_records_count

    @property
    def has_conflicts(self) -> bool:
        return self.conflict_count > 0

    @property
    def conflicting(self) -> bool:
        return self.conflict_count > 0

    @property
    def has_corrections(self) -> bool:
        return self.correction_count > 0

    @property
    def correction_history(self) -> int:
        return self.correction_count

    def __getitem__(self, item: str) -> Any:
        return getattr(self, item)


@runtime_checkable
class ReleaseFactsReader(Protocol):
    """The stratified release cohort facts read model (#597 S2)."""

    def household_facts_for_release(
        self, household: HouseholdId | None = None
    ) -> list[HouseholdFacts]: ...


@runtime_checkable
class EventStore(Protocol):
    """``watch`` + ``fastlane``."""

    def record(self, event: WatchEvent, *, actor: str = "watch") -> EventId: ...

    def events_for_digest(self) -> list[WatchEvent]: ...


@runtime_checkable
class WatchStore(Protocol):
    """Watch-owned raw-hit and match persistence (writer registry C.2)."""

    def record_raw_hit(self, hit: RawHit, *, actor: str = "watch") -> bool: ...

    def held_raw_hits(self) -> tuple[RawHit, ...]:
        """Historical raw hits stamped by the retired classifier, in stable ID order."""
        ...

    def matches_for_hit(self, hit_id: HitId) -> tuple[Match, ...]:
        """Persisted match decisions for one immutable raw-hit row."""
        ...

    def record_match(self, match: Match, *, actor: str = "watch") -> None: ...

    def possible_matches(self) -> list[Match]: ...

    # Phase 5.4: the bucket depth alone hides ageing operational work. This intentionally
    # exposes only a match plus its arrival time, never the raw public hit body.
    def operator_bucket(self) -> list[WatchOperatorItem]: ...


@runtime_checkable
class MonitorStore(Protocol):
    """Durable monitor-cycle and household-schedule persistence."""

    def record_monitor_cycle(
        self, receipt: MonitorCycleReceipt, *, actor: str = "watch"
    ) -> MonitorCycleReceipt: ...

    def complete_monitor_cycle(
        self, receipt: MonitorCycleReceipt, *, actor: str = "watch"
    ) -> MonitorCycleReceipt: ...

    def monitor_cycles(self, limit: int) -> tuple[MonitorCycleReceipt, ...]: ...

    def checkpoint_monitor_subject(
        self,
        checkpoint: MonitorSubjectResultCheckpoint,
        schedule: MonitorSubjectSchedule,
        *,
        actor: str = "watch",
    ) -> MonitorSubjectResultCheckpoint: ...

    def monitor_subject_results(
        self, cycle_id: str
    ) -> tuple[MonitorSubjectResultCheckpoint, ...]: ...

    def upsert_monitor_schedule(
        self, schedule: MonitorSubjectSchedule, *, actor: str = "watch"
    ) -> MonitorSubjectSchedule: ...

    def monitor_schedule(self, feed_id: str) -> tuple[MonitorSubjectSchedule, ...]: ...

    def monitor_due(
        self, feed_id: str, now: datetime, limit: int
    ) -> tuple[MonitorSubjectSchedule, ...]: ...


@runtime_checkable
class FastlaneProcessingStore(Protocol):
    """Fastlane's durable completion/lease surface, distinct from raw-hit ingestion."""

    def ensure_fastlane_pending(self, dedupe_hash: str, *, now: datetime) -> None: ...

    def claim_fastlane_hit(
        self, dedupe_hash: str, *, now: datetime, lease_seconds: int
    ) -> FastlaneProcessingClaim | None: ...

    def finish_fastlane_hit(
        self,
        dedupe_hash: str,
        claim_token: str,
        state: str,
        *,
        reason: str = "",
        now: datetime,
    ) -> None: ...

    def fastlane_processing(self, dedupe_hash: str) -> FastlaneProcessingClaim | None: ...


@runtime_checkable
class FastlaneHealthStore(Protocol):
    """Only the fastlane daemon may write its own liveness/SLA health row."""

    def record_fastlane_heartbeat(self, *, at: datetime, actor: str = "fastlane") -> None: ...

    def record_fastlane_sla_breach(
        self, *, reason: str, at: datetime, actor: str = "fastlane"
    ) -> None: ...

    def record_fastlane_latency(
        self, *, latency_seconds: float, at: datetime, actor: str = "fastlane"
    ) -> None: ...

    def fastlane_health(self) -> FastlaneHealthRecord: ...


@runtime_checkable
class GraphStore(Protocol):
    """``graph`` only; atomic swap per rebuild."""

    def replace_edges(self, edges: list[GraphEdge]) -> None: ...


@runtime_checkable
class GraphCoreStore(Protocol):
    """Phase 8.6 durable graph substrate. ``graph`` writes; everything else reads.

    ``commit_graph_rebuild`` is the only write door. It swaps the current edge set,
    appends the retired edges to immutable history with their expiry reason, records the
    receipt and refreshes the flat ``graph_edge`` projection the household snapshot
    already reads — atomically, so a reader during a rebuild sees the prior consistent
    version and never a half-written set.

    Two refusals are structural rather than advisory: committing without holding the
    lease raises :class:`~mip_contracts.errors.GraphRebuildNotLeased`, and a
    production-scoped ``rfid_copresence`` edge raises
    :class:`~mip_contracts.errors.CoPresenceGateClosed` unless every ``access_rfid``
    activation gate currently holds affirmative evidence and the capability is active.
    In PostgreSQL the second refusal lives inside the database function, so raw SQL
    cannot walk around it.
    """

    def graph_rebuild_lease(self, *, rebuild_version: str) -> AbstractContextManager[None]:
        """Exactly one owner per rebuild; a concurrent claimant is refused, not queued."""
        ...

    def commit_graph_rebuild(
        self,
        *,
        edges: list[GraphCoreEdge],
        receipt: GraphRebuildReceipt,
        expiry_reason: GraphExpiryReason = GraphExpiryReason.superseded_by_rebuild,
    ) -> GraphRebuildReceipt: ...

    def current_graph_edges(self, *, scope: EvidenceScope | None = None) -> list[GraphCoreEdge]: ...

    def graph_edges_for(
        self, household: HouseholdId, *, scope: EvidenceScope | None = None
    ) -> list[GraphCoreEdge]: ...

    def expired_graph_edges(self) -> list[ExpiredGraphEdge]: ...

    def graph_rebuild_receipts(self) -> list[GraphRebuildReceipt]: ...

    def copresence_capability_active(self) -> bool:
        """``access_rfid`` is ``active`` **and** every required gate is affirmative."""
        ...


@runtime_checkable
class AffiliationPathReader(Protocol):
    """Read-side of the #257 temporal affiliation paths.

    Deliberately read-only and deliberately **not** part of the composite
    :class:`Store`: the rebuild/commit surface, its lease and its history are #257 S4's,
    and a reader published ahead of them lets #450 and #618 compile against the shape
    without either store growing a half-written write path.

    A path is a *possible* connection derived from two sourced affiliation edges. It is
    never a relationship, and nothing in this protocol returns one.
    """

    def affiliation_paths_for(self, household: HouseholdId) -> tuple[AffiliationPath, ...]:
        """Paths whose subject belongs to ``household``, in store order."""
        ...

    def affiliation_rebuild_receipts(self) -> tuple[AffiliationRebuildReceipt, ...]:
        """Every recorded rebuild, oldest first."""
        ...


@runtime_checkable
class GraphEdgeReader(Protocol):
    """The read half of the graph substrate, for a render surface (issue #450).

    ``GraphCoreStore`` is the writer's protocol and carries the lease, the commit door and
    the receipts. A render surface needs none of that: it needs one household's incident
    edges and the answer to "is the co-presence capability actually on?", because a
    co-presence edge that survived into storage still must not reach a reader while the
    gates are shut. Declaring the narrow reader separately means the assembler can depend
    on exactly what it uses, and cannot reach the commit door by accident.
    """

    def graph_edges_for(
        self, household: HouseholdId, *, scope: EvidenceScope | None = None
    ) -> list[GraphCoreEdge]: ...

    def copresence_capability_active(self) -> bool:
        """``access_rfid`` is ``active`` **and** every required gate is affirmative."""
        ...


@runtime_checkable
class FirstPartyRelationshipReader(Protocol):
    """First-party family relationships and the assignment that grounds their endpoints.

    A :class:`~mip_contracts.first_party.FamilyRelationshipFact` names *subject nodes*, not
    people. Turning one into a connection therefore needs the product assignment in both
    directions: ``first_party_assignment`` forwards, and ``subject_nodes_for_person``
    backwards. A node with no assignment is skipped and counted (``endpoint_unresolvable``)
    — never resolved by name, and never guessed, which is the wrong-person rail.
    """

    def family_relationships(self, subject_node_id: str) -> tuple[FamilyRelationshipFact, ...]: ...

    def first_party_assignment(
        self, subject_node_id: str
    ) -> FirstPartySubjectAssignment | None: ...

    def subject_nodes_for_person(self, person_id: PersonId) -> tuple[str, ...]:
        """Every subject node currently assigned to ``person_id``, in a stable order."""
        ...


@runtime_checkable
class ScoreStore(Protocol):
    """``scoring`` only."""

    def record_score(self, row: ScoreRow) -> None: ...

    def record_assessment(self, assessment: HouseholdAssessment, score_row: ScoreRow) -> None: ...


@runtime_checkable
class ScoreReader(Protocol):
    """The persisted score rows for one household, in store order."""

    def scores_for(self, household: HouseholdId) -> list[ScoreRow]: ...

    def assessments_for(self, household: HouseholdId) -> list[HouseholdAssessment]: ...

    def latest_assessment(self, household: HouseholdId) -> HouseholdAssessment | None: ...


@runtime_checkable
class AnchorIndexStore(Protocol):
    """``watch`` writes, ``fastlane`` reads (Architecture C.15)."""

    def replace_anchor_index(self, rows: list[AnchorIndexRow]) -> IndexStamp: ...

    def read_anchor_index(self) -> tuple[list[AnchorIndexRow], IndexStamp | None]: ...


@runtime_checkable
class FeedCertificationStore(Protocol):
    """Append-only Phase 8.8 certification, replay, timing, and SMTP-drill evidence."""

    def append_feed_certification(self, pack: FeedCertificationPack) -> None: ...
    def feed_certifications(self, feed_id: str) -> list[FeedCertificationPack]: ...
    def append_recorded_feed_observation(self, row: RecordedFeedObservation) -> bool: ...
    def recorded_feed_observations(self, replay_id: str) -> list[RecordedFeedObservation]: ...
    def recorded_feed_revisions(self, feed_id: str) -> list[RecordedFeedObservation]: ...
    def append_feed_timing_sample(self, sample: FeedTimingSample) -> bool: ...
    def feed_timing_samples(self, feed_id: str) -> list[FeedTimingSample]: ...
    def append_feed_quality_report(self, report: FeedQualityReport) -> None: ...
    def feed_quality_reports(self, feed_id: str) -> list[FeedQualityReport]: ...
    def begin_smtp_drill(self, attempt: SmtpDrillAttempt) -> SmtpDrillAttempt: ...
    def smtp_drill_send_operation(
        self, drill_id: str, claim_token: str
    ) -> AbstractContextManager[object]: ...
    def finish_smtp_drill(
        self, result: SmtpDrillResult, *, send_claim_token: str | None = None
    ) -> SmtpDrillResult: ...
    def smtp_drill_results(self) -> list[tuple[SmtpDrillAttempt, SmtpDrillResult | None]]: ...


@runtime_checkable
class ReleaseDrillReader(Protocol):
    """Read back recorded operational drill receipts for release evidence (#597 S4).

    The reader never filters by outcome: a ``failed`` drill is evidence, and evidence that
    only ever shows successes is not evidence. ``kind_prefix`` narrows by ``drill_kind``
    prefix only, so one release family (``review-outage-``) can be published without
    hiding the rest.
    """

    def drill_receipts(self, *, kind_prefix: str | None = None) -> list[DrillReceipt]: ...


@runtime_checkable
class FactReader(Protocol):
    def facts_for(self, household: HouseholdId, as_of: datetime | None = None) -> list[Fact]: ...

    def facts_for_person(self, person: PersonId) -> list[Fact]: ...


@runtime_checkable
class IdentitySpineStore(Protocol):
    """Phase 7.4 identity source-linkage, hold, and evidence surfaces.

    The mutable identity fields are intentionally split by authority: source-id refreshes
    may update a source's own person, while name/municipality attachment may fill blanks
    only.  Stores own the enforcement; ingest owns when to ask for each operation.
    """

    def record_source_ref(self, person_id: PersonId, ref: SourceRecordRef) -> None: ...

    def source_refs_for(self, person_id: PersonId) -> list[SourceRecordRef]: ...

    def person_for_source(
        self, source_kind: IdentitySourceKind, upstream_id: str
    ) -> PersonId | None: ...

    def record_identity_hold(self, hold: IdentityHold) -> None: ...

    def open_identity_holds(self) -> list[IdentityHold]: ...

    def record_merge_decision(self, decision: MergeDecision) -> None: ...

    def merge_decisions_for(self, person_id: PersonId) -> list[MergeDecision]: ...

    def person_by_id(self, person_id: PersonId) -> Person | None: ...

    def people_for_name_municipality(self, name: str, municipality: str) -> list[Person]: ...

    def add_person(self, person: Person) -> PersonId: ...

    def update_person_from_source(self, person: Person) -> None: ...

    def fill_person_identity_blanks(self, person: Person) -> None: ...

    def effective_household_for_person(self, person_id: PersonId) -> HouseholdId | None:
        """Resolve a person's current household through any identity repair overlays."""
        ...

    def link_fact_source_refs(self, fact_id: FactId, refs: list[SourceRecordRef]) -> None:
        """Append source provenance used by a future operator split; never overwrite facts."""
        ...

    def record_research_identity_subject(self, person_id: PersonId, subject: str) -> None:
        """Record the confirmed research subject used to refuse unsafe operator merges."""
        ...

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
        """Merge two people, optionally moving a profile (ADR-0024, issue #295 slice 3).

        ``disposition_ref`` is the whole of the profile-aware opt-in. Omitted, this is the
        pre-slice-3 repair down to the byte, refusal message included: a repair naming any
        profiled household is refused. Supplied, it must name a first-party record or a
        written operator disposition — ADR-0023 §2 rules that web research never
        instantiates a profile and ADR-0024 §4 that it therefore never moves one — and the
        tombstoned person's profile is superseded by the surviving person's, which is
        instantiated on the ``operator`` basis at a deterministic id if they do not hold
        one already.
        """
        ...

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
        """Split named sources onto a new person, optionally profiling them.

        ``disposition_ref`` behaves exactly as it does for ``repair_merge``, with one
        asymmetry ADR-0024 did not anticipate and the baseline rules on: a split
        supersedes **nothing**. Its source person stays live in the source household holding
        every un-moved record, and ``person_profile_person_once`` forbids replacing their
        profile, so superseding it would freeze a person who did not move. The successor is
        a new ``operator`` profile in the destination household, born ``not_yet_researched``
        and parked at the next ADR-0017 window — never queued, because ADR-0024 §6.2 rules
        that a repair spends nothing at the moment it runs.
        """
        ...


@runtime_checkable
class Store(
    ActivationStore,
    SourceChassisStore,
    OperationalStore,
    FirstPartyStore,
    FactWriter,
    FactReader,
    SlotResolver,
    PersonProfileStore,
    ResearchAnchorStore,
    RetrievalPromotionStore,
    PersonProfileLineageStore,
    HouseholdProjectionStore,
    QueueWriter,
    QueueReader,
    BootstrapResearchBatchStore,
    ResearchRunStore,
    ResearchRunReader,
    CallLogReader,
    EvidenceRecordStore,
    FeatureMeasurementStore,
    FeatureAdmissionStore,
    ResearchRelationshipStore,
    ResearchFlagsWriter,
    EnrichCacheStore,
    HealthEventWriter,
    TerritorialDeedStore,
    EntityRouteEvidenceStore,
    RenderStore,
    DeliveryReceiptStore,
    OutcomeStore,
    DialStore,
    RunStateReader,
    TransactionalStore,
    SnapshotReader,
    HouseholdReader,
    ReleaseFactsReader,
    EventStore,
    WatchStore,
    FastlaneProcessingStore,
    FastlaneHealthStore,
    GraphStore,
    ScoreStore,
    ScoreReader,
    AnchorIndexStore,
    IdentitySpineStore,
    FeedCertificationStore,
    Protocol,
):
    """The composite surface. Implementations (Postgres, ``InMemoryStore``) are conformance
    tested against the *same* invariant suite so other agents can unit-test real invariant
    behaviour without Postgres (Architecture E.3)."""


#: The writer registry (Architecture C.2). Data, so a new writer is a visible, deliberate
#: contracts-level change — that friction is the point.
WRITER_REGISTRY: dict[str, str] = {
    "captured_artifact": "ingest",
    "source_profile": "ingest",
    "source_mapping_proposal": "ingest",
    "source_mapping_approval": "ingest",
    "source_replay": "ingest",
    "source_observation": "ingest",
    "source_quarantine": "ingest",
    "source_checkpoint": "ingest",
    "operational_stage_success": "orchestrator",
    "operational_supervision_heartbeat": "orchestrator",
    "operational_alert_evaluation": "orchestrator",
    "operational_drill_receipt": "orchestrator",
    "first_party_source_registration": "ingest",
    "canonical_mapping_binding": "ingest",
    "canonical_binding_approval": "ingest",
    "canonical_first_party_event": "ingest",
    "canonical_event_revision": "ingest",
    "detector_policy": "entry",
    "detector_decision": "entry",
    "candidate_admission": "entry",
    "activation_gate_evidence": "orchestrator",
    "activation_transition": "orchestrator",
    "candidate_queue": "entry",
    "run_state": "orchestrator",
    "bootstrap_research_batch": "orchestrator",
    "bootstrap_research_batch_profile": "orchestrator",
    "bootstrap_research_attempt": "orchestrator",
    "bootstrap_research_attempt_result": "orchestrator",
    "retrieval_promotion": "orchestrator",
    "enrich_cache": "enrichment",
    "entity_route_evidence": "enrichment",
    "fact:non_research": "enrichment",
    "fact:llm_research": "research",
    "slot:non_research": "enrichment",
    "slot:research": "research",
    "research_run": "research",
    "research_claim": "research",
    "research_evidence_record": "research",
    # The research-origin half of ``family_relationship_fact`` (ADR-0020 OP7). The
    # first-party half has no entry because no component writes it: those rows are derived
    # inside the database by the baseline's canonical-revision trigger, which is exactly the
    # guarded ingress this widening had to leave intact.
    "family_relationship_fact:research": "research",
    "score": "scoring",
    "graph_edge": "graph",
    "fact:entity": "entity_resolution",
    "render:draft": "assembler",
    "render:alert": "fastlane",
    "delivery_receipt": "delivery",
    "raw_hit": "watch",
    "fastlane_processing": "fastlane",
    "fastlane_health": "fastlane",
    "feed_certification": "watch",
    "recorded_feed_observation": "watch",
    "feed_timing_sample": "watch+fastlane+delivery",
    "feed_quality_report": "watch",
    "smtp_drill": "operator",
    "match": "watch",
    "anchor_index": "watch",
    "event": "watch+fastlane",
    "outcome": "outcomes",
    "outreach_log": "outcomes",
    "dial": "outcomes",
    "person.kind:handoff": "outcomes",
    "person": "ingest",
    "household": "ingest",
    "fact:club": "ingest",
    "fact:operator_seed": "ingest",
    "source_record": "ingest",
    # The operator repair CLI owns only these transition/evidence sub-surfaces; ingest
    # remains the owner of first-observation person/hold/decision records above them.
    "person.identity_tombstone": "orchestrator",
    "fact_source_record": "ingest",
    "source_record_assignment": "orchestrator",
    "identity_fact_assignment": "orchestrator",
    "identity_slot_assignment": "orchestrator",
    "research_identity_subject": "research",
    "identity_hold": "ingest",
    "identity_hold.close": "orchestrator",
    "merge_decision": "ingest",
    "merge_decision:operator_repair": "orchestrator",
    "vault": "ingest",
    "territorial_deed": "ingest",
    "evaluation_subject": "workbench",
    "evaluation_seed_revision": "workbench",
    "evaluation_experiment": "workbench",
    "evaluation_experiment_membership": "workbench",
    "evaluation_comparison": "workbench",
    "evaluation_comparison_membership": "workbench",
    "evaluation_rubric_version": "workbench",
    "evaluation_feedback": "workbench",
    "evaluation_correction_link": "workbench",
    "evaluation_correction_intent": "workbench",
    "evaluation_quality_cohort": "workbench",
    "evaluation_quality_cohort_membership": "workbench",
    "evaluation_quality_metric": "workbench",
    "evaluation_golden_case_link": "workbench",
    "evaluation_run": "orchestrator",
    "evaluation_job": "orchestrator",
    "evaluation_job_event": "orchestrator",
    "evaluation_execution_lease": "orchestrator",
    "evaluation_stage_event": "orchestrator",
    "evaluation_artifact_lineage": "orchestrator",
    "evaluation_provider_call": "llm",
    "audit": "store",
}

#: The render state machine (Tech §6). Any transition outside this map raises
#: :class:`~mip_contracts.errors.IllegalRenderTransition`.
RENDER_TRANSITIONS: dict[RenderStatus, tuple[RenderStatus, ...]] = {
    RenderStatus.draft: (RenderStatus.review_pending,),
    RenderStatus.review_pending: (
        RenderStatus.review_passed,
        RenderStatus.review_passed_fallback,
        RenderStatus.review_held,
        RenderStatus.draft,
    ),
    RenderStatus.review_passed: (RenderStatus.delivered,),
    RenderStatus.review_passed_fallback: (RenderStatus.delivered,),
    RenderStatus.review_held: (RenderStatus.review_pending, RenderStatus.dismissed),
    RenderStatus.delivered: (RenderStatus.actioned, RenderStatus.dismissed),
    RenderStatus.actioned: (),
    RenderStatus.dismissed: (),
}

#: The stores cannot import ``gates`` without violating the dependency graph. They retain
#: this exact actor plus durable gate identity/version for the one sanctioned alert bypass.
ALERT_CODE_GATE_ACTOR = "check_alert_render"
FACTUAL_FALLBACK_ACTOR = "factual_fallback_gate"
ALERT_CODE_GATE_KIND = "alert_render_evidence"
ALERT_CODE_GATE_VERSION = "1"

__all__ = [
    "RENDER_TRANSITIONS",
    "ALERT_CODE_GATE_ACTOR",
    "FACTUAL_FALLBACK_ACTOR",
    "ALERT_CODE_GATE_KIND",
    "ALERT_CODE_GATE_VERSION",
    "WRITER_REGISTRY",
    "ActivationReader",
    "ActivationRequirementReader",
    "ActivationRequirementStore",
    "ActivationRequirementWriter",
    "ActivationStore",
    "ActivationWriter",
    "AffiliationPathReader",
    "AnchorIndexStore",
    "BootstrapResearchBatchStore",
    "DialStore",
    "DeliveryReceiptStore",
    "EntityRouteEvidenceStore",
    "EnrichCacheStore",
    "EventStore",
    "EvidenceRecordStore",
    "EvidencePolicyStore",
    "FactReader",
    "FactWriter",
    "FeatureAdmissionStore",
    "FeatureMeasurementStore",
    "IdentitySpineStore",
    "MonitorStore",
    "GraphStore",
    "FastlaneProcessingStore",
    "FastlaneHealthStore",
    "FeedCertificationStore",
    "HouseholdFacts",
    "HouseholdReader",
    "OutcomeStore",
    "OperationalStore",
    "QueueReader",
    "QueueWriter",
    "ReleaseFactsReader",
    "RenderStore",
    "ResearchFlagsWriter",
    "ResearchAnchorStore",
    "RetrievalPromotionStore",
    "RunStateReader",
    "ResearchRelationshipStore",
    "ResearchRunReader",
    "ResearchRunStore",
    "ScoreStore",
    "ScoreReader",
    "SourceChassisStore",
    "SlotResolver",
    "SnapshotReader",
    "Store",
    "TerritorialDeedStore",
    "TransactionalStore",
]
