"""Every cross-component enum (Architecture C.1).

Structural rules encoded here rather than documented:

* :class:`ResearchClaimState` contains only CONFIRMED and CONTRADICTED — the research
  pass cannot establish absence (FR8, Core rail 1), so ABSENT is unrepresentable at the
  type level rather than merely forbidden.
* :class:`Disambiguator` is a *closed* set. An untyped bag is how spend or a folio note
  eventually travels (F9.10 / Tech §3).
* :class:`DateStatus` distinguishes "the page carries no date" (``undated``, admitted at
  capped confidence) from a missing date field (a broken run, hard-rejected — F3.18).
"""

from __future__ import annotations

from enum import StrEnum


class CapabilityKind(StrEnum):
    """Closed external capability families governed by the Phase 8.1 control plane."""

    patron_crm = "patron_crm"
    retail_ticketing = "retail_ticketing"
    pms = "pms"
    paid_vendor = "paid_vendor"
    access_rfid = "access_rfid"
    watch_feed = "watch_feed"
    incident_feed = "incident_feed"
    new_flow_delivery = "new_flow_delivery"


class TimeBasis(StrEnum):
    """How the monitor obtained an observation's displayed time."""

    published_stated = "published_stated"
    source_dated_day = "source_dated_day"
    first_seen_only = "first_seen_only"


class AgeLabel(StrEnum):
    """Closed rendering label for the age of a monitor observation."""

    same_day = "same_day"
    within_week = "within_week"
    late = "late"
    time_unknown = "time_unknown"


class DevelopmentClass(StrEnum):
    """Closed delivery class for monitor-produced events."""

    ordinary = "ordinary"
    urgent = "urgent"


class MonitorRoute(StrEnum):
    """Research routes the current-provider monitor may invoke."""

    R4 = "R4"
    RETRIEVAL = "RETRIEVAL"
    R4_THEN_RETRIEVAL = "R4_THEN_RETRIEVAL"


class ActivationState(StrEnum):
    """A capability's desired or explicitly applied operating state."""

    disabled = "disabled"
    capture_only = "capture_only"
    fixture = "fixture"
    shadow = "shadow"
    active = "active"


class CapabilityState(StrEnum):
    """Observed state derived from configuration, requirements, and runtime health."""

    unconfigured = "unconfigured"
    disabled = "disabled"
    pending = "pending"
    active = "active"
    suspended = "suspended"
    degraded = "degraded"


class TransitionTrigger(StrEnum):
    """Fact class that caused an observed capability-state transition."""

    operator = "operator"
    config = "config"
    requirement = "requirement"
    failure = "failure"
    recovery = "recovery"


class FingerprintInputKind(StrEnum):
    """Closed dependency classes admitted to a capability fingerprint."""

    config_subtree = "config_subtree"
    credential_ref = "credential_ref"
    identity_map_version = "identity_map_version"
    schema_version = "schema_version"
    source_contract_ref = "source_contract_ref"
    recipient_set = "recipient_set"
    route_policy_version = "route_policy_version"
    dependency_version = "dependency_version"


class RequirementPredicateKind(StrEnum):
    """Concrete facts from which capability readiness is derived."""

    source_configured = "source_configured"
    credential_present = "credential_present"
    source_contract_recorded = "source_contract_recorded"
    identity_map_available = "identity_map_available"
    schema_version_supported = "schema_version_supported"
    recipient_allowed = "recipient_allowed"
    source_use_terms_recorded = "source_use_terms_recorded"
    execution_receipt_recent = "execution_receipt_recent"


class CommercialBasis(StrEnum):
    """Recorded commercial basis for use of one external source."""

    subscription = "subscription"
    per_call = "per_call"
    included = "included"
    none_required = "none_required"
    unknown = "unknown"


class ActivationGateKind(StrEnum):
    """Independent evidence gates; there is intentionally no global go flag."""

    source_contract = "source_contract"
    identity_map = "identity_map"
    permitted_use = "permitted_use"
    commercial_classification = "commercial_classification"
    data_granularity_retention = "data_granularity_retention"
    privacy_basis = "privacy_basis"
    feed_approval = "feed_approval"
    mailbox_ownership = "mailbox_ownership"


class ProductionEffect(StrEnum):
    """Production mutations from which every non-active capability is isolated."""

    queue = "queue"
    slot_resolution = "slot_resolution"
    score = "score"
    render = "render"
    delivery = "delivery"


class SourceStaleness(StrEnum):
    """Readiness health when no source probe is permitted by the reporting path."""

    unknown = "unknown"
    never_succeeded = "never_succeeded"
    fresh = "fresh"
    stale = "stale"


