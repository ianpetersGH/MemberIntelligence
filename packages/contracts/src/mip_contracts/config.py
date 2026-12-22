"""The config schema (Architecture C.1 "config schema highlights", B.1).

Everything here is *data*. Cut points, tier bounds, ceilings, cooldowns, TTLs, the routing
table, the slot inventory, the reason-code registry, the no-scrape blocklist and the dial
names are configuration precisely so that changing them touches zero components
(Architecture E.10, G.10).

Also frozen here, because the MVP's operator surface is part of the contract:

* :class:`ManualSeedFile` — the manual seed file schema (MVP §5.1). It deliberately
  collects **more** than a :class:`~mip_contracts.research.ResearchSeed` carries; the seed
  builder narrows it, and a rail test asserts the narrowing (MVP §3.6).
* :class:`Archetype` — the archetype config schema (MVP §5.3). One entry in MVP; the
  scoring engine already iterates the list, so priors #2 and #3 are config appends.
"""

from __future__ import annotations

import email.utils
import re
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from .activation import CapabilityKey
from .assessment import (
    ASSESSMENT_REASON_CODES,
    DEFAULT_PROVISIONAL_WEIGHTS,
    AssessmentDimension,
    ProvisionalWeights,
)
from .birth_date import BirthDatePrecision, parse_birth_date
from .contact import ContactKind, normalize_contact
from .enums import (
    ActivationState,
    CapabilityKind,
    Completeness,
    DialName,
    Disambiguator,
    EntryKind,
    MonitorRoute,
    SeedKind,
    SlotState,
    StageSemantics,
    TaskKind,
    Tier,
    TTLClass,
)
from .errors import ReviewPolicyUnqualified
from .first_party import DetectorKind, DetectorRule
from .graph_core import GraphSignalKind, NeighborBand
from .ids import ModelRef, Money
from .name_forms import attested_forms
from .operational import AlertId
from .privacy import validate_municipality
from .slots import DEFAULT_SLOT_INVENTORY, SlotSpec
from .source_chassis import EvidenceScope
from .watch import MONITOR_URL_SCHEME, MonitorRoutePolicy

# --------------------------------------------------------------------------------------
# Stage ladder
# --------------------------------------------------------------------------------------


class CapabilityFailurePolicy(BaseModel):
    """Recorded runtime outcomes that degrade and recover a capability."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    consecutive_failure_threshold: int = Field(default=3, ge=1)
    consecutive_success_threshold: int = Field(default=1, ge=1)


def _default_capability_failure_policy() -> CapabilityFailurePolicy:
    return CapabilityFailurePolicy()


def _is_default_capability_failure_policy(policy: CapabilityFailurePolicy) -> bool:
    # Preserve the historical full-config serialization when the additive policy uses defaults.
    # A non-default policy remains serialized and therefore enters the scoped fingerprint in S2.
    return policy == CapabilityFailurePolicy()


class CapabilityActivationConfig(BaseModel):
    """Reviewed desired state for one independently gated external capability."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capability: CapabilityKey
    desired_state: ActivationState = ActivationState.disabled
    failure_policy: CapabilityFailurePolicy = Field(
        default_factory=_default_capability_failure_policy,
        exclude_if=_is_default_capability_failure_policy,
    )


def _disabled_singleton_capabilities() -> tuple[CapabilityActivationConfig, ...]:
    return tuple(
        CapabilityActivationConfig(capability=CapabilityKey(kind=kind))
        for kind in (
            CapabilityKind.patron_crm,
            CapabilityKind.retail_ticketing,
            CapabilityKind.pms,
            CapabilityKind.access_rfid,
            CapabilityKind.new_flow_delivery,
        )
    )


class ActivationRegistryConfig(BaseModel):
    """Desired activation registry; absence is disabled and never implicit activation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    capabilities: tuple[CapabilityActivationConfig, ...] = Field(
        default_factory=_disabled_singleton_capabilities
    )

    @model_validator(mode="after")
    def _capability_keys_are_unique(self) -> ActivationRegistryConfig:
        keys = [row.capability for row in self.capabilities]
        if len(keys) != len(set(keys)):
            raise ValueError("activation capability keys must be unique")
        return self

    def desired_state_for(self, capability: CapabilityKey) -> ActivationState:
        """Return declared intent, defaulting every absent capability to disabled."""
        for row in self.capabilities:
            if row.capability == capability:
                return row.desired_state
        return ActivationState.disabled


class StageSpec(BaseModel):
    """One rung. ``semantics`` is data because not every stage is a cut (FR2): Stage 1.5
    routes spend rather than eliminating records."""

    model_config = ConfigDict(extra="forbid")

    name: str
    stage_fn_entrypoint: str
    semantics: StageSemantics = StageSemantics.cut
    budget: Money | None = None


#: The MVP ladder (MVP §2 / step 8). Proving the ladder is config, not code.
MVP_LADDER: tuple[StageSpec, ...] = (
    StageSpec(
        name="assemble",
        stage_fn_entrypoint="mip_orchestrator.stages:assemble",
        semantics=StageSemantics.route,
    ),
    StageSpec(
        name="research_deep",
        stage_fn_entrypoint="mip_research.stages:research_deep",
        semantics=StageSemantics.route,
    ),
    StageSpec(
        name="features",
        stage_fn_entrypoint="mip_features.stages:features",
        semantics=StageSemantics.route,
    ),
    StageSpec(
        name="score",
        stage_fn_entrypoint="mip_scoring.stages:score",
        semantics=StageSemantics.route,
    ),
    StageSpec(
        name="dossier",
        # The v1.1 readers are now typed, but the consumer bridge remains until the
        # structural decomposition phase removes that composition seam.
        stage_fn_entrypoint="mip_orchestrator.bridges:dossier_stage",
        semantics=StageSemantics.route,
    ),
)


# --------------------------------------------------------------------------------------
# LLM routing
# --------------------------------------------------------------------------------------


class RoutingEntry(BaseModel):
    """One task kind's chain. One attempt per model; refusal advances (F3.13)."""

    model_config = ConfigDict(extra="forbid")

    task: TaskKind
    chain: list[ModelRef] = Field(min_length=1)
    gateway: str | None = None
    search_backend: str | None = None


#: Producer task kinds whose output the corresponding reviewer must never have written
#: (F8.2b). R4 is included deliberately: its output reaches Member Follower Signal renders.
REVIEWER_OF: dict[TaskKind, tuple[TaskKind, ...]] = {
    TaskKind.research_review: (
        TaskKind.research_r1,
        TaskKind.research_r2,
        TaskKind.research_r2_panel,
        TaskKind.research_r3,
        TaskKind.research_r4,
    ),
    TaskKind.render_review: (TaskKind.dossier_prose,),
}


class RoutingTable(BaseModel):
    """Configured, ordered model chains for each task kind."""

    model_config = ConfigDict(extra="forbid")

    entries: list[RoutingEntry] = Field(default_factory=list)

    def chain_for(self, task: TaskKind) -> list[ModelRef]:
        for entry in self.entries:
            if entry.task is task:
                return entry.chain
        return []


class ReviewPolicy(BaseModel):
    """Review independence and outage policy for one reviewer task."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task: TaskKind
    independence: Literal["separate_model", "same_model_separate_context"]
    acceptance_evidence: str | None = None
    adoption_decision: str | None = None
    fallback: Literal["factual", "hold"] = "factual"

    @model_validator(mode="before")
    @classmethod
    def _default_fallback_by_task(cls, value: Any) -> Any:
        if isinstance(value, dict) and "fallback" not in value:
            task = value.get("task")
            if task == TaskKind.research_review or task == TaskKind.research_review.value:
                return {**value, "fallback": "hold"}
        return value

    @model_validator(mode="after")
    def _reviewer_task_and_fallback_are_qualified(self) -> ReviewPolicy:
        if self.task not in REVIEWER_OF:
            raise ValueError("review policy task must be a reviewer task")
        if self.task is TaskKind.research_review and self.fallback != "hold":
            raise ValueError("research_review fallback is fixed to hold")
        return self


def _default_review_policies() -> tuple[ReviewPolicy, ...]:
    return (
        ReviewPolicy(task=TaskKind.research_review, independence="separate_model"),
        ReviewPolicy(task=TaskKind.render_review, independence="separate_model"),
    )


class ReviewPolicyConfig(BaseModel):
    """Review policies keyed by their unique reviewer task."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    policies: tuple[ReviewPolicy, ...] = Field(default_factory=_default_review_policies)

    @model_validator(mode="after")
    def _tasks_are_unique(self) -> ReviewPolicyConfig:
        tasks = [policy.task for policy in self.policies]
        if len(tasks) != len(set(tasks)):
            raise ValueError("review policies must have unique tasks")
        return self


