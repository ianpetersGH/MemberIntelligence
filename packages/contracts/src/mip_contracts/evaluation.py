"""Phase 6 evaluation-workbench contracts (Architecture C.17).

This module is deliberately data/protocol only.  The workbench owns seed, experiment and
feedback authorship; the orchestrator owns execution lifecycle; store implementations make
the immutable and state-transition rules durable.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import date, datetime
from typing import Annotated, Any, Literal, Protocol, cast, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .birth_date import BirthDatePrecision
from .contact import ContactAnchor
from .enums import (
    ArtifactKind,
    CacheOutcome,
    DerivationKind,
    Disambiguator,
    EvaluationJobState,
    EvaluationProfile,
    EvaluationRunMode,
    EvaluationRunState,
    EvaluationStageState,
    FeedbackLabel,
    FeedbackScope,
    LLMExecutionKind,
    ProviderCallOutcome,
    SlotState,
    TaskKind,
)
from .evidence import EvidenceRecord
from .ids import (
    EvaluationCohortId,
    EvaluationComparisonId,
    EvaluationJobEventId,
    EvaluationJobId,
    EvaluationRunId,
    EvaluationStageEventId,
    EvaluationSubjectId,
    ExperimentId,
    FeedbackId,
    GoldenCaseId,
    HouseholdId,
    ModelRef,
    Money,
    PersonId,
    ProviderCallId,
    RenderId,
    RubricVersionId,
    RunId,
    SeedRevisionId,
)
from .outcomes import Correction
from .research import AttributedContextItem, ResearchSeed
from .slots import SlotSpec


class BooleanAssertionValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["boolean"] = "boolean"
    value: bool


class TextAssertionValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["text"] = "text"
    value: str = Field(min_length=1, max_length=1_000)


class ChoiceAssertionValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["choice"] = "choice"
    value: str = Field(min_length=1)


class DateAssertionValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["date"] = "date"
    value: date


class BandAssertionValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["band"] = "band"
    value: str = Field(min_length=1)


AssertionValue = Annotated[
    BooleanAssertionValue
    | TextAssertionValue
    | ChoiceAssertionValue
    | DateAssertionValue
    | BandAssertionValue,
    Field(discriminator="kind"),
]


class OperatorAssertionProvenance(BaseModel):
    """Local provenance for one explicit slot decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal["operator"] = "operator"
    as_of: date | None = None
    checked_at: date | None = None
    reference: str | None = Field(default=None, max_length=500)
    note: str | None = Field(default=None, max_length=1_000)
    verified_absence: bool = False