class SlotState(StrEnum):
    """The four states of a signal slot (Functional §4)."""

    CONFIRMED = "CONFIRMED"
    ABSENT = "ABSENT"
    UNKNOWN = "UNKNOWN"
    CONTRADICTED = "CONTRADICTED"


class ResolvedBy(StrEnum):
    """How a slot was *first* resolved (F4.9)."""

    deterministic = "deterministic"
    research = "research"


class IdentityStatus(StrEnum):
    """Identity outcome of a research run (FR9, F3.12).

    ``AMBIGUOUS`` halts and parks; ``NOT_FOUND`` lowers completeness and stays in
    rotation. Conflating the two parks households for being private.
    """

    CONFIRMED = "CONFIRMED"
    AMBIGUOUS = "AMBIGUOUS"
    NOT_FOUND = "NOT_FOUND"


class FootprintVerdict(StrEnum):
    """R1 triage output (F3.9). ``none_found`` is a completeness statement, never a negative."""

    substantial = "substantial"
    thin = "thin"
    none_found = "none_found"
    ambiguous = "ambiguous"


class LightScoreVerdict(StrEnum):
    """Stage-1 light-score output (Tech §6 job 1, Phase 2 step 2.7).

    Two values, and neither of them is "reject". ``hold`` says the resolved picture is too
    thin to advance *this run* — a completeness statement about the record, not a judgement
    about the person (FR4: a low-completeness screen failure defers, never discards). What
    the orchestrator does with it — cut or route — is per-stage config (Phase 2 step 2.9).
    """

    advance = "advance"
    hold = "hold"


class RunOutcome(StrEnum):
    """Operational outcome of a research run (Tech §2)."""

    completed = "completed"
    truncated = "truncated"
    refused = "refused"
    exhausted = "exhausted"
    error = "error"


class ReviewState(StrEnum):
    pending = "pending"
    passed = "passed"
    rejected = "rejected"


class CallSite(StrEnum):
    """Research-run provenance sites.

    R1–R4 are model-routed call sites. ``RETRIEVAL`` is a persisted Parallel audit run
    and is deliberately absent from every LLM routing table (issue #525).
    """

    R1 = "R1"
    R2 = "R2"
    R3 = "R3"
    R4 = "R4"
    RETRIEVAL = "RETRIEVAL"


class RunKind(StrEnum):
    """Panel persistence (Tech §6)."""

    single = "single"
    panel_member = "panel_member"
    panel_synthesis = "panel_synthesis"


class SourceKind(StrEnum):
    """Provenance class of a fact (Tech §2).

    ``operator_seed`` is the MVP additive entry: the manual seed inlet (MVP §5.1).
    """

    club_export = "club_export"
    enrichment = "enrichment"
    person_research = "person_research"
    llm_research = "llm_research"
    watch = "watch"
    handoff = "handoff"
    operator_seed = "operator_seed"


class IdentitySourceKind(StrEnum):
    """Closed upstream record classes for the identity spine.

    CRM/retail are named now so future imports do not need to reopen the persisted contract;
    no adapter for either source exists in this phase.
    """

    manual_seed = "manual_seed"
    territorial_deed = "territorial_deed"
    parcel = "parcel"
    crm = "crm"
    retail = "retail"


class MergeDecisionMethod(StrEnum):
    exact_source_id = "exact_source_id"
    name_municipality = "name_municipality"
    operator = "operator"


class Sensitivity(StrEnum):
    """Fact sensitivity labels; ``dnt`` is retained only for backward reads."""

    none = "none"
    health = "health"
    distress = "distress"
    death = "death"
    #: Retired member retained for backward reads. New writes never assign it (#616).
    dnt = "dnt"


class MemberFollowerSignalCategory(StrEnum):
    """Presentation category for a meaningful development involving a known household.

    Category is deliberately independent from priority: a sensitive signal is not
    necessarily time-critical, and an informational signal may still be promoted when
    its timing matters.
    """

    celebratory = "celebratory"
    informational = "informational"
    sensitive = "sensitive"


class RenderKind(StrEnum):
    dossier = "dossier"
    pretour_dossier = "pretour_dossier"
    digest = "digest"
    flag = "flag"
    milestone = "milestone"
    awareness = "awareness"
    alert = "alert"


class RenderStatus(StrEnum):
    """The render state machine (Tech §6). Nothing surfaces without ``review_passed``."""

    draft = "draft"
    review_pending = "review_pending"
    review_passed = "review_passed"
    review_passed_fallback = "review_passed_fallback"
    review_held = "review_held"
    delivered = "delivered"
    actioned = "actioned"
    dismissed = "dismissed"