def assert_review_policies_valid(
    routing: RoutingTable,
    review: ReviewPolicyConfig,
    *,
    local_execution: bool = False,
) -> None:
    """Validate declared review qualification against the configured route.

    Model names are route data, not a proxy for independence. A route may overlap a
    producer only when its policy explicitly selects the qualified same-model path.
    """
    configured_reviewers = {
        entry.task for entry in routing.entries if entry.task in REVIEWER_OF and entry.chain
    }
    policies = {policy.task: policy for policy in review.policies}
    missing = configured_reviewers - set(policies)
    if missing:
        raise ReviewPolicyUnqualified(
            "review policy missing for configured reviewer task(s): "
            + ", ".join(sorted(task.value for task in missing))
        )

    for policy in review.policies:
        reviewer_models = set(routing.chain_for(policy.task))
        if policy.independence == "separate_model":
            for producer in REVIEWER_OF[policy.task]:
                overlap = reviewer_models & set(routing.chain_for(producer))
                if overlap:
                    raise ReviewPolicyUnqualified(
                        f"review policy {policy.task.value!r} declares separate_model but "
                        f"overlaps {producer.value!r} on {sorted(map(str, overlap))}; change "
                        "the policy to same_model_separate_context only with qualified "
                        "acceptance evidence and an adoption decision"
                    )
        elif not policy.acceptance_evidence or not policy.adoption_decision:
            raise ReviewPolicyUnqualified(
                f"review policy {policy.task.value!r} uses same_model_separate_context but "
                "requires both acceptance_evidence and adoption_decision"
            )

        if local_execution:
            non_local = sorted(
                str(model)
                for model in reviewer_models
                if not str(model).startswith(("codex/", "local/"))
            )
            if non_local:
                raise ReviewPolicyUnqualified(
                    f"local execution review policy {policy.task.value!r} has non-local "
                    f"reviewer rung(s): {non_local}"
                )


# --------------------------------------------------------------------------------------
# Ladder economics and cadence
# --------------------------------------------------------------------------------------


class CutPoints(BaseModel):
    """Shape held when tuning so the cost model stays true (Functional §3)."""

    model_config = ConfigDict(extra="forbid")

    stage_1_keep_share: float = Field(default=0.20, gt=0.0, le=1.0)
    stage_2_keep_share: float = Field(default=0.04, gt=0.0, le=1.0)


class TierBounds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    a_min: float = 65.0
    b_min: float = 45.0
    c_min: float = 25.0
    #: A territorial entry cannot exceed this tier until behavioural evidence arrives.
    territorial_ceiling: Tier = Tier.C
    #: Legacy generation only (specs/epic-614/596-missing-aware-scoring.md §3.2 item 11).
    #: #596 replaced the hard-coded family count with the measured ranked-lane thresholds
    #: on ``assessment``, which name no dimension. :mod:`mip_scoring.legacy` still reads
    #: these two so rows stamped ``scoring-mvp-0.1.3`` stay explainable.
    breadth_gate_families: int = 3
    #: ...at least one of which must be Engagement or Affinity. Legacy generation only.
    breadth_gate_requires_engagement_or_affinity: bool = True


class AssessmentConfig(BaseModel):
    """The six-dimension assessment formula as config (#596, #601).

    ``weights`` and the two ranked-lane gates are the whole opportunity formula: a
    dimension with no evidence is *excluded from the mean*, so what these numbers set is
    which dimensions count when they are present and how much assessed support a household
    needs before it is ranked against others. They are provisional placeholders to be
    calibrated, never a policy statement about who may be surfaced — a household that
    misses the ranked-lane gate is labelled ``thin_evidence`` and still printed.
    """

    model_config = ConfigDict(extra="forbid")

    #: Stamped onto every assessment so a replay resolves the same formula.
    weights_version: str = DEFAULT_PROVISIONAL_WEIGHTS.version
    weights: dict[AssessmentDimension, float] = Field(
        default_factory=lambda: dict(DEFAULT_PROVISIONAL_WEIGHTS.weights)
    )
    #: Breadth is *measured*, not hard-coded: a household reaches the ranked lane by
    #: carrying enough assessed weight across enough dimensions, whichever they are
    #: (#596 S04). No named dimension is required, so an optionality buyer with no
    #: engagement and no affinity evidence remains reachable (#596 S05).
    ranked_lane_min_assessed_weight: float = Field(
        default=DEFAULT_PROVISIONAL_WEIGHTS.ranked_lane_min_assessed_weight, ge=0.0, le=1.0
    )
    ranked_lane_min_assessed_dimensions: int = Field(
        default=DEFAULT_PROVISIONAL_WEIGHTS.ranked_lane_min_assessed_dimensions, ge=1, le=5
    )
    #: Which generation the composition root instantiates. #622's promotion ledger takes
    #: over this read when it lands; until then it is a plain config switch.
    active_model_version: str = "scoring-sixdim-1.0.0"

    def provisional_weights(self) -> ProvisionalWeights:
        """The frozen #601 formula object this config describes."""
        return ProvisionalWeights(
            version=self.weights_version,
            weights=dict(self.weights),
            ranked_lane_min_assessed_weight=self.ranked_lane_min_assessed_weight,
            ranked_lane_min_assessed_dimensions=self.ranked_lane_min_assessed_dimensions,
        )


class BudgetConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    per_record_ceiling: Money = Money("5.00")
    per_stage_monthly_ceiling: Money = Money("500.00")
    #: ADR-0023 gives every profiled adult a complete R1+R2 budget. The profile
    #: coordinator derives the household ceiling as N times this value for N admitted
    #: profiles, never as an average or separately tuned household number.
    profile_research_ceiling: Money = Money("2.40")
    #: Research reserves an estimated ceiling, then reconciles to the measured actual.
    research_run_estimate: Money = Money("0.75")
    #: The R1 triage's own reservation (Phase 2 step 2.8). Separate from the deep-pass
    #: estimate by two orders of magnitude, which is the entire economic argument for the
    #: pass: a cent's worth of triage decides where the dollar goes (H5).
    research_r1_estimate: Money = Money("0.05")
    #: One current-provider monitor probe.  The monitor reserves this amount before
    #: constructing a provider-backed probe and reconciles it to the probe receipt.
    monitor: Money = Money("0.75")


class CooldownConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    same_entry_days: int = 90
    stronger_entry_overrides: bool = True


class EntryConfig(BaseModel):
    """Detector strengths and cooldown windows are tuning data (Architecture E.10)."""

    model_config = ConfigDict(extra="forbid")

    cooldown_days: dict[EntryKind, int] = Field(default_factory=lambda: {EntryKind.territorial: 90})
    # ASSUMPTION(Phase 4.2): the plan does not fix an initial strength. 0.65 places the
    # detector above the manual-seed default while preserving stronger-entry headroom.
    territorial_strength: float = Field(default=0.65, ge=0.0, le=1.0)


class TTLConfig(BaseModel):
    """F3.2 / F3.15. Re-research TTL is a starting guess, not a finding (Tech open Q4d)."""

    model_config = ConfigDict(extra="forbid")

    days: dict[TTLClass, int] = Field(
        default_factory=lambda: {
            TTLClass.wealth: 365,
            TTLClass.identity: 365,
            TTLClass.social: 180,
            TTLClass.employment: 180,
            TTLClass.property: 30,
            TTLClass.behavior: 1,
            TTLClass.research_standing: 180,
            TTLClass.research_in_motion: 45,
        }
    )


class ResearchBounds(BaseModel):
    """Every pass carries a search and token ceiling. No unbounded agent loops (F3.14)."""

    model_config = ConfigDict(extra="forbid")

    r1_max_searches: int = 3
    r1_max_tokens: int = 8_000
    # Phase 7.17 saturated the old value (25/25 on every Gemini run). OpenRouter's
    # provider-native server-tool budget currently hard-caps a request at 30 calls, so 30
    # is the highest enforceable value rather than the issue's provisional 40.
    r2_max_searches: int = 30
    r2_max_tokens: int = 60_000
    r4_max_searches: int = 5
    r4_max_tokens: int = 12_000
    #: Outage- or schema-dominated exhaustion is rechecked sooner than the seasonal
    #: research TTL. Refusal exhaustion retains the full cache window (Core rail 3).
    outage_recheck_hours: int = Field(default=24, gt=0)
    #: Part of the research cache key (F3.15), so bumping it is what makes a prompt
    #: change take effect instead of replaying the runs it was meant to replace.
    prompt_version: str = "12-v2.9"
    #: The panel fires only on a COMPLETENESS condition, never on AMBIGUOUS (F3.16).
    panel_enabled: bool = False
    #: ADR-0017: the standing R1/R2 re-sweep window, in days. A cached standing run
    #: younger than this reuses at zero marginal cost; at or past it the next standing
    #: sweep pays for a fresh one. It rides in the cache key as ``standing-<days>d``, so
    #: the intended cadence is auditable and a policy change invalidates the window it
    #: replaced. Prompt-version and routing-chain dimensions are untouched by it, and
    #: R4's own rolling window is not this window.
    refresh_days: int = Field(default=180, gt=0)