class EvaluationSubject(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_id: EvaluationSubjectId
    display_name: str = Field(min_length=1, max_length=200)
    created_at: datetime | None = None
    archived_at: datetime | None = None


class EvaluationAssertion(BaseModel):
    """One inventory-bound, explicit operator decision for a signal slot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slot: str = Field(min_length=1)
    state: SlotState
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    value: AssertionValue | None = None
    provenance: OperatorAssertionProvenance = Field(default_factory=OperatorAssertionProvenance)
    applicable: bool = True

    @model_validator(mode="after")
    def _not_applicable_is_explicit(self) -> EvaluationAssertion:
        if not self.applicable and self.state is not SlotState.UNKNOWN:
            raise ValueError("a not-applicable slot must retain UNKNOWN state")
        if (not self.applicable or self.state is SlotState.UNKNOWN) and self.value is not None:
            raise ValueError("unknown or not-applicable decisions cannot carry a value")
        if self.applicable and self.state is not SlotState.UNKNOWN and self.value is None:
            raise ValueError("resolved operator decisions require a typed supporting value")
        if self.state is SlotState.ABSENT and (
            not self.provenance.verified_absence or self.provenance.checked_at is None
        ):
            raise ValueError("ABSENT requires verified_absence and a checked_at date")
        return self


def validate_evaluation_assertions(
    assertions: tuple[EvaluationAssertion, ...], inventory: tuple[SlotSpec, ...]
) -> None:
    """Validate a total set of decisions against one immutable inventory version."""

    specs = {spec.slot_name: spec for spec in inventory}
    names = [row.slot for row in assertions]
    if len(names) != len(set(names)):
        raise ValueError(
            "each configured slot requires exactly one decision; duplicates are forbidden"
        )
    unknown = sorted(set(names) - set(specs))
    if unknown:
        raise ValueError(f"unknown configured slot(s): {unknown}")
    missing = sorted(set(specs) - set(names))
    if missing:
        raise ValueError(f"each configured slot requires an explicit decision; missing: {missing}")
    for row in assertions:
        spec = specs[row.slot]
        assert spec.ui is not None
        if row.state not in spec.ui.allowed_states:
            raise ValueError(f"{row.slot} does not allow state {row.state.value}")
        if not row.applicable and not spec.ui.allows_not_applicable:
            raise ValueError(f"{row.slot} does not allow not_applicable")
        if not spec.ui.confidence_allowed and row.confidence != 0.7:
            raise ValueError(f"{row.slot} does not accept confidence")
        if row.value is None:
            continue
        expected = spec.ui.value_schema.kind
        if row.value.kind != expected:
            raise ValueError(f"{row.slot} requires a {expected!r} value, got {row.value.kind!r}")
        allowed = getattr(spec.ui.value_schema, "choices", ())
        if allowed and row.value.value not in allowed:
            raise ValueError(f"{row.slot} value must be one of {list(allowed)}")


def unknown_evaluation_assertions(
    inventory: tuple[SlotSpec, ...],
) -> tuple[EvaluationAssertion, ...]:
    """Build explicit UNKNOWN decisions for trusted callers and test fixtures."""

    return tuple(
        EvaluationAssertion(slot=spec.slot_name, state=SlotState.UNKNOWN) for spec in inventory
    )


class SeedIdentity(BaseModel):
    """The only identity material from which the existing closed ResearchSeed is derived."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=200)
    spouse_name: str | None = Field(default=None, max_length=200)
    municipality: str = Field(min_length=1, max_length=120)
    age_band: str = Field(min_length=1, max_length=80)
    occupation_hint: str | None = Field(default=None, max_length=200)
    disambiguators: tuple[Disambiguator, ...] = ()
    street_address: str | None = Field(default=None, max_length=200)
    birth_date: date | None = None
    birth_date_precision: BirthDatePrecision | None = None
    contact_anchors: tuple[ContactAnchor, ...] = ()
    aliases: tuple[str, ...] = ()
    attributed_context: tuple[AttributedContextItem, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _default_explicit_birth_date_to_exact(cls, data: Any) -> Any:
        if (
            isinstance(data, dict)
            and data.get("birth_date") is not None
            and data.get("birth_date_precision") is None
        ):
            return {**data, "birth_date_precision": BirthDatePrecision.exact}
        return data

    @model_validator(mode="after")
    def _closed_research_identity(self) -> SeedIdentity:
        # ResearchSeed owns the shared municipality shape validation.
        ResearchSeed(
            self.name,
            self.spouse_name,
            self.municipality,
            self.age_band,
            self.occupation_hint,
            self.disambiguators,
            street_address=self.street_address,
            birth_date=self.birth_date,
            birth_date_precision=self.birth_date_precision,
            contact_anchors=self.contact_anchors,
            aliases=self.aliases,
            attributed_context=self.attributed_context,
        )
        if len(set(self.disambiguators)) != len(self.disambiguators):
            raise ValueError("disambiguators must be unique")
        return self


class SeedRevision(BaseModel):
    """An immutable, content-addressed source for an evaluation sandbox."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    revision_id: SeedRevisionId
    subject_id: EvaluationSubjectId
    version: int = Field(ge=1)
    identity: SeedIdentity
    assertions: tuple[EvaluationAssertion, ...] = ()
    research_seed: ResearchSeed
    research_seed_json: str
    content_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    candidate_effect_id: str | None = Field(default=None, min_length=1, max_length=255)
    supersedes_seed_revision_id: SeedRevisionId | None = None
    created_at: datetime | None = None
    created_by: str = "operator"

    @model_validator(mode="after")
    def _canonical_content_is_self_authenticating(self) -> SeedRevision:
        canonical_seed = canonical_research_seed_json(self.research_seed)
        if self.research_seed_json != canonical_seed:
            raise ValueError("research_seed_json must be the canonical ResearchSeed serialization")
        expected = seed_revision_content_hash(
            identity=self.identity,
            assertions=self.assertions,
            research_seed=self.research_seed,
            candidate_effect_id=self.candidate_effect_id,
        )
        if self.content_hash != expected:
            raise ValueError("seed revision content_hash does not match canonical content")
        return self


def canonical_research_seed_json(seed: ResearchSeed) -> str:
    return json.dumps(seed.canonical_dict(), sort_keys=True, separators=(",", ":"))


def seed_revision_content_hash(
    *,
    identity: SeedIdentity,
    assertions: tuple[EvaluationAssertion, ...],
    research_seed: ResearchSeed,
    candidate_effect_id: str | None = None,
) -> str:
    identity_document = identity.model_dump(mode="json")
    for new_field in (
        "birth_date",
        "birth_date_precision",
        "contact_anchors",
        "aliases",
        "attributed_context",
    ):
        if identity_document[new_field] in (None, []):
            del identity_document[new_field]
    content = {
        "identity": identity_document,
        "assertions": [item.model_dump(mode="json") for item in assertions],
        "research_seed": json.loads(canonical_research_seed_json(research_seed)),
    }
    if candidate_effect_id is not None:
        content["candidate_effect_id"] = candidate_effect_id
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class EvaluationExperiment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    experiment_id: ExperimentId
    subject_id: EvaluationSubjectId
    title: str = Field(min_length=1, max_length=240)
    hypothesis: str = Field(default="", max_length=2_000)
    notes: str = Field(default="", max_length=5_000)
    comparison_controls: tuple[str, ...] = ()
    created_at: datetime | None = None


class EvaluationExperimentMembership(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    experiment_id: ExperimentId
    run_id: EvaluationRunId
    added_at: datetime | None = None


class EvaluationSandbox(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: EvaluationRunId
    person_id: PersonId
    household_id: HouseholdId
    materialized_at: datetime | None = None


class ResolvedRoute(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task: TaskKind
    chain: tuple[ModelRef, ...] = Field(min_length=1)
    gateway: str | None = None
    search_backend: str | None = None
    reasoning_effort: dict[ModelRef, str] = Field(default_factory=dict)
    panel_members: tuple[ModelRef, ...] = ()


class ProviderPrice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input_per_mtok: Money = Money(0)
    output_per_mtok: Money = Money(0)
    per_search: Money = Money(0)
    high_context_threshold_tokens: int | None = Field(default=None, gt=0)
    high_context_input_per_mtok: Money | None = None
    high_context_output_per_mtok: Money | None = None

    @model_validator(mode="after")
    def _high_context_tier_is_complete(self) -> ProviderPrice:
        tier = (
            self.high_context_threshold_tokens,
            self.high_context_input_per_mtok,
            self.high_context_output_per_mtok,
        )
        if any(value is not None for value in tier) and not all(
            value is not None for value in tier
        ):
            raise ValueError("high-context pricing requires a threshold and both token rates")
        return self


class EvaluationModePlan(BaseModel):
    """Persisted collaborator truth for one run mode."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: EvaluationRunMode
    creates_sandbox: bool
    runs_research: bool
    reuses_research: bool
    runs_scoring: bool
    runs_render: bool
    allows_provider_calls: bool
    allows_adversarial_review: bool
    forces_fresh_cache_generation: bool


class EvaluationModeResult(BaseModel):
    """Typed output of reuse, re-render, or deterministic replay execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: EvaluationRunMode
    source_run_id: EvaluationRunId
    sandbox: EvaluationSandbox | None = None
    inherited_research_run_ids: tuple[RunId, ...] = ()
    artifact_ids: tuple[str, ...] = ()
    loaded_values: dict[str, Any] = Field(default_factory=dict)
    recomputed_values: dict[str, Any] = Field(default_factory=dict)
    source_versions: dict[str, str] = Field(default_factory=dict)
    current_versions: dict[str, str] = Field(default_factory=dict)
    inherited_cost: Money = Money(0)


class EvaluationExecutionSnapshot(BaseModel):
    """All execution controls frozen before queueing; no worker consults environment later."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: str = Field(min_length=1)
    execution: LLMExecutionKind = LLMExecutionKind.remote
    snapshot_version: Literal["phase6-v2"] = "phase6-v2"
    seed_hash: str = Field(default="0" * 64, pattern=r"^[a-f0-9]{64}$")
    slot_metadata_version: str = "phase6-slots-v1"
    routes: tuple[ResolvedRoute, ...]
    config_json: str
    config_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    prompt_versions: dict[str, str] = Field(default_factory=dict)
    prompt_hashes: dict[str, str] = Field(default_factory=dict)
    price_snapshot: dict[ModelRef, ProviderPrice] = Field(default_factory=dict)
    pricing_version: str = "unmaterialized"
    score_version: str
    reason_registry_version: str = "unmaterialized"
    code_version: str
    schema_version: str
    cache_generation: str
    cache_policy: str = "normal"
    eligible_reused_artifact_ids: tuple[str, ...] = ()
    mode_truth: dict[str, bool] = Field(default_factory=dict)
    mode_plan: EvaluationModePlan = Field(
        default_factory=lambda: EvaluationModePlan(
            mode=EvaluationRunMode.full,
            creates_sandbox=True,
            runs_research=True,
            reuses_research=False,
            runs_scoring=True,
            runs_render=True,
            allows_provider_calls=True,
            allows_adversarial_review=True,
            forces_fresh_cache_generation=False,
        )
    )
    expected_cost_low: Money = Money(0)
    expected_cost_high: Money = Money(0)
    budget_reservation: Money = Money(0)
    hard_ceiling: Money = Money(0)
    artifact_policy: str = "local-only"
    local_only: bool = True

    @model_validator(mode="after")
    def _local_only_is_not_optional(self) -> EvaluationExecutionSnapshot:
        if not self.local_only:
            raise ValueError("evaluation snapshots are always local-only")
        tasks = [route.task for route in self.routes]
        if len(tasks) != len(set(tasks)):
            raise ValueError("an execution snapshot has one resolved route per task")
        if not (Money(0) <= self.expected_cost_low <= self.expected_cost_high <= self.hard_ceiling):
            raise ValueError("expected cost range must be nonnegative and within the hard ceiling")
        if not (Money(0) <= self.budget_reservation <= self.hard_ceiling):
            raise ValueError("budget reservation must be nonnegative and within the hard ceiling")
        return self


class EvaluationExecutionContext(BaseModel):
    """Explicit per-job context handed through runner and stage contracts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: EvaluationRunId
    sandbox_person_id: PersonId | None = None
    sandbox_household_id: HouseholdId | None = None
    stage_attempt: int = Field(default=1, ge=1)
    snapshot: EvaluationExecutionSnapshot
    research_seed: ResearchSeed | None = None


class EvaluationRun(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: EvaluationRunId
    seed_revision_id: SeedRevisionId
    experiment_id: ExperimentId | None = None
    mode: EvaluationRunMode
    state: EvaluationRunState = EvaluationRunState.created
    snapshot: EvaluationExecutionSnapshot
    sandbox: EvaluationSandbox | None = None
    retry_of: EvaluationRunId | None = None
    derived_from: EvaluationRunId | None = None
    derivation: DerivationKind | None = None
    preflight_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    # The request hash is the second half of the durable queue idempotency key.  It is
    # optional for legacy rows written before Phase 7.7; new queue commands always set it.
    request_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    failure_reason: str | None = None
    created_at: datetime | None = None
    archived_at: datetime | None = None


class EvaluationJob(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    job_id: EvaluationJobId
    run_id: EvaluationRunId
    state: EvaluationJobState = EvaluationJobState.queued
    sequence: int = Field(ge=1)
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    cancel_requested_at: datetime | None = None
    possible_cost: Money = Money(0)
    # A canonical first-party admission is an authority token, not merely provenance.
    # Stores revalidate this exact effect atomically when the job is queued and claimed.
    candidate_effect_id: str | None = Field(default=None, min_length=1, max_length=255)
    created_at: datetime | None = None
    updated_at: datetime | None = None


class EvaluationJobEvent(BaseModel):
    """Append-only queue/lease/lifecycle truth; the mutable job row is only a projection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: EvaluationJobEventId
    job_id: EvaluationJobId
    run_id: EvaluationRunId
    state: EvaluationJobState
    detail: dict[str, Any] = Field(default_factory=dict)
    at: datetime


RUN_TERMINAL_STATES = frozenset(
    {
        EvaluationRunState.completed,
        EvaluationRunState.completed_degraded,
        EvaluationRunState.parked,
        EvaluationRunState.held_budget,
        EvaluationRunState.ambiguous,
        EvaluationRunState.not_found,
        EvaluationRunState.rejected,
        EvaluationRunState.cancelled,
        EvaluationRunState.attention_required,
        EvaluationRunState.failed,
        EvaluationRunState.archived,
    }
)
# The states an operator may archive.  ``archived`` is already the archive projection,
# rather than an eligible source state, so it is intentionally excluded here.
TERMINAL_EVALUATION_STATES = frozenset(
    state for state in RUN_TERMINAL_STATES if state is not EvaluationRunState.archived
)
JOB_TERMINAL_STATES = frozenset(
    {
        EvaluationJobState.completed,
        EvaluationJobState.completed_degraded,
        EvaluationJobState.parked,
        EvaluationJobState.held_budget,
        EvaluationJobState.cancelled,
        EvaluationJobState.attention_required,
        EvaluationJobState.failed,
    }
)
STAGE_TERMINAL_STATES = frozenset(
    set(EvaluationStageState) - {EvaluationStageState.pending, EvaluationStageState.running}
)
CALL_TERMINAL_OUTCOMES = frozenset(set(ProviderCallOutcome) - {ProviderCallOutcome.intended})


class EvaluationStageEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: EvaluationStageEventId
    run_id: EvaluationRunId
    stage: str
    attempt: int = Field(ge=1)
    state: EvaluationStageState
    detail: dict[str, Any] = Field(default_factory=dict)
    cache_outcome: CacheOutcome = CacheOutcome.unavailable
    started_at: datetime | None = None
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def _timestamp_matches_state(self) -> EvaluationStageEvent:
        if self.state is EvaluationStageState.running:
            if self.started_at is None or self.completed_at is not None:
                raise ValueError("a running stage event needs started_at and no completed_at")
        elif self.state is not EvaluationStageState.pending:
            if self.completed_at is None:
                raise ValueError("a terminal stage event needs completed_at")
        return self


class ProviderCallAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    call_id: ProviderCallId
    run_id: EvaluationRunId
    stage: str
    attempt: int = Field(ge=1)
    provider_attempt_ordinal: int = Field(default=1, ge=1)
    task: TaskKind
    outcome: ProviderCallOutcome
    requested_route: tuple[ModelRef, ...] = ()
    provider: str | None = None
    model: ModelRef | None = None
    gateway: str | None = None
    search_backend: str | None = None
    prompt_version: str | None = None
    prompt_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    output_schema_version: str | None = None
    input_price_per_mtok: Money = Money(0)
    output_price_per_mtok: Money = Money(0)
    search_price: Money = Money(0)
    tokens_in: int = 0
    tokens_out: int = 0
    searches_used: int = 0
    duration_ms: int = 0
    cost: Money = Money(0)
    possible_cost_low: Money = Money(0)
    possible_cost_high: Money = Money(0)
    error_code: str | None = None
    refusal_reason: str | None = None
    response_ref: str | None = None
    response_checksum: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    research_run_id: RunId | None = None
    render_id: RenderId | None = None
    started_at: datetime | None = None
    dispatched_at: datetime | None = None
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def _telemetry_is_nonnegative_and_outcome_is_timed(self) -> ProviderCallAttempt:
        if any(
            value < 0
            for value in (
                self.tokens_in,
                self.tokens_out,
                self.searches_used,
                self.duration_ms,
                self.cost,
                self.possible_cost_low,
                self.possible_cost_high,
                self.input_price_per_mtok,
                self.output_price_per_mtok,
                self.search_price,
            )
        ):
            raise ValueError("provider telemetry and costs must be nonnegative")
        if self.possible_cost_low > self.possible_cost_high:
            raise ValueError("possible provider cost range is inverted")
        if self.outcome is ProviderCallOutcome.intended and self.completed_at is not None:
            raise ValueError("an intended provider attempt is not terminal")
        if self.outcome is not ProviderCallOutcome.intended and self.completed_at is None:
            raise ValueError("a terminal provider attempt requires completed_at")
        return self


class ArtifactLineage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: EvaluationRunId
    kind: ArtifactKind
    artifact_id: str
    parent_artifact_id: str | None = None
    checksum: str | None = None
    location: str | None = None
    created_at: datetime | None = None


class EvaluationPreflight(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    snapshot: EvaluationExecutionSnapshot
    outbound_seed_json: str
    estimated_cost: Money
    ceiling: Money
    blocking_reasons: tuple[str, ...] = ()
    stage_plan: tuple[str, ...] = ()


class EvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    seed_revision_id: SeedRevisionId
    profile: EvaluationProfile
    execution: LLMExecutionKind = LLMExecutionKind.remote
    mode: EvaluationRunMode = EvaluationRunMode.full
    experiment_id: ExperimentId | None = None
    source_run_id: EvaluationRunId | None = None
    cache_generation: str | None = None


class DerivedRunRequest(EvaluationRequest):
    derivation: DerivationKind


class EvaluationRunSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run: EvaluationRun
    job: EvaluationJob | None = None
    actual_cost: Money = Money(0)
    inherited_cost: Money = Money(0)
    possible_cost: Money = Money(0)
    actual_models: tuple[ModelRef, ...] = ()
    subject_id: EvaluationSubjectId | None = None
    subject_label: str | None = None


class EvaluationRunDetail(EvaluationRunSummary):
    job_events: tuple[EvaluationJobEvent, ...] = ()
    stages: tuple[EvaluationStageEvent, ...] = ()
    calls: tuple[ProviderCallAttempt, ...] = ()
    artifacts: tuple[ArtifactLineage, ...] = ()
    research_run_ids: tuple[RunId, ...] = ()
    score_count: int = Field(default=0, ge=0)
    render_ids: tuple[RenderId, ...] = ()
    research_claims: tuple[dict[str, Any], ...] = ()
    #: The run's retained repeatable evidence (ADR-0021), typed rather than raw rows: the
    #: Workbench's conflict-set surface projects these through
    #: :func:`~mip_contracts.conflict_projection.conflict_sets`, and a dict would make that
    #: projection re-parse fields the contract already validates. Scoped to the run's
    #: sandbox household, exactly as ``slot_values`` is.
    evidence_records: tuple[EvidenceRecord, ...] = ()
    slot_values: tuple[dict[str, Any], ...] = ()
    scores: tuple[dict[str, Any], ...] = ()
    gate_proofs: tuple[dict[str, Any], ...] = ()
    dossiers: tuple[dict[str, Any], ...] = ()
    feedback: tuple[FeedbackRecord, ...] = ()
    corrections: tuple[EvaluationCorrectionLink, ...] = ()
    integrity: dict[str, bool] = Field(default_factory=dict)


class EvaluationComparison(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    comparison_id: EvaluationComparisonId
    run_ids: tuple[EvaluationRunId, ...] = Field(min_length=2)
    varied_dimension: str = Field(default="profile", min_length=1, max_length=80)
    controlled: bool
    changed_dimensions: tuple[str, ...] = ()
    created_at: datetime | None = None


class EvaluationComparisonMembership(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    comparison_id: EvaluationComparisonId
    run_id: EvaluationRunId
    ordinal: int = Field(ge=1)


class EvaluationRubricVersion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    rubric_version_id: RubricVersionId
    scope: FeedbackScope
    response_schema: dict[str, Any]
    created_at: datetime | None = None


class EvaluationQualityCohort(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cohort_id: EvaluationCohortId
    name: str = Field(min_length=1, max_length=200)
    metric_version: str = Field(min_length=1)
    created_at: datetime | None = None


class EvaluationQualityCohortMembership(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cohort_id: EvaluationCohortId
    run_id: EvaluationRunId


class EvaluationGoldenCaseLink(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    golden_case_id: GoldenCaseId
    seed_revision_id: SeedRevisionId
    source_run_id: EvaluationRunId
    expected: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class EvaluationComparisonDetail(BaseModel):
    """A comparison is always explicit about every control difference."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    comparison: EvaluationComparison
    runs: tuple[EvaluationRunDetail, ...]


class EvaluationHistoryFilter(BaseModel):
    """Closed filter surface for persisted run history; no free SQL/order expression."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject_id: EvaluationSubjectId | None = None
    run_id: EvaluationRunId | None = None
    experiment_id: ExperimentId | None = None
    seed_revision_id: SeedRevisionId | None = None
    state: EvaluationRunState | None = None
    mode: EvaluationRunMode | None = None
    profile: str | None = None
    actual_model: ModelRef | None = None
    actual_task: TaskKind | None = None
    prompt_version: str | None = None
    config_hash: str | None = None
    code_version: str | None = None
    score_version: str | None = None
    cache_generation: str | None = None
    reused_source_run_id: EvaluationRunId | None = None
    cache_outcome: CacheOutcome | None = None
    minimum_duration_ms: int | None = Field(default=None, ge=0)
    maximum_duration_ms: int | None = Field(default=None, ge=0)
    minimum_fit: float | None = Field(default=None, ge=0, le=100)
    maximum_fit: float | None = Field(default=None, ge=0, le=100)
    minimum_evidence_strength: float | None = Field(default=None, ge=0, le=100)
    maximum_evidence_strength: float | None = Field(default=None, ge=0, le=100)
    minimum_capacity: float | None = Field(default=None, ge=0, le=1)
    maximum_capacity: float | None = Field(default=None, ge=0, le=1)
    minimum_completeness: float | None = Field(default=None, ge=0, le=1)
    maximum_completeness: float | None = Field(default=None, ge=0, le=1)
    tier: str | None = None
    identity_outcome: str | None = None
    gate_outcome: str | None = None
    review_outcome: str | None = None
    minimum_known_cost: Money | None = None
    maximum_known_cost: Money | None = None
    minimum_possible_cost: Money | None = None
    maximum_possible_cost: Money | None = None
    feedback_label: FeedbackLabel | None = None
    preferred: bool | None = None
    created_after: datetime | None = None
    created_before: datetime | None = None
    sort_by: Literal[
        "created_at",
        "duration",
        "known_cost",
        "possible_cost",
        "fit",
        "evidence_strength",
        "capacity",
        "completeness",
    ] = "created_at"
    descending: bool = True
    include_archived: bool = False

    @model_validator(mode="after")
    def _ranges_are_ordered(self) -> EvaluationHistoryFilter:
        for low_name, high_name in (
            ("minimum_duration_ms", "maximum_duration_ms"),
            ("minimum_fit", "maximum_fit"),
            ("minimum_evidence_strength", "maximum_evidence_strength"),
            ("minimum_capacity", "maximum_capacity"),
            ("minimum_completeness", "maximum_completeness"),
            ("minimum_known_cost", "maximum_known_cost"),
            ("minimum_possible_cost", "maximum_possible_cost"),
        ):
            low, high = getattr(self, low_name), getattr(self, high_name)
            if low is not None and high is not None and low > high:
                raise ValueError(f"{low_name} must not exceed {high_name}")
        return self


class QualityMetric(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_id: str | None = None
    cohort_id: EvaluationCohortId | None = None
    metric_version: str = "phase6-v1"
    cohort_run_ids: tuple[EvaluationRunId, ...]
    denominator: int = Field(ge=0)
    human_feedback_count: int = Field(ge=0)
    preferred_count: int = Field(ge=0)
    known_cost: Money = Money(0)
    possible_cost: Money = Money(0)
    label_counts: dict[FeedbackLabel, int] = Field(default_factory=dict)
    #: Preference-response denominator, distinct from the persisted cohort-size
    #: denominator above.  It makes ties/neither responses visible in the rate.
    preference_denominator: int = Field(default=0, ge=0)
    #: Current comparison responses whose member runs cross the selected cohort boundary.
    comparison_excluded_count: int = Field(default=0, ge=0)
    created_at: datetime | None = None

    @property
    def preference_rate(self) -> float:
        return (
            self.preferred_count / self.preference_denominator
            if self.preference_denominator
            else 0.0
        )


class WorkbenchComponentStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    status: Literal["ready", "unavailable", "not_configured"]
    detail: str = ""


class WorkbenchSystemStatus(BaseModel):
    """Database-only operational projection; producing it performs zero network calls."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    database: Literal["connected"] = "connected"
    schema_version: str
    queued_jobs: int = Field(ge=0)
    running_jobs: int = Field(ge=0)
    attention_jobs: int = Field(ge=0)
    active_worker: str | None = None
    lease_expires_at: datetime | None = None
    active_run_id: EvaluationRunId | None = None
    current_stage: str | None = None
    completed_stage_count: int = Field(default=0, ge=0)
    components: tuple[WorkbenchComponentStatus, ...] = ()


class EvaluationRubricResponse(BaseModel):
    """Bounded human answers; templates never persist an arbitrary response dictionary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    overall_usefulness: int | None = Field(default=None, ge=1, le=5)
    identity_correctness: int | None = Field(default=None, ge=1, le=5)
    factual_grounding: int | None = Field(default=None, ge=1, le=5)
    relevance_actionability: int | None = Field(default=None, ge=1, le=5)
    completeness: int | None = Field(default=None, ge=1, le=5)
    writing_quality: int | None = Field(default=None, ge=1, le=5)
    cost_value: int | None = Field(default=None, ge=1, le=5)
    preferred_run_id: EvaluationRunId | None = None
    note: str = Field(default="", max_length=500)


class FeedbackRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    feedback_id: FeedbackId
    scope: FeedbackScope
    label: FeedbackLabel
    rubric_version: str
    run_id: EvaluationRunId | None = None
    comparison_id: EvaluationComparisonId | None = None
    claim_id: str | None = Field(default=None, min_length=1)
    stage: str | None = Field(default=None, min_length=1)
    response: dict[str, Any] = Field(default_factory=dict)
    supersedes: FeedbackId | None = None
    created_at: datetime | None = None
    actor: str = "operator"
    actor_type: Literal["human"] = "human"

    @model_validator(mode="after")
    def _target_matches_scope(self) -> FeedbackRecord:
        if self.scope is FeedbackScope.comparison:
            if self.comparison_id is None or any(
                value is not None for value in (self.run_id, self.claim_id, self.stage)
            ):
                raise ValueError("comparison feedback requires only a comparison target")
        elif self.scope is FeedbackScope.run:
            if self.run_id is None or any(
                value is not None for value in (self.comparison_id, self.claim_id, self.stage)
            ):
                raise ValueError("run feedback requires only a run target")
        elif self.scope is FeedbackScope.claim:
            if (
                self.run_id is None
                or self.claim_id is None
                or any(value is not None for value in (self.comparison_id, self.stage))
            ):
                raise ValueError("claim feedback requires exactly a run and claim target")
        elif self.scope is FeedbackScope.stage:
            if (
                self.run_id is None
                or self.stage is None
                or any(value is not None for value in (self.comparison_id, self.claim_id))
            ):
                raise ValueError("stage feedback requires exactly a run and stage target")
        elif self.scope is FeedbackScope.section:
            if self.run_id is None or any(
                value is not None for value in (self.comparison_id, self.claim_id, self.stage)
            ):
                raise ValueError("section feedback requires only a run target")
        else:  # pragma: no cover - FeedbackScope is a closed enum
            raise ValueError(f"unsupported feedback scope {self.scope!r}")
        return self


# This is the tagged-union form used by new typed callers.  ``FeedbackRecord`` remains a
# constructible compatibility model until contracts v1.1 removes the old name; the model
# above applies the same exact-field rules at the boundary used by existing callers.
class _FeedbackTargetBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    feedback_id: FeedbackId
    label: FeedbackLabel
    rubric_version: str
    response: dict[str, Any] = Field(default_factory=dict)
    supersedes: FeedbackId | None = None
    created_at: datetime | None = None
    actor: str = "operator"
    actor_type: Literal["human"] = "human"


class RunFeedback(_FeedbackTargetBase):
    scope: Literal["run"] = cast(Literal["run"], FeedbackScope.run)
    run_id: EvaluationRunId


class ComparisonFeedback(_FeedbackTargetBase):
    scope: Literal["comparison"] = cast(Literal["comparison"], FeedbackScope.comparison)
    comparison_id: EvaluationComparisonId


class ClaimFeedback(_FeedbackTargetBase):
    scope: Literal["claim"] = cast(Literal["claim"], FeedbackScope.claim)
    run_id: EvaluationRunId
    claim_id: str = Field(min_length=1)


class StageFeedback(_FeedbackTargetBase):
    scope: Literal["stage"] = cast(Literal["stage"], FeedbackScope.stage)
    run_id: EvaluationRunId
    stage: str = Field(min_length=1)


class SectionFeedback(_FeedbackTargetBase):
    scope: Literal["section"] = cast(Literal["section"], FeedbackScope.section)
    run_id: EvaluationRunId


FeedbackRecordUnion = Annotated[
    RunFeedback | ComparisonFeedback | ClaimFeedback | StageFeedback | SectionFeedback,
    Field(discriminator="scope"),
]


class EvaluationCorrectionLink(BaseModel):
    """Links, but never rewrites, a correction and resulting derived evaluation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: EvaluationRunId
    claim_id: str
    correction_ref: str
    derived_run_id: EvaluationRunId | None = None
    created_at: datetime | None = None


class EvaluationCorrectionIntent(BaseModel):
    """Durable intent for the owned, idempotent correction saga."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    intent_id: str = Field(min_length=1, max_length=200)
    run_id: EvaluationRunId
    claim_id: str = Field(min_length=1)
    render_id: RenderId
    household_id: HouseholdId
    target_slot: str = Field(min_length=1)
    old_value: dict[str, Any] = Field(default_factory=dict)
    new_value: dict[str, Any] = Field(default_factory=dict)
    correction: "Correction"
    derived_request: dict[str, Any] = Field(default_factory=dict)
    actor: str = Field(default="operator", min_length=1, max_length=200)
    state: Literal["intended", "mutated", "queued", "linked", "completed", "abandoned"] = "intended"
    correction_ref: str | None = None
    derived_run_id: EvaluationRunId | None = None
    reason: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


# These read models intentionally contain the append-only learning records declared below
# their execution fields. Resolve the forward references once the full contract is known.
EvaluationRunDetail.model_rebuild()
EvaluationCorrectionIntent.model_rebuild()


@runtime_checkable
class EvaluationSeedMaterializer(Protocol):
    def materialize(self, revision: SeedRevision, run: EvaluationRunId) -> EvaluationSandbox: ...


@runtime_checkable
class EvaluationService(Protocol):
    def preflight(self, request: EvaluationRequest) -> EvaluationPreflight: ...

    def queue(self, request: EvaluationRequest, preflight_fingerprint: str) -> EvaluationRunId: ...

    def cancel(self, run: EvaluationRunId) -> None: ...

    def archive(self, run: EvaluationRunId) -> None: ...

    def derive(self, source: EvaluationRunId, request: DerivedRunRequest) -> EvaluationRunId: ...

    def status(self, run: EvaluationRunId) -> EvaluationRunSummary: ...


@runtime_checkable
class WorkbenchStore(Protocol):
    def create_subject(self, subject: EvaluationSubject) -> EvaluationSubjectId: ...

    def append_seed_revision(self, revision: SeedRevision) -> SeedRevisionId: ...

    def create_experiment(self, experiment: EvaluationExperiment) -> ExperimentId: ...

    def append_feedback(self, feedback: FeedbackRecord) -> FeedbackId: ...

    def create_comparison(self, comparison: EvaluationComparison) -> EvaluationComparisonId: ...

    def create_quality_cohort(
        self,
        cohort: EvaluationQualityCohort,
        members: Sequence[EvaluationQualityCohortMembership | EvaluationRunId] = (),
    ) -> EvaluationCohortId: ...

    def add_quality_cohort_member(self, member: EvaluationQualityCohortMembership) -> None: ...

    def link_golden_case(self, link: EvaluationGoldenCaseLink) -> GoldenCaseId: ...

    def link_evaluation_correction(self, link: EvaluationCorrectionLink) -> None: ...


@runtime_checkable
class EvaluationStore(Protocol):
    def create_evaluation_run(self, run: EvaluationRun) -> EvaluationRunId: ...

    def submit_evaluation_job(self, job: EvaluationJob) -> EvaluationJobId: ...

    def queue_evaluation(
        self,
        run: EvaluationRun,
        job: EvaluationJob,
        preflight_fingerprint: str | None = None,
        request_hash: str | None = None,
    ) -> EvaluationRunId: ...

    def recover_orphaned_evaluation_runs(self) -> tuple[EvaluationRunId, ...]: ...

    def claim_evaluation_job(self, worker_id: str, lease_seconds: int) -> EvaluationJob | None: ...

    def heartbeat_evaluation_job(
        self, job_id: EvaluationJobId, worker_id: str, lease_seconds: int
    ) -> None: ...

    def record_evaluation_job_event(self, event: EvaluationJobEvent) -> EvaluationJobEventId: ...

    def record_evaluation_stage(self, event: EvaluationStageEvent) -> EvaluationStageEventId: ...

    def record_provider_call_attempt(self, attempt: ProviderCallAttempt) -> ProviderCallId: ...

    def record_correction_intent(self, intent: EvaluationCorrectionIntent) -> str: ...

    def correction_intent(self, intent_id: str) -> EvaluationCorrectionIntent | None: ...

    def update_correction_intent(
        self,
        intent_id: str,
        *,
        state: str,
        correction_ref: str | None = None,
        derived_run_id: EvaluationRunId | None = None,
        reason: str | None = None,
    ) -> EvaluationCorrectionIntent: ...

    def apply_correction_mutation(self, intent_id: str) -> str: ...

    def correction_intents_needing_recovery(
        self,
    ) -> tuple[EvaluationCorrectionIntent, ...]: ...


@runtime_checkable
class EvaluationReader(Protocol):
    def seed_revision(self, revision: SeedRevisionId) -> SeedRevision | None: ...

    def seed_revisions_for_subject(self, subject: EvaluationSubjectId) -> list[SeedRevision]: ...

    def run_detail(self, run: EvaluationRunId) -> EvaluationRunDetail | None: ...

    def history(
        self,
        *,
        limit: int = 50,
        cursor: tuple[Any, EvaluationRunId] | None = None,
        filters: EvaluationHistoryFilter | None = None,
    ) -> list[EvaluationRunSummary]: ...

    def comparison_detail(
        self, comparison: EvaluationComparisonId
    ) -> EvaluationComparisonDetail | None: ...

    def quality_metric(
        self,
        cohort: tuple[EvaluationRunId, ...],
        *,
        cohort_id: EvaluationCohortId | None = None,
        metric_version: str = "phase6-v1",
    ) -> QualityMetric: ...

    def quality_cohort(self, cohort: EvaluationCohortId) -> EvaluationQualityCohort | None: ...

    def quality_cohort_run_ids(self, cohort: EvaluationCohortId) -> tuple[EvaluationRunId, ...]: ...

    def golden_case(self, golden_case_id: GoldenCaseId) -> EvaluationGoldenCaseLink | None: ...

    def quality_cohorts(self) -> tuple[EvaluationQualityCohort, ...]: ...

    def latest_quality_metric(self, cohort: EvaluationCohortId) -> QualityMetric | None: ...

    def workbench_system_status(self) -> WorkbenchSystemStatus: ...


__all__ = [
    name
    for name in globals()
    if name.startswith("Evaluation")
    or name
    in {
        "ArtifactLineage",
        "DerivedRunRequest",
        "FeedbackRecord",
        "ProviderCallAttempt",
        "EvaluationCorrectionLink",
        "QualityMetric",
        "ResolvedRoute",
        "SeedIdentity",
        "SeedRevision",
        "WorkbenchStore",
    }
]