class EntryKind(StrEnum):
    """How a household entered the candidate pool (Functional §2).

    ``manual_seed`` is the MVP additive entry: the operator's escape hatch, and the
    MVP's only inlet (MVP §2 / §5.1).
    """

    inbound_lead = "inbound_lead"
    copresence_tie = "copresence_tie"
    tied_passholder = "tied_passholder"
    premium_ticket = "premium_ticket"
    season_pass = "season_pass"
    territorial = "territorial"
    lodging = "lodging"
    lapsed_reactivated = "lapsed_reactivated"
    manual_seed = "manual_seed"
    succession = "succession"


class SignalFamily(StrEnum):
    """The five signal families (Functional §4). Tier A needs >= 3 evidenced."""

    capacity = "capacity"
    engagement = "engagement"
    affinity = "affinity"
    intent = "intent"
    life_stage = "life_stage"


class Tier(StrEnum):
    A = "A"
    B = "B"
    C = "C"
    watch = "watch"


class Quadrant(StrEnum):
    """Evidence-strength x picture-completeness routing (Functional §4)."""

    promising_thin = "promising_thin"
    strong = "strong"
    unknown = "unknown"
    looked_not_there = "looked_not_there"


class EntityTier(StrEnum):
    """Only ``confirmed`` carries a household binding (F3.8)."""

    confirmed = "confirmed"
    probable = "probable"
    unresolved = "unresolved"


class Disambiguator(StrEnum):
    """Closed set — the only non-identifying hints that may ride in a ResearchSeed (F9.10)."""

    has_children = "has_children"
    second_home_owner = "second_home_owner"
    frequent_visitor = "frequent_visitor"
    employer_hint = "employer_hint"
    alma_mater_hint = "alma_mater_hint"
    prior_business_hint = "prior_business_hint"


class SeedIdentityAttribute(StrEnum):
    """Closed operator-identity vocabulary allowed to feed a research seed.

    Name and person kind remain typed :class:`Person` fields. These values are the only
    fact-backed fallbacks the persisted snapshot may expose to the closed ``ResearchSeed``
    projection (Issue #235 I235-02/I235-03; ``street_address`` added by ADR-0029, issue
    #589; contact, birth date and aliases by #616).
    """

    municipality = "municipality"
    age_band = "age_band"
    spouse_name = "spouse_name"
    occupation_hint = "occupation_hint"
    disambiguators = "disambiguators"
    street_address = "street_address"
    phone = "phone"
    email = "email"
    birth_date = "birth_date"
    aliases = "aliases"


class DateStatus(StrEnum):
    """``undated`` is an admitted state; a missing field is a broken run."""

    dated = "dated"
    undated = "undated"


class ResearchClaimState(StrEnum):
    """State a research claim may carry (`12` §4).

    ABSENT is deliberately **not** a member. The research pass can produce CONFIRMED or
    CONTRADICTED or nothing; "we could not find it" is UNKNOWN at the slot, written by
    nobody. This is Core rail 1 made unrepresentable (FR8).
    """

    CONFIRMED = "CONFIRMED"
    CONTRADICTED = "CONTRADICTED"


class ClaimCategory(StrEnum):
    """The closed research target categories (`12` §3/§4).

    ``education`` and ``contact`` map to **no canonical slot at all**,
    and that is by design rather than by oversight: education is repeatable, sourced,
    non-scoring evidence about a profiled adult, and a slot for it would be a score that
    only #259 may grant (ADR-0022 §7). Before the category existed an education claim died
    in quarantine for having no compatible slot — the exact Issue #239 failure mode — which
    is why the category had to be added rather than an existing one borrowed.
    """

    career = "career"
    capacity = "capacity"
    regional = "regional"
    affiliation = "affiliation"
    life_stage = "life_stage"
    family = "family"
    public_profile = "public_profile"
    education = "education"
    contact = "contact"
    sourced_staff_note = "sourced_staff_note"


#: Categories that deliberately map to no canonical slot and therefore resolve none. A
#: claim in one of these is retained as an evidence record rather than quarantined for a
#: missing slot: the slot is absent by design, so its absence is not a defect in the claim
#: (issue #256 §2.1). Held as data so the mapper and the slot inventory read one list.
NON_SLOT_CLAIM_CATEGORIES: frozenset[ClaimCategory] = frozenset(
    {ClaimCategory.education, ClaimCategory.contact, ClaimCategory.sourced_staff_note}
)


class ClaimConfidence(StrEnum):
    high = "high"
    medium = "medium"
    low = "low"