class PanelConfig(BaseModel):
    """The bounded R2 panel (Phase 4.4)."""

    model_config = ConfigDict(extra="forbid")

    members: list[ModelRef] = Field(
        default_factory=lambda: [
            ModelRef("anthropic/claude-opus-5"),
            ModelRef("google/gemini-2.5-pro"),
        ],
        min_length=1,
        max_length=3,
    )
    synthesis_model: ModelRef = ModelRef("anthropic/claude-sonnet-5")
    ceiling_usd_per_panel: Money = Money("6.00")
    max_per_week: int = Field(default=2, ge=1)

    @model_validator(mode="after")
    def _roles_are_distinct(self) -> PanelConfig:
        if len(set(self.members)) != len(self.members):
            raise ValueError("panel members must be distinct models")
        if self.synthesis_model in self.members:
            raise ValueError("panel synthesis model must be distinct from every member")
        return self


class EntityPriceBand(BaseModel):
    """One half-open consideration band for the entity-resolution bias report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    upper_bound: float | None = Field(default=None, gt=0)


class EntityRouteRegistration(BaseModel):
    """One validated entity-route reader registration (Phase 5 follow-up F1)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    route: str
    reader: str
    source_kind: str
    inert: bool = False


_ENTITY_ROUTE_REGISTRATIONS: tuple[EntityRouteRegistration, ...] = (
    EntityRouteRegistration(
        route="parcel_tax_mailing_address", reader="_parcel_leads", source_kind="county_deed"
    ),
    EntityRouteRegistration(
        route="dos_service_of_process", reader="_dos_leads", source_kind="nys_dos"
    ),
    EntityRouteRegistration(route="rp_5217", reader="_vault_leads", source_kind="county_deed"),
    EntityRouteRegistration(
        route="mortgage_instruments", reader="_vault_leads", source_kind="county_deed"
    ),
    EntityRouteRegistration(
        route="section_206_publication",
        reader="_inert_206_leads",
        source_kind="section_206_publication",
        inert=True,
    ),
    EntityRouteRegistration(
        route="r3_name_semantics_hypothesis",
        reader="_hypothesis_index_leads",
        source_kind="county_deed",
    ),
)


class EntityResolutionConfig(BaseModel):
    """Deterministic route order and classifier data (Tech §3)."""

    model_config = ConfigDict(extra="forbid")

    route_chain: tuple[str, ...] = (
        "parcel_tax_mailing_address",
        "dos_service_of_process",
        "rp_5217",
        "mortgage_instruments",
        "section_206_publication",
        "r3_name_semantics_hypothesis",
    )
    route_table: tuple[EntityRouteRegistration, ...] = _ENTITY_ROUTE_REGISTRATIONS
    # ASSUMPTION(Phase 4.3): the plan requires a configurable known-agent list but does
    # not prescribe its initial vocabulary. These are the commercial agents already
    # recognised by the Phase-2 DOS connector; operators extend the list as reviewed
    # records expose additional shared-agent addresses.
    registered_agent_patterns: tuple[str, ...] = (
        "c t corporation",
        "ct corporation",
        "corporation service company",
        "registered agents inc",
        "national registered agents",
        "cogency global",
        "incorp services",
        "northwest registered agent",
    )
    # ASSUMPTION(Phase 4.3): the law-firm vocabulary starts with conservative role/name
    # markers already used by the DOS classifier. False negatives remain live leads;
    # false positives would discard a route, so this list intentionally stays narrow.
    law_firm_patterns: tuple[str, ...] = (
        " llp",
        "attorney",
        "law office",
        "law firm",
        " esq",
        "counsel",
        " pllc",
    )
    # ASSUMPTION(Phase 4.3): no report bands were specified. Reuse the county-deed
    # connector's public consideration vocabulary so operators never reconcile two
    # different meanings for the same band label.
    price_bands: tuple[EntityPriceBand, ...] = (
        EntityPriceBand(label="nominal", upper_bound=100.0),
        EntityPriceBand(label="under_250k", upper_bound=250_000.0),
        EntityPriceBand(label="250k_500k", upper_bound=500_000.0),
        EntityPriceBand(label="500k_1m", upper_bound=1_000_000.0),
        EntityPriceBand(label="1m_2m", upper_bound=2_000_000.0),
        EntityPriceBand(label="2m_5m", upper_bound=5_000_000.0),
        EntityPriceBand(label="5m_plus", upper_bound=None),
    )

    @model_validator(mode="after")
    def _frozen_route_and_ordered_bands(self) -> EntityResolutionConfig:
        expected_routes = EntityResolutionConfig.model_fields["route_chain"].default
        if self.route_chain != expected_routes:
            raise ValueError(
                "entity-resolution route order is frozen by Tech §3; routes may be "
                "configured as data but not reordered or omitted"
            )
        registrations = self.route_table
        if tuple(row.route for row in registrations) != self.route_chain:
            raise ValueError(
                "entity route registrations must contain the frozen route chain once, in order"
            )
        if registrations != _ENTITY_ROUTE_REGISTRATIONS:
            raise ValueError(
                "entity route registrations are frozen: unknown readers, source kinds, "
                "reordering, or changing §206 inertness requires a spec revision"
            )
        if not self.price_bands or self.price_bands[-1].upper_bound is not None:
            raise ValueError("entity-resolution price bands need one open final band")
        if any(band.upper_bound is None for band in self.price_bands[:-1]):
            raise ValueError("only the final entity-resolution price band may be open")
        bounds: list[float] = [
            band.upper_bound for band in self.price_bands[:-1] if band.upper_bound is not None
        ]
        if bounds != sorted(bounds) or len({band.label for band in self.price_bands}) != len(
            self.price_bands
        ):
            raise ValueError("entity-resolution price bands must be ordered and uniquely named")
        return self


FeedId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class WatchFeedConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feed_id: FeedId
    url: str
    poller_entrypoint: str = "mip_watch.feeds:RSSAtomPoller"

    @model_validator(mode="after")
    def _monitor_feeds_name_a_probe_factory(self) -> WatchFeedConfig:
        parsed = urlsplit(self.url)
        if parsed.scheme.casefold() != MONITOR_URL_SCHEME:
            return self
        if parsed.netloc or parsed.query or parsed.fragment or not parsed.path:
            raise ValueError("monitor URLs must be monitor:<MonitorRoute>")
        try:
            MonitorRoute(parsed.path.upper())
        except ValueError as exc:
            raise ValueError("monitor URL must name a known MonitorRoute") from exc
        entrypoint = self.poller_entrypoint.strip()
        if entrypoint == "mip_watch.feeds:RSSAtomPoller" or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_\.]*:[A-Za-z_][A-Za-z0-9_]*", entrypoint
        ):
            raise ValueError("monitor feed requires a MonitorProbe-producing factory entrypoint")
        return self


class WatchMonitorConfig(BaseModel):
    """Configuration shape for the credential-gated current-provider monitor."""

    model_config = ConfigDict(extra="forbid")

    cadence_days: int = Field(default=14, ge=1)
    max_subjects_per_cycle: int = Field(default=20, ge=1)
    late_after_days: int = Field(default=7, ge=1)
    repeat_window_days: int = Field(default=7, ge=1)
    repeat_similarity: float = Field(default=0.6, gt=0.0, le=1.0)
    failure_backoff_hours: int = Field(default=24, ge=1)
    max_backoff_days: int = Field(default=14, ge=1)
    # Durable #617 X20 authority is addressed independently of the #430 route version.
    retrieval_execution_policy_id: str = Field(default="current-provider-monitor", min_length=1)
    route_policy: MonitorRoutePolicy | None = None