class PersonKind(StrEnum):
    member = "member"
    household_member = "household_member"
    prospect = "prospect"
    candidate = "candidate"


class PersonStatus(StrEnum):
    active = "active"
    lapsed = "lapsed"


class ConnectorTier(StrEnum):
    """Note: ``research`` is deliberately **not** here — the research pass has its own
    protocol and its own tier (Tech §3)."""

    internal = "internal"
    public = "public"
    paid_append = "paid_append"
    person_research = "person_research"
    wealth = "wealth"


class Completeness(StrEnum):
    """Per-source declaration deciding ABSENT vs UNKNOWN (Functional §4, Tech §2)."""

    complete = "complete"
    unestablished = "unestablished"


class StageSemantics(StrEnum):
    """FR2: not every stage is a cut. Stage 1.5 routes."""

    cut = "cut"
    route = "route"


class StageStatus(StrEnum):
    advanced = "advanced"
    cut = "cut"
    deferred = "deferred"
    held_budget = "held_budget"
    error = "error"


class TaskKind(StrEnum):
    """Typed AI task kinds routed by ``LLMService`` (Tech §6)."""

    light_score = "light_score"
    research_r1 = "research_r1"
    research_r2 = "research_r2"
    research_r2_panel = "research_r2_panel"
    research_r3 = "research_r3"
    research_r4 = "research_r4"
    research_review = "research_review"
    dossier_prose = "dossier_prose"
    render_review = "render_review"


# Evaluation workbench vocabulary.  These are closed rather than free strings because
# the workbench must display every terminal complement honestly.
class EvaluationRunMode(StrEnum):
    full = "full"
    reuse = "reuse"
    replicate = "replicate"
    rerender = "rerender"
    replay = "replay"


class EvaluationProfile(StrEnum):
    """The only profiles exposed by the evaluation application boundary.

    ``medium`` deliberately differs from the checked-in configuration key ``mid``.  The
    mapping belongs to the application profile catalog, never to a browser string or an
    environment variable.
    """

    low = "low"
    medium = "medium"
    high = "high"


class LLMExecutionKind(StrEnum):
    """Operator-visible transport choice for one immutable evaluation run."""

    remote = "remote"
    local = "local"


class EvaluationRunState(StrEnum):
    created = "created"
    queued = "queued"
    leased = "leased"
    running = "running"
    completed = "completed"
    completed_degraded = "completed_degraded"
    parked = "parked"
    held_budget = "held_budget"
    ambiguous = "ambiguous"
    not_found = "not_found"
    rejected = "rejected"
    cancelled = "cancelled"
    attention_required = "attention_required"
    failed = "failed"
    archived = "archived"


class EvaluationJobState(StrEnum):
    queued = "queued"
    leased = "leased"
    running = "running"
    cancelled = "cancelled"
    completed = "completed"
    completed_degraded = "completed_degraded"
    parked = "parked"
    held_budget = "held_budget"
    attention_required = "attention_required"
    failed = "failed"


class EvaluationStageState(StrEnum):
    pending = "pending"
    running = "running"
    completed = "completed"
    advanced = "advanced"
    deferred = "deferred"
    cut = "cut"
    held_budget = "held_budget"
    rejected = "rejected"
    skipped = "skipped"
    cancelled = "cancelled"
    failed = "failed"
    provider_outcome_unknown = "provider_outcome_unknown"


class CacheOutcome(StrEnum):
    miss = "miss"
    hit = "hit"
    inherited = "inherited"
    bypassed = "bypassed"
    unavailable = "unavailable"


class ProviderCallOutcome(StrEnum):
    intended = "intended"
    completed = "completed"
    refused = "refused"
    schema_error = "schema_error"
    pre_dispatch_failed = "pre_dispatch_failed"
    failed = "failed"
    provider_outcome_unknown = "provider_outcome_unknown"


class FeedbackScope(StrEnum):
    run = "run"
    comparison = "comparison"
    claim = "claim"
    stage = "stage"
    section = "section"


class FeedbackLabel(StrEnum):
    accurate = "accurate"
    inaccurate = "inaccurate"
    unsupported = "unsupported"
    wrong_identity = "wrong_identity"
    stale = "stale"
    sensitive = "sensitive"
    preferred = "preferred"
    not_preferred = "not_preferred"
    useful_new = "useful_new"
    correct_known = "correct_known"
    irrelevant = "irrelevant"


class ArtifactKind(StrEnum):
    dossier = "dossier"
    render = "render"
    evidence = "evidence"
    export = "export"
    replay = "replay"


class DerivationKind(StrEnum):
    retry = "retry"
    correction = "correction"
    rerender = "rerender"
    replay = "replay"
    replicate = "replicate"


class TieKind(StrEnum):
    """How a tie was detected. Note this is *not* a relationship type (F5.3)."""

    copresence = "copresence"
    neighbor = "neighbor"
    employer = "employer"
    party = "party"


class AnchorKind(StrEnum):
    """Folio anchor classes for the watch loop / fast lane (Architecture C.15)."""

    employer = "employer"
    office_geo = "office_geo"
    residence_geo = "residence_geo"
    affiliation = "affiliation"
    name_variant = "name_variant"


class EventKind(StrEnum):
    """Watch-loop routing classes (F6.3) plus the fast lane's incident (F6.4)."""

    milestone = "milestone"
    quiet_prospect = "quiet_prospect"
    awareness = "awareness"
    incident = "incident"


class MatchState(StrEnum):
    possible = "possible"
    confirmed = "confirmed"
    rejected = "rejected"


class FastlaneProcessingState(StrEnum):
    """Durable incident-processing states; raw ingestion is deliberately separate."""

    pending = "pending"
    processing = "processing"
    delivered = "delivered"
    operator_bucketed = "operator_bucketed"
    gate_rejected = "gate_rejected"
    source_defect = "source_defect"
    unmatched = "unmatched"


class OutcomeKind(StrEnum):
    """Read from the CRM, never written to it (F8.4)."""

    contacted = "contacted"
    toured = "toured"
    converted = "converted"
    declined = "declined"


class Disposition(StrEnum):
    actioned = "actioned"
    dismissed = "dismissed"
    corrected = "corrected"


class DossierEmphasis(StrEnum):
    """One dossier family, two emphases (F6.2)."""

    discovery = "discovery"
    pretour = "pretour"


class SentenceKind(StrEnum):
    claim = "claim"
    gap = "gap"
    boilerplate = "boilerplate"


class SeedKind(StrEnum):
    """``mip seed`` target (MVP §5.1). ``member`` seeds an exemplar, fires no queue event."""

    candidate = "candidate"
    member = "member"


class DialName(StrEnum):
    """Runtime dials (F8.7, F2.7)."""

    surfacing_bar = "surfacing_bar"
    crm_completeness_established = "crm_completeness_established"


class FieldOutcome(StrEnum):
    """What the enrichment waterfall did about one field, for the per-field provider log
    (F3.1). Additive at Phase 2 step 2.0.

    ``degraded`` is the F3.7 state and the reason this enum exists at all: a transport
    failure is *not* a MISS and *not* a zero — it is a field the system tried to answer and
    could not, which lowers completeness and says so in the log.
    """

    resolved = "resolved"
    absent = "absent"
    unknown = "unknown"
    degraded = "degraded"
    skipped = "skipped"


class TTLClass(StrEnum):
    """Cache TTL classes (F3.2)."""

    wealth = "wealth"
    identity = "identity"
    social = "social"
    employment = "employment"
    property = "property"
    behavior = "behavior"
    research_standing = "research_standing"
    research_in_motion = "research_in_motion"


__all__ = [
    "NON_SLOT_CLAIM_CATEGORIES",
    "ActivationGateKind",
    "ActivationState",
    "AnchorKind",
    "CallSite",
    "CapabilityState",
    "CapabilityKind",
    "ClaimCategory",
    "ClaimConfidence",
    "Completeness",
    "CommercialBasis",
    "ConnectorTier",
    "DateStatus",
    "DialName",
    "Disambiguator",
    "Disposition",
    "DossierEmphasis",
    "EntityTier",
    "EntryKind",
    "EventKind",
    "FieldOutcome",
    "FootprintVerdict",
    "FingerprintInputKind",
    "IdentityStatus",
    "LightScoreVerdict",
    "LLMExecutionKind",
    "MatchState",
    "MemberFollowerSignalCategory",
    "OutcomeKind",
    "PersonKind",
    "PersonStatus",
    "ProductionEffect",
    "Quadrant",
    "RenderKind",
    "RenderStatus",
    "RequirementPredicateKind",
    "ResearchClaimState",
    "ResolvedBy",
    "ReviewState",
    "RunKind",
    "RunOutcome",
    "SeedIdentityAttribute",
    "SeedKind",
    "SentenceKind",
    "Sensitivity",
    "SignalFamily",
    "SlotState",
    "SourceKind",
    "SourceStaleness",
    "StageSemantics",
    "StageStatus",
    "TTLClass",
    "TaskKind",
    "Tier",
    "TieKind",
    "TransitionTrigger",
]