class WatchConfig(BaseModel):
    """Anchor drift, R4 caching, and watch feed configuration (F6.3)."""

    model_config = ConfigDict(extra="forbid")

    # ASSUMPTION(Phase 4.5): the plan names these knobs but not initial values; 180 days
    # follows the existing research-standing TTL, R4 uses the existing in-motion 45 days,
    # and 30 days is the smallest conservative quiet-prospect pilot window.
    anchor_reconfirm_days: int = Field(default=180, ge=1)
    r4_ttl_days: int = Field(default=45, ge=1)
    # ASSUMPTION(Phase 4.7): the plan fixes the knob but not its initial value. A quarter
    # of the folio corpus per week gives every household one low-frequency pass per month.
    rotation_fraction: float = Field(default=0.25, gt=0.0, le=1.0)
    quiet_days: int = Field(default=30, ge=1)
    #: Filesystem corpus used only by the zero-network watch-precision instrument.
    precision_corpus_path: str = "packages/watch/tests/fixtures/precision_corpus"
    feeds: list[WatchFeedConfig] = Field(default_factory=list)
    monitor: WatchMonitorConfig = Field(default_factory=WatchMonitorConfig)
    research_pass_entrypoint: str = "mip_research.service:ResearchPass"

    @model_validator(mode="after")
    def _feed_ids_are_unique(self) -> WatchConfig:
        feed_ids = [feed.feed_id for feed in self.feeds]
        if len(feed_ids) != len(set(feed_ids)):
            raise ValueError("watch feed_id values must be unique")
        return self


class AffiliationConfig(BaseModel):
    """Issue #257 temporal affiliation paths.

    What is *not* config: the four overlap classes, that a path is depth 1, and that a
    confirmed overlap needs two source-bounded intervals. Those live in
    :mod:`mip_contracts.affiliation`, so no config edit reaches them.
    """

    model_config = ConfigDict(extra="forbid")

    #: At or above this many distinct people with an active edge to one organization, the
    #: organization is "common" and a path through it is a weak lead: #450 collapses the
    #: rows and #618 may down-weight them. A dilution marker, not a score.
    common_organization_threshold: int = Field(default=5, ge=2)


class GraphConfig(BaseModel):
    """Phase 8.6 graph core. Band boundaries, per-kind weights and TTLs are config.

    What is *not* config: which signal kinds exist, that co-presence is gated, and that
    every edge expires. Those live in the contract and the DDL, so no config edit reaches
    them.
    """

    model_config = ConfigDict(extra="forbid")

    #: Band boundaries in metres, ascending. Technical §5's three bands.
    same_street_meters: float = Field(default=150.0, gt=0)
    half_mile_meters: float = Field(default=805.0, gt=0)
    two_mile_meters: float = Field(default=3_219.0, gt=0)
    #: Fixed monotone band -> strength map. Nearer band, higher strength; validated.
    band_strength: dict[NeighborBand, float] = Field(
        default_factory=lambda: {
            NeighborBand.same_street: 0.45,
            NeighborBand.within_half_mile: 0.30,
            NeighborBand.within_two_miles: 0.15,
        }
    )
    #: Conservative fixed v1 weight for a shared confirmed employer (Technical §5).
    shared_employer_strength: float = Field(default=0.35, ge=0.0, le=1.0)
    #: Source-declared shared party. One booking is thin, so strength accrues per distinct
    #: booking and saturates: a party edge is a routing hint, never an assertion.
    party_strength_per_link: float = Field(default=0.20, ge=0.0, le=1.0)
    party_strength_cap: float = Field(default=0.60, ge=0.0, le=1.0)
    #: Per-kind TTL in days. Neighbour and party edges re-derive each rebuild; the
    #: employer window is what stops a stale employment fact living forever.
    ttl_days: dict[GraphSignalKind, int] = Field(
        default_factory=lambda: {
            GraphSignalKind.neighbor_proximity: 30,
            GraphSignalKind.shared_employer: 180,
            GraphSignalKind.household_party: 30,
            GraphSignalKind.rfid_copresence: 90,
        }
    )
    #: Co-presence pairing window in seconds at one ``location_key``.
    copresence_window_seconds: int = Field(default=300, gt=0)
    #: Minimum distinct days before a pair is an edge at all. One shared afternoon is a
    #: coincidence; the persistence floor is what makes it not one.
    copresence_min_distinct_days: int = Field(default=3, ge=2)
    #: Minimum congestion-normalised lift. At or below 1.0 the pair co-scanned no more
    #: than crowding alone predicts, so there is nothing to record.
    copresence_min_lift: float = Field(default=1.5, gt=1.0)
    #: Cross-season recurrence multiplier, applied once for two or more seasons.
    copresence_cross_season_multiplier: float = Field(default=1.25, ge=1.0)
    #: A ``media_key`` carrying one of these markers is transferable and never creates a
    #: person edge (F5.4, no phantom edges).
    transferable_media_markers: tuple[str, ...] = ("guest", "loaner", "shared", "house")

    @model_validator(mode="after")
    def _bands_ascend_and_strengths_descend(self) -> GraphConfig:
        if not (self.same_street_meters < self.half_mile_meters < self.two_mile_meters):
            raise ValueError("neighbour band boundaries must ascend")
        missing = set(NeighborBand) - set(self.band_strength)
        if missing:
            raise ValueError(f"band_strength needs every band; missing {sorted(missing)}")
        ordered = [
            self.band_strength[NeighborBand.same_street],
            self.band_strength[NeighborBand.within_half_mile],
            self.band_strength[NeighborBand.within_two_miles],
        ]
        if ordered != sorted(ordered, reverse=True):
            raise ValueError("band strength must fall monotonically as distance grows")
        if any(not 0.0 <= value <= 1.0 for value in ordered):
            raise ValueError("band strength is a normalised weight in [0, 1]")
        missing_ttl = set(GraphSignalKind) - set(self.ttl_days)
        if missing_ttl:
            raise ValueError(f"ttl_days needs every signal kind; missing {sorted(missing_ttl)}")
        if any(days < 1 for days in self.ttl_days.values()):
            raise ValueError("every edge expires: a TTL of zero days is not a configuration")
        if self.party_strength_per_link > self.party_strength_cap:
            raise ValueError("party_strength_cap must not sit below one link's contribution")
        return self


class FastlaneFeedConfig(BaseModel):
    """A config-named, transport-injected incident feed."""

    model_config = ConfigDict(extra="forbid")

    feed_id: FeedId
    url: str
    poller_entrypoint: str = "mip_fastlane.feeds:RSSAtomIncidentPoller"


class FastlaneConfig(BaseModel):
    """The deliberately small priority-signal daemon configuration (Tech §8)."""

    model_config = ConfigDict(extra="forbid")

    feeds: list[FastlaneFeedConfig] = Field(default_factory=list)
    poll_interval_seconds: int = Field(default=300, ge=1, le=300)
    # ASSUMPTION(Phase 5 follow-up F8): five kilometres is a conservative initial radius
    # for a high-consequence operator alert; a deployment may tighten it in config.
    incident_location_distance_meters: float = Field(default=5_000, gt=0, le=50_000)
    #: This is a reference, not a second recipient list: alert recipients stay owned by
    #: delivery, whose allowlist is the hard enforcement point.
    recipient_allowlist_ref: str = "delivery.alert_recipient_allowlist"

    @model_validator(mode="after")
    def _resolve_only_delivery_owned_recipient_allowlist(self) -> FastlaneConfig:
        if self.recipient_allowlist_ref != "delivery.alert_recipient_allowlist":
            raise ValueError(
                "fastlane.recipient_allowlist_ref must resolve the delivery-owned "
                "delivery.alert_recipient_allowlist"
            )
        return self

    @model_validator(mode="after")
    def _feed_ids_are_unique(self) -> FastlaneConfig:
        feed_ids = [feed.feed_id for feed in self.feeds]
        if len(feed_ids) != len(set(feed_ids)):
            raise ValueError("fastlane feed_id values must be unique")
        return self


class AnchorKind(StrEnum):
    """How a bench truth anchor may be used by the automatic metric."""

    proper_noun = "proper_noun"
    predicate = "predicate"


class AnchorProvenance(StrEnum):
    """Who supplied the truth used to grade a bench household."""

    operator = "operator"
    club_record = "club_record"
    none = "none"


class BenchAnchor(BaseModel):
    """One operator-declared bench anchor with explicit machine-checkability."""

    model_config = ConfigDict(extra="forbid")

    value: str = Field(min_length=1)
    kind: AnchorKind

    @model_validator(mode="after")
    def _proper_nouns_are_entities_not_predicates(self) -> BenchAnchor:
        if self.kind is AnchorKind.predicate:
            return self
        stopped = {"has children", "divorced", "married", "retired", "wealthy"}
        collapsed = " ".join(self.value.split()).casefold()
        has_capitalised_token = any(
            token[0].isupper() for token in re.findall(r"[A-Za-z][\w'’\-]*", self.value)
        )
        if collapsed in stopped or not has_capitalised_token:
            raise ValueError(
                "proper_noun anchors are names, employers, towns, and institutions — "
                "never predicates"
            )
        return self


class BenchHousehold(BaseModel):
    """One operator-known household in the Phase 4.8 research bench."""

    model_config = ConfigDict(extra="forbid")

    household_id: str
    ambiguous: bool = False
    #: ASSUMPTION(Phase 4.8): the plan says the roster carries "truth" but does not
    #: prescribe its shape.  Closed, operator-entered anchor strings are compared against
    #: the model's identity anchors and claim corpus; this avoids adding private fields to
    #: ResearchSeed or teaching the harness household-specific facts.
    truth_anchors: list[BenchAnchor] = Field(default_factory=list)
    anchor_provenance: AnchorProvenance = AnchorProvenance.none
    #: ASSUMPTION(Phase 4.8): lower rank means higher priority, matching the existing
    #: best-first queue convention.  Stable config order breaks ties.
    rank: int = Field(default=100, ge=0)

    @model_validator(mode="after")
    def _truth_is_checkable(self) -> BenchHousehold:
        if (
            self.anchor_provenance is AnchorProvenance.operator
            and not self.ambiguous
            and not self.truth_anchors
        ):
            raise ValueError("an unambiguous bench household needs at least one truth_anchor")
        if self.anchor_provenance is AnchorProvenance.none and self.truth_anchors:
            raise ValueError("anchor_provenance=none cannot carry truth_anchors")
        return self


class BenchTier(BaseModel):
    """A named R2 routing chain exercised as one bench tier."""

    model_config = ConfigDict(extra="forbid")

    name: str
    chain: list[ModelRef] = Field(min_length=1)
    rank: int = Field(default=100, ge=0)


class BenchConfig(BaseModel):
    """The live research-bench roster, routes, and spend reservations."""

    model_config = ConfigDict(extra="forbid")

    roster: list[BenchHousehold] = Field(default_factory=list)
    tiers: list[BenchTier] = Field(default_factory=list)
    ceiling_usd_total: Money = Field(default=Money("20.00"), gt=0)
    #: ADR-0016: reserve the latest observed successful-call peak plus ten percent. This
    #: admission guard is not a provider-call cap: actual cost still reconciles after the
    #: call, and the provider account/key cap is the hard external backstop.
    reserve_usd_per_run: Money = Field(default=Money("4.40"), gt=0)
    #: ASSUMPTION(Phase 4.8): the plan requires a deterministic sample of N claims per
    #: tier but does not choose N. Three bounds the operator's hand-check across tiers.
    citation_sample_size: int = Field(default=3, ge=1)

    @model_validator(mode="after")
    def _names_are_unique(self) -> BenchConfig:
        names = [tier.name for tier in self.tiers]
        if len(names) != len(set(names)):
            raise ValueError("bench tier names must be unique")
        households = [row.household_id for row in self.roster]
        if len(households) != len(set(households)):
            raise ValueError("bench household ids must be unique")
        return self


# --------------------------------------------------------------------------------------
# Reason codes, compliance data, dials, recipients
# --------------------------------------------------------------------------------------


class ReasonCodeSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    phrase: str


#: Explainability is mandatory and reason codes are a hard output, not a debug view (F4.6).
DEFAULT_REASON_CODES: tuple[ReasonCodeSpec, ...] = (
    ReasonCodeSpec(code="capacity_confirmed", phrase="Capacity signal confirmed"),
    ReasonCodeSpec(code="capacity_below_floor", phrase="Capacity score below configured floor"),
    ReasonCodeSpec(code="capacity_contradicted", phrase="A confident low-capacity read"),
    ReasonCodeSpec(code="regional_tie_confirmed", phrase="Confirmed tie to the region"),
    ReasonCodeSpec(code="second_home_derived", phrase="Second-home ownership signal confirmed"),
    ReasonCodeSpec(code="member_tie_detected", phrase="Possible connection to a current member"),
    ReasonCodeSpec(code="member_tie_unknown", phrase="No tie detected — unknown, not absent"),
    ReasonCodeSpec(code="life_stage_confirmed", phrase="Life-stage signal confirmed"),
    ReasonCodeSpec(
        code="archetype_match", phrase="Archetype similarity meets configured threshold"
    ),
    ReasonCodeSpec(
        code="archetype_no_match", phrase="Archetype similarity is below configured threshold"
    ),
    ReasonCodeSpec(code="breadth_gate_capped", phrase="Capped at B: fewer than three families"),
    ReasonCodeSpec(code="territorial_ceiling", phrase="Territorial entry: score ceiling armed"),
    ReasonCodeSpec(code="thin_picture", phrase="Promising evidence with an incomplete picture"),
    ReasonCodeSpec(code="research_absent_run", phrase="Public research found little — a gap"),
    ReasonCodeSpec(code="research_blocked_ambiguous", phrase="Identity ambiguous — parked"),
    ReasonCodeSpec(code="research_exhausted", phrase="Research chain exhausted — no evidence"),
    ReasonCodeSpec(
        code="research_truncated",
        phrase="Research usage reached or overran its configured post-hoc bound",
    ),
    ReasonCodeSpec(code="insufficient_data", phrase="Over budget cap — insufficient data"),
    ReasonCodeSpec(code="exploration_slice", phrase="Surfaced as an exploration-slice record"),
    ReasonCodeSpec(code="operator_seeded", phrase="Operator-asserted fact on file"),
    # Issue #596 S6: the six-dimension assessment's own vocabulary (#601's
    # ASSESSMENT_REASON_CODES). A missing input reads as unknown, never as poor
    # opportunity or a blocked system; a missing archetype/relationship dimension reads as
    # unknown, not zero; no social tie reads as neutral, not penalised (#614 framing rail).
    ReasonCodeSpec(
        code="capacity_unassessed",
        phrase="Capacity not yet assessed — no capacity evidence on file",
    ),
    ReasonCodeSpec(code="engagement_unavailable", phrase="Engagement data not connected"),
    ReasonCodeSpec(
        code="engagement_unknown", phrase="Engagement not observed yet — unknown, not absent"
    ),
    ReasonCodeSpec(code="engagement_low_observed", phrase="Observed low engagement"),
    ReasonCodeSpec(
        code="readiness_none_observed", phrase="No buying-readiness signal observed yet"
    ),
    ReasonCodeSpec(code="readiness_signal", phrase="An early buying-readiness signal is on record"),
    ReasonCodeSpec(code="readiness_active", phrase="Active consideration observed"),
    ReasonCodeSpec(code="readiness_in_pipeline", phrase="Already in the membership pipeline"),
    ReasonCodeSpec(
        code="possible_introduction_path",
        phrase="Possible introduction path — not a confirmed acquaintance",
    ),
    ReasonCodeSpec(
        code="relationship_confirmed", phrase="Confirmed social tie to a current member"
    ),
    ReasonCodeSpec(
        code="dimension_conflict", phrase="Evidence conflicts across sources for this dimension"
    ),
    ReasonCodeSpec(code="thin_evidence_lane", phrase="Thin evidence — worth a look, not ranked"),
    ReasonCodeSpec(code="unassessed", phrase="Unassessed — no dimension has evidence yet"),
    ReasonCodeSpec(
        code="family_proxy_context",
        phrase="Context only — reflects a family member, not the household directly",
    ),
    ReasonCodeSpec(
        code="company_scale_context_only",
        phrase="Context only — reflects company or fund scale, not personal capacity",
    ),
)

EMITTABLE_REASON_CODES: frozenset[str] = frozenset(spec.code for spec in DEFAULT_REASON_CODES)

#: #596 S6 partition of :data:`~mip_contracts.assessment.ASSESSMENT_REASON_CODES` for
#: rendering surfaces (#519's dossier chips, #450's relationship phrases): a positive code
#: names evidence that was actually observed and reads well as a standalone chip; a
#: neutral code names an unknown, thin, contextual, or conflicting state and must never be
#: rendered as if it were a confirmed positive (the #614 "unknown is not poor opportunity"
#: rail). The two sets are disjoint and exhaustive over ASSESSMENT_REASON_CODES.
POSITIVE_ASSESSMENT_REASON_CODES: frozenset[str] = frozenset(
    {
        "readiness_signal",
        "readiness_active",
        "readiness_in_pipeline",
        "relationship_confirmed",
    }
)

NEUTRAL_ASSESSMENT_REASON_CODES: frozenset[str] = frozenset(
    set(ASSESSMENT_REASON_CODES) - POSITIVE_ASSESSMENT_REASON_CODES
)


class ComplianceConfig(BaseModel):
    """List-shaped rules are data edits; the enforcement machinery is rule-agnostic (G.10)."""

    model_config = ConfigDict(extra="forbid")

    #: Domain exclusion has been retired per #465 (2026-08-29). No source is rejected or
    #: confidence-reduced based on its domain. This field defaults to empty and is locked
    #: so runtime configuration cannot accidentally re-enable domain rejection.
    no_scrape_blocklist: tuple[str, ...] = ()
    #: Domains the system's own fetcher may touch. Anything else is unreachable by
    #: construction; there is no proxy or CAPTCHA-handling layer anywhere (F9.10).
    fetcher_allowlist: tuple[str, ...] = (
        "sec.gov",
        "fec.gov",
        "irs.gov",
        "propublica.org",
        "dos.ny.gov",
        "gis.ny.gov",
        "larkspurcounty.example",
    )
    #: The single named recipient plus the operator. A hard fail on anything else (F9.7).
    recipient_allowlist: tuple[str, ...] = ()

    @field_validator("no_scrape_blocklist")
    @classmethod
    def _validate_no_scrape_blocklist_empty(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if v:
            raise ValueError(
                "no_scrape_blocklist has been retired per #465 and must remain empty; "
                "runtime configuration cannot re-enable domain-based rejection."
            )
        return ()


class FeedCompleteness(BaseModel):
    """Per-feed declaration deciding whether a negative resolves ABSENT or stays UNKNOWN."""

    model_config = ConfigDict(extra="forbid")

    source_id: str
    completeness: Completeness = Completeness.unestablished


class DialsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    defaults: dict[DialName, float | bool] = Field(
        default_factory=lambda: {
            # ASSUMPTION(Phase 4.6): the plan names digest.py's completeness-floor line as
            # the dial read site, so surfacing_bar uses the same 0..1 scale.
            DialName.surfacing_bar: 0.20,
            DialName.crm_completeness_established: False,
        }
    )


# --------------------------------------------------------------------------------------
# Archetypes (MVP §5.3)
# --------------------------------------------------------------------------------------


class Archetype(BaseModel):
    """A manually seeded member archetype.

    Calibrate the centroid from the step-9 exemplar members' actual resolved vectors. The
    scoring engine iterates the list (``max_over_archetypes``), so priors #2 and #3 —
    and eventually learned centroids — are config appends, not code (F4.3).
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    weights: dict[str, float]
    centroid: dict[str, float]

    @model_validator(mode="after")
    def _dimensions_agree(self) -> Archetype:
        if not self.weights:
            raise ValueError("an archetype needs at least one weighted dimension")
        if set(self.weights) != set(self.centroid):
            missing = set(self.weights) ^ set(self.centroid)
            raise ValueError(
                f"weights and centroid must describe the same dimensions; mismatch on {sorted(missing)}"
            )
        if any(w <= 0 for w in self.weights.values()):
            raise ValueError("archetype weights must be positive")
        return self


#: Starting prior #1 (F4.3), verbatim from MVP §5.3.
DEFAULT_ARCHETYPE = Archetype(
    name="long-time-alderbrook-family",
    weights={
        "capacity_band": 0.3,
        "regional_tie": 0.25,
        "family_lifestage": 0.25,
        "engagement": 0.2,
    },
    centroid={
        "capacity_band": 3.0,
        "regional_tie": 1.0,
        "family_lifestage": 0.8,
        "engagement": 0.9,
    },
)


class ScoringConfig(BaseModel):
    """MVP-generation scoring knobs.

    ``capacity_floor``, ``capacity_saturation_k`` and ``archetypes`` are now read **only**
    by :mod:`mip_scoring.legacy` (``scoring-mvp-0.1.3``). #596 replaced the below-floor
    zero and the archetype-similarity term, so tuning them changes nothing in the active
    generation; they stay so old rows remain explainable. Removing them is a later cleanup
    (specs/epic-614/596-missing-aware-scoring.md §3.2 item 11), not part of #596.
    """

    model_config = ConfigDict(extra="forbid")

    #: Legacy generation only. Set from the actual member wealth distribution once in.
    capacity_floor: float = Field(default=0.25, ge=0.0, le=1.0)
    #: Legacy generation only. ``1 - exp(-x/k)``.
    capacity_saturation_k: float = 0.5
    #: The clamp on the legacy ``ScoreRow.social_boost`` field (F4.4, Tech §4). The active
    #: generation's ceiling is ``assessment.weights.member_relationships``.
    social_boost_max: float = 0.5
    #: Legacy generation only.
    archetypes: list[Archetype] = Field(default_factory=lambda: [DEFAULT_ARCHETYPE])
    # Phase 8.7 moved the exploration share to ``digest.exploration_share``. It was never
    # read here: scoring *labels* a record ``exploration_eligible`` and the assembler
    # allocates the slots (Architecture E.7), so the knob belongs to the allocator. Keeping
    # a second key of the same name in the block that does not use it is how a future
    # operator tunes the wrong number.


class EmailConfig(BaseModel):
    """The ``delivery.email:`` configuration block (Phase 3 step 3.4).

    Secrets (SMTP username and password) never live here; they come from env
    (``MIP_SMTP_USER`` / ``MIP_SMTP_PASSWORD`` in ``.env``).
    """

    model_config = ConfigDict(extra="forbid")

    host: str = "smtp.example.com"
    port: int = 587
    from_address: str = "mip@example.com"
    recipient: str = "operator@example.com"

    @model_validator(mode="after")
    def _validate_addresses(self) -> EmailConfig:
        for name, addr in (("from_address", self.from_address), ("recipient", self.recipient)):
            _, parsed = email.utils.parseaddr(addr)
            if not parsed or "@" not in parsed:
                raise ValueError(f"{name} {addr!r} is not a valid RFC-shaped email address")
        return self


class DeliveryConfig(BaseModel):
    """The ``delivery:`` configuration block."""

    model_config = ConfigDict(extra="forbid")

    email: EmailConfig = Field(default_factory=EmailConfig)
    #: Explicit recipients of immediate incident alerts.  Empty is fail-closed until an
    #: operator address is configured; it never falls back to a person in the folio.
    alert_recipient_allowlist: tuple[str, ...] = ()


# --------------------------------------------------------------------------------------
# The manual seed file (MVP §5.1)
# --------------------------------------------------------------------------------------


def _municipality_shape(value: str) -> str:
    """A municipality is a town/region.

    A *shape* check, not a geocoder: it catches the most common way a street address gets
    typed into this field. The address itself is welcome — it has its own
    ``street_address`` field on the seed since ADR-0029 (issue #589) — it just is not a
    municipality.
    """
    return validate_municipality(value, required=True)


Municipality = Annotated[str, AfterValidator(_municipality_shape)]


class ManualSeedFact(BaseModel):
    """An operator-known basic. Written with ``source_kind=operator_seed`` and provenance
    ``{value, source:"operator", as_of, confidence}`` (MVP step 3)."""

    model_config = ConfigDict(extra="forbid")

    slot: str
    state: SlotState
    note: str | None = None
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _asserting_unknown_is_a_no_op(self) -> ManualSeedFact:
        if self.state is SlotState.UNKNOWN:
            raise ValueError(
                "seeding a slot UNKNOWN is a no-op — every applicable slot is already "
                "initialised UNKNOWN at creation (F2.6)"
            )
        return self


class ManualSeedPerson(BaseModel):
    """Operator-known identity fields with explicit contact and birth-date shapes."""

    model_config = ConfigDict(extra="forbid")

    name: str
    spouse_name: str | None = None
    #: Town/region ONLY — a street address goes in ``street_address``.
    municipality: Municipality
    #: Client-facing band; recomputed when a verified birth date exists.
    age_band: str
    occupation_hint: str | None = None
    disambiguators: list[Disambiguator] = Field(default_factory=list)
    #: A known street address, offered as an identity anchor (ADR-0029, issue #589).
    street_address: str | None = None
    phone: str | None = None
    email: str | None = None
    birth_date: date | None = None
    birth_date_precision: BirthDatePrecision | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    aliases: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _parse_birth_date_at_recorded_precision(cls, data: Any) -> Any:
        if not isinstance(data, dict) or data.get("birth_date") is None:
            return data
        parsed, inferred = parse_birth_date(
            data["birth_date"], precision=data.get("birth_date_precision")
        )
        return {**data, "birth_date": parsed, "birth_date_precision": inferred}

    @model_validator(mode="after")
    def _typed_identity_fields(self) -> ManualSeedPerson:
        if self.birth_date is None and self.birth_date_precision is not None:
            raise ValueError("birth_date_precision requires birth_date")
        if self.phone is not None:
            normalize_contact(ContactKind.phone, self.phone)
        if self.email is not None:
            normalize_contact(ContactKind.email, self.email)
        forms = attested_forms(self.name, self.aliases)
        valid_aliases = [form.source for form in forms[1:]]
        if valid_aliases != self.aliases:
            raise ValueError("aliases must be distinct attested given names or full names")
        return self


class ManualSeedFile(BaseModel):
    """``person.yaml`` (MVP §5.1).

    The inlet collects MORE than the :class:`~mip_contracts.research.ResearchSeed` carries:
    ``facts`` and ``notes`` stay in the box. ``notes`` is vaulted, never rendered, never
    part of a prompt.
    """

    model_config = ConfigDict(extra="forbid")

    person: ManualSeedPerson
    kind: SeedKind = SeedKind.candidate
    facts: list[ManualSeedFact] = Field(default_factory=list)
    notes: str | None = None


class DigestConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sections: list[str] = Field(
        default_factory=lambda: [
            "tours_needing_dossiers",
            "in_motion",
            "net_new",
            "territorial",
            "rated_inbound",
            "promising_thin",
            "member_follower_signals",
        ]
    )
    completeness_floor: float = 0.20
    thin_week_threshold: int = 3
    #: F4.7's exploration slice, as a fraction of the digest's ranked capacity. Ordinary
    #: ranked capacity is bounded to ``total - exploration``, so raising this trades ranked
    #: slots for exploration slots rather than lengthening the digest.
    exploration_share: float = Field(default=0.1, ge=0.0, le=1.0)
    #: The number of ranked net-new slots a digest allocates across both labels. Exploration
    #: is a share *of* this, never an addition to it.
    ranked_capacity: int = Field(default=10, ge=0)
    #: Seeded so a rerun of the same digest period reproduces the same exploration cohort.
    exploration_seed: str = "mip-exploration-v1"

    @model_validator(mode="after")
    def _sections_use_the_current_contract(self) -> DigestConfig:
        allowed = {
            "tours_needing_dossiers",
            "in_motion",
            "net_new",
            "territorial",
            "rated_inbound",
            "rated_leads",
            "promising_thin",
            "member_follower_signals",
        }
        retired_post_358 = {
            "priority_member_follower_signal_status",
            "folio_moments",
        }
        unknown = [section for section in self.sections if section not in allowed]
        if unknown:
            if any(section in retired_post_358 for section in unknown):
                raise ValueError(
                    f"unsupported digest section(s) {unknown!r}; migrate retired "
                    "priority_member_follower_signal_status / folio_moments sections to "
                    "'member_follower_signals' (issue #384)"
                )
            if any("duty" in section.lower() for section in unknown):
                raise ValueError(
                    f"unsupported digest section(s) {unknown!r}; migrate pre-#358 configuration "
                    "to the current Member Follower Signal section key"
                )
            raise ValueError(
                f"unsupported digest section(s) {unknown!r}; allowed sections are {sorted(allowed)}"
            )
        return self


class CatchmentMunicipality(BaseModel):
    """One SWIS-addressable municipality in the catchment (issue #84).

    A name alone cannot address the transfer feed: NYS ORPTS SalesWeb filters on the
    six-digit SWIS code, and stamps every returned row with one. So the catchment is a
    list of *pairs*, and this list is the single source of both the query filter and the
    code-to-name map — which is what stops the two drifting apart.
    """

    model_config = ConfigDict(extra="forbid")

    swis: str = Field(pattern=r"^\d{6}$")
    name: str = Field(min_length=1)


def _default_catchment() -> list[CatchmentMunicipality]:
    """The default towns, plus the three codes the Town of Brackett resolves into.

    A town's SWIS code is *inclusive* on the request side — asking for ``992200`` returns
    every Brackett transfer — but SalesWeb stamps each returned row with the finest
    subdivision it knows, so a Brackett query yields ``992202`` (village), ``992205``
    (Coopersfield) and ``992280`` (town outside the villages) and never ``992200`` itself.
    The subdivisions are therefore listed not to widen the query but so that every code
    that can come *back* has a name; without ``992205``, every Coopersfield transfer would
    land with a blank municipality. Listing both a town and its parts is safe because the
    feed de-duplicates overlapping codes: ``992200`` alone and all four together return the
    same rows.
    """
    return [
        CatchmentMunicipality(swis=swis, name=name)
        for swis, name in (
            ("991200", "Stonewick"),
            ("992200", "Brackett"),
            ("992202", "Brackett"),
            ("992205", "Coopersfield"),
            ("992280", "Brackett"),
            ("992800", "Alderbrook"),
            ("993400", "Fallowdale"),
            ("994800", "Millbrae"),
        )
    ]


class TerritorialConfig(BaseModel):
    """The public-record Find inlet's configurable catchment (Phase 4.1)."""

    model_config = ConfigDict(extra="forbid")

    catchment: list[CatchmentMunicipality] = Field(default_factory=_default_catchment)
    min_consideration_usd: int = 1_000_000
    # ASSUMPTION(Phase 4.1): the plan leaves window_days unspecified. A 31-day window
    # covers a complete monthly pull regardless of month length while retaining overlap
    # safety through instrument-keyed idempotency.
    window_days: int = Field(default=31, ge=1)

    @property
    def catchment_swis_codes(self) -> tuple[str, ...]:
        """The wire filter, de-duplicated and ordered — what the feed is asked for."""
        return tuple(dict.fromkeys(entry.swis for entry in self.catchment))

    @property
    def catchment_municipalities(self) -> tuple[str, ...]:
        """The distinct municipality names in the catchment, for display and reporting."""
        return tuple(dict.fromkeys(entry.name for entry in self.catchment))

    def municipality_for(self, swis: str) -> str | None:
        """The name for a returned row's SWIS code, or ``None`` if it is out of catchment.

        ``None`` is the honest answer for an unrecognised code and callers must drop the
        row rather than invent a municipality for it: a transfer this config cannot name
        is a transfer outside the catchment it declared.
        """
        for entry in self.catchment:
            if entry.swis == swis:
                return entry.name
        return None


class OutcomesConfig(BaseModel):
    """Bounds for the one-way thin-output response (F8.7)."""

    model_config = ConfigDict(extra="forbid")

    # ASSUMPTION(Phase 4.6): the plan specifies the knobs but not their initial values.
    thin_weeks_window: int = Field(default=4, ge=1)
    thin_row_floor: int = Field(default=3, ge=0)
    surfacing_bar_notch: float = Field(default=0.05, gt=0.0)
    surfacing_bar_min: float = Field(default=0.05, ge=0.0, le=1.0)


class CadenceConfig(BaseModel):
    """Standing-batch intervals owned by the orchestration clock (Phase 4.7)."""

    model_config = ConfigDict(extra="forbid")

    # Core says approximately sixty days and Phase 4.7 makes it configurable.
    resweep_days: int = Field(default=60, ge=1)


class FirstPartyApplyConfig(BaseModel):
    """One exact, restart-safe canonical apply selected for standing cadence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    replay_id: str = Field(min_length=1)
    binding_id: str = Field(min_length=1)
    origin_class: Literal["synthetic", "recorded_fixture", "live"]
    effective_cutoff: datetime


class FirstPartyConfig(BaseModel):
    """Closed Phase-8.3 detector policy and explicit cadence work list."""

    model_config = ConfigDict(extra="forbid")

    policy_version: str = Field(default="phase83-v1", min_length=1)
    policy_created_at: datetime | None = None
    rules: tuple["DetectorRule", ...] = ()
    stronger_entry_order: tuple["DetectorKind", ...] = ()
    cadence_applies: tuple[FirstPartyApplyConfig, ...] = ()


class OperationalSourceConfig(BaseModel):
    """One source/capability row in the checked Phase 8.9 status registry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str = Field(min_length=1, max_length=128)
    capability: CapabilityKey
    evidence_scope: EvidenceScope = EvidenceScope.production
    thresholds: dict[AlertId, float] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _thresholds_are_non_negative(self) -> OperationalSourceConfig:
        if any(value < 0 for value in self.thresholds.values()):
            raise ValueError("operational alert thresholds cannot be negative")
        return self


class OperationalConfig(BaseModel):
    """Checked source registry and deterministic alert thresholds; never secrets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    sources: tuple[OperationalSourceConfig, ...] = ()

    @model_validator(mode="after")
    def _sources_are_unique(self) -> OperationalConfig:
        keys = [(row.source_id, row.evidence_scope) for row in self.sources]
        if len(keys) != len(set(keys)):
            raise ValueError("operational source/scope registrations must be unique")
        return self


class WorkbenchConfig(BaseModel):
    """Local evaluation policy. Secrets remain outside the checked-in config."""

    model_config = ConfigDict(extra="forbid")

    bind_host: str = "127.0.0.1"
    bind_port: int = Field(default=8765, ge=1, le=65535)
    artifact_root: str = ".mip/evaluations"
    session_ttl_seconds: int = Field(default=28_800, ge=60)
    max_session_entries: int = Field(default=1_000, ge=1)
    max_preflight_entries: int = Field(default=1_000, ge=1)
    preflight_ttl_seconds: int = Field(default=900, ge=1)
    max_request_bytes: int = Field(default=1_048_576, ge=1_024)
    request_pool_size: int = Field(default=4, ge=1, le=64)
    request_pool_timeout_seconds: float = Field(default=1.0, gt=0)
    lease_seconds: int = Field(default=60, ge=5)
    heartbeat_seconds: int = Field(default=15, ge=1)
    history_page_size: int = Field(default=50, ge=1, le=200)
    allowed_export_types: tuple[str, ...] = ("html", "json")
    rubric_version: str = "phase6-v1"
    golden_cohort_default: str | None = None
    profile_descriptions: dict[str, str] = Field(default_factory=dict)
    local_only: bool = True

    @model_validator(mode="after")
    def _evaluation_is_local_only(self) -> WorkbenchConfig:
        if self.bind_host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("workbench.bind_host must be a localhost address")
        if not self.local_only:
            raise ValueError("workbench.local_only is fixed true for evaluation mode")
        if self.heartbeat_seconds * 2 >= self.lease_seconds:
            raise ValueError(
                "workbench.heartbeat_seconds must be safely below half the lease interval"
            )
        return self


# --------------------------------------------------------------------------------------
# Root
# --------------------------------------------------------------------------------------


class AppConfig(BaseModel):
    """``config.yaml`` as a schema. ``.env`` secrets are not modelled here — they never
    belong in a versioned config object."""

    model_config = ConfigDict(extra="forbid")

    activation: ActivationRegistryConfig = Field(default_factory=ActivationRegistryConfig)
    ladder: list[StageSpec] = Field(default_factory=lambda: list(MVP_LADDER))
    routing: RoutingTable = Field(default_factory=RoutingTable)
    review: ReviewPolicyConfig = Field(default_factory=ReviewPolicyConfig)
    cut_points: CutPoints = Field(default_factory=CutPoints)
    tier_bounds: TierBounds = Field(default_factory=TierBounds)
    budgets: BudgetConfig = Field(default_factory=BudgetConfig)
    cooldowns: CooldownConfig = Field(default_factory=CooldownConfig)
    entry: EntryConfig = Field(default_factory=EntryConfig)
    ttls: TTLConfig = Field(default_factory=TTLConfig)
    research: ResearchBounds = Field(default_factory=ResearchBounds)
    panel: PanelConfig = Field(default_factory=PanelConfig)
    entity_resolution: EntityResolutionConfig = Field(default_factory=EntityResolutionConfig)
    watch: WatchConfig = Field(default_factory=WatchConfig)
    graph: GraphConfig = Field(default_factory=GraphConfig)
    affiliation: AffiliationConfig = Field(default_factory=AffiliationConfig)
    fastlane: FastlaneConfig = Field(default_factory=FastlaneConfig)
    bench: BenchConfig = Field(default_factory=BenchConfig)
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)
    assessment: AssessmentConfig = Field(default_factory=AssessmentConfig)
    compliance: ComplianceConfig = Field(default_factory=ComplianceConfig)
    dials: DialsConfig = Field(default_factory=DialsConfig)
    digest: DigestConfig = Field(default_factory=DigestConfig)
    outcomes: OutcomesConfig = Field(default_factory=OutcomesConfig)
    cadence: CadenceConfig = Field(default_factory=CadenceConfig)
    first_party: FirstPartyConfig = Field(default_factory=FirstPartyConfig)
    operational: OperationalConfig = Field(default_factory=OperationalConfig)
    workbench: WorkbenchConfig = Field(default_factory=WorkbenchConfig)
    delivery: DeliveryConfig = Field(default_factory=DeliveryConfig)
    territorial: TerritorialConfig = Field(default_factory=TerritorialConfig)
    slot_inventory: list[SlotSpec] = Field(default_factory=lambda: list(DEFAULT_SLOT_INVENTORY))
    reason_codes: list[ReasonCodeSpec] = Field(default_factory=lambda: list(DEFAULT_REASON_CODES))
    feed_completeness: list[FeedCompleteness] = Field(default_factory=list)
    #: MVP §6: the md dossier is grounded by construction, so adversarial render review
    #: ships off — coupled by config to ``dossier_prose``, which is likewise off.
    dossier_prose_enabled: bool = False
    adversarial_render_review_enabled: bool = False

    @model_validator(mode="after")
    def _render_review_couples_to_prose(self) -> AppConfig:
        if self.dossier_prose_enabled and not self.adversarial_render_review_enabled:
            raise ValueError(
                "dossier_prose without adversarial render review is not a supported "
                "configuration: the moment free LLM prose exists, the render gate turns on "
                "with it (MVP §6)"
            )
        return self

    @model_validator(mode="after")
    def _operational_sources_name_declared_capabilities(self) -> AppConfig:
        declared = {row.capability for row in self.activation.capabilities}
        missing = [
            row.source_id for row in self.operational.sources if row.capability not in declared
        ]
        if missing:
            raise ValueError(
                "operational sources require matching activation declarations: "
                + ", ".join(sorted(missing))
            )
        return self

    @model_validator(mode="after")
    def _review_policies_are_valid(self) -> AppConfig:
        assert_review_policies_valid(self.routing, self.review)
        return self

    @model_validator(mode="after")
    def _slot_ui_metadata_is_total(self) -> AppConfig:
        missing = [spec.slot_name for spec in self.slot_inventory if spec.ui is None]
        if missing:
            raise ValueError(f"slot inventory rows require UI metadata: {missing}")
        return self

    @model_validator(mode="after")
    def _reason_code_registry_is_total(self) -> AppConfig:
        configured = {spec.code for spec in self.reason_codes}
        missing = sorted(EMITTABLE_REASON_CODES - configured)
        if missing:
            raise ValueError(
                "reason code registry is missing emittable code(s): " + ", ".join(missing)
            )
        codes = [spec.code for spec in self.reason_codes]
        if len(codes) != len(set(codes)):
            raise ValueError("reason code registry entries must have unique codes")
        return self


def mvp_config(**overrides: Any) -> AppConfig:
    """The MVP default configuration. Data only — no component reads this at import time."""
    return AppConfig(**overrides)


__all__ = [
    "ActivationRegistryConfig",
    "AffiliationConfig",
    "DEFAULT_ARCHETYPE",
    "DEFAULT_REASON_CODES",
    "EMITTABLE_REASON_CODES",
    "AssessmentConfig",
    "MVP_LADDER",
    "NEUTRAL_ASSESSMENT_REASON_CODES",
    "POSITIVE_ASSESSMENT_REASON_CODES",
    "REVIEWER_OF",
    "AppConfig",
    "Archetype",
    "BudgetConfig",
    "CatchmentMunicipality",
    "CapabilityActivationConfig",
    "CapabilityFailurePolicy",
    "ComplianceConfig",
    "CooldownConfig",
    "CutPoints",
    "DeliveryConfig",
    "DialsConfig",
    "DigestConfig",
    "EmailConfig",
    "EntityPriceBand",
    "EntityRouteRegistration",
    "EntityResolutionConfig",
    "EntryConfig",
    "FeedCompleteness",
    "FastlaneConfig",
    "FastlaneFeedConfig",
    "FirstPartyApplyConfig",
    "FirstPartyConfig",
    "ManualSeedFact",
    "ManualSeedFile",
    "ManualSeedPerson",
    "Municipality",
    "PanelConfig",
    "ReasonCodeSpec",
    "OutcomesConfig",
    "ResearchBounds",
    "ReviewPolicy",
    "ReviewPolicyConfig",
    "assert_review_policies_valid",
    "RoutingEntry",
    "RoutingTable",
    "ScoringConfig",
    "StageSpec",
    "TTLConfig",
    "TierBounds",
    "TerritorialConfig",
    "WatchConfig",
    "WatchFeedConfig",
    "WatchMonitorConfig",
    "WorkbenchConfig",
    "mvp_config",
]
