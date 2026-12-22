"""Vendor-neutral membership prediction contracts.

The models in this module are structural contracts for prediction cohorts.  They do not
assemble data, read a clock or a store, and do not make a prediction.  In particular,
absence is represented only when the accompanying source-completeness declaration proves
that the source was complete for the relevant interval.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from math import isfinite
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from .backtest import BacktestLabelClass, backtest_checksum
from .first_party import (
    CanonicalEventKind,
    OriginClass,
    PipelineClass,
    RosterClass,
    RosterStatus,
)
from .outcomes import BehaviorClass
from .timeutil import require_aware

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Checksum = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]


class PredictionPopulation(StrEnum):
    discovery = "discovery"
    known_inquiry = "known_inquiry"


class PredictionObjective(StrEnum):
    useful_top_k_yield = "useful_top_k_yield"
    readiness_rank_separation = "readiness_rank_separation"


class PrimaryMetric(StrEnum):
    useful_top_k_yield = "useful_top_k_yield"
    converted_top_k_yield = "converted_top_k_yield"
    readiness_separation = "readiness_separation"
    material_fact_precision = "material_fact_precision"


class ApproachState(StrEnum):
    never_approached = "never_approached"
    approached_open = "approached_open"
    declined = "declined"
    converted = "converted"


class OutcomeStatus(StrEnum):
    useful_response = "useful_response"
    converted = "converted"
    declined = "declined"
    no_response = "no_response"
    censored_before_horizon = "censored_before_horizon"
    excluded = "excluded"


class CensoringPolicy(StrEnum):
    right_censored_at_horizon = "right_censored_at_horizon"
    complete_only = "complete_only"


class RegimeTag(StrEnum):
    pre_private = "pre_private"
    post_private = "post_private"
    unknown_regime = "unknown_regime"


class AvailabilityBasis(StrEnum):
    as_of_established = "as_of_established"
    acquired_after_cutoff = "acquired_after_cutoff"
    unknown = "unknown"


class BaselineKind(StrEnum):
    current_source_rule = "current_source_rule"
    behavioral_recency_frequency = "behavioral_recency_frequency"
    regularized_linear = "regularized_linear"
    discrete_time_hazard = "discrete_time_hazard"


class KBasis(StrEnum):
    configured_not_observed = "configured_not_observed"
    observed_capacity = "observed_capacity"


USEFUL_RESPONSE_CLASSES: frozenset[BehaviorClass] = frozenset(
    {BehaviorClass.tour_scheduled, BehaviorClass.tour_completed, BehaviorClass.converted}
)
PRIMARY_POSITIVE: frozenset[BehaviorClass] = frozenset({BehaviorClass.converted})
SHORTLIST_PIPELINE_CLASSES: frozenset[PipelineClass] = frozenset(
    {
        PipelineClass.new_inquiry,
        PipelineClass.active,
        PipelineClass.contacted,
        PipelineClass.tour_scheduled,
        PipelineClass.tour_completed,
        PipelineClass.toured,
        PipelineClass.reopened,
    }
)
POST_DECISION_ARTIFACT_KINDS: frozenset[CanonicalEventKind] = frozenset(
    {
        CanonicalEventKind.crm_roster,
        CanonicalEventKind.pos_transaction,
        CanonicalEventKind.pos_line_item,
        CanonicalEventKind.pos_reversal,
        CanonicalEventKind.stay,
        CanonicalEventKind.booking_party,
        CanonicalEventKind.scan_observation,
    }
)
DISCOVERY_OUTCOME_PROXIES: frozenset[str] = frozenset(
    {"pipeline_stage_change", "inquiry_event", "tour_event", "copresence_scan_days"}
)
LABEL_CLASS_BRIDGE: dict[
    BacktestLabelClass, tuple[BehaviorClass | None, ApproachState, RegimeTag | None]
] = {
    BacktestLabelClass.post_private_joiner: (
        BehaviorClass.converted,
        ApproachState.converted,
        RegimeTag.post_private,
    ),
    BacktestLabelClass.pitched_and_declined: (
        BehaviorClass.declined,
        ApproachState.declined,
        None,
    ),
    BacktestLabelClass.general_pool: (None, ApproachState.never_approached, None),
}


FeatureStatus = Literal["descriptive", "provisional_heuristic", "fitted"]
Attribution = Literal[
    "personal",
    "household_joint",
    "company_or_fund",
    "family_proxy",
    "possible_path",
    "confirmed_direct",
]
DeclarationBasis = Literal["full_snapshot", "change_feed", "bounded_export"]
OriginKind = Literal["outcome_appearance", "cohort_cutoff", "first_crm_lead"]


class _ImmutableDict(dict[str, Any]):
    """A dict-shaped value that cannot invalidate a frozen record's checksum."""

    def _immutable(self, *args: Any, **kwargs: Any) -> None:
        raise TypeError("frozen prediction records do not allow mapping mutation")

    __delitem__ = __setitem__ = clear = pop = popitem = setdefault = update = _immutable  # type: ignore[assignment]

    def __ior__(self, other: object) -> _ImmutableDict:  # type: ignore[override,misc]
        self._immutable(other)
        return self


class _PredictionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class _PredictionTargetPayload(_PredictionRecord):
    spec_version: NonBlank
    population: PredictionPopulation
    objective: PredictionObjective
    primary_metric: PrimaryMetric
    secondary_metrics: tuple[PrimaryMetric, ...] = ()
    horizon_days: int = Field(ge=1)
    censoring: CensoringPolicy
    positive_classes: tuple[BehaviorClass, ...] = (BehaviorClass.converted,)
    useful_classes: tuple[BehaviorClass, ...] = tuple(sorted(USEFUL_RESPONSE_CLASSES))
    top_k: int = Field(ge=1)
    k_basis: KBasis
    k_inputs: dict[str, int | float]
    regime_boundary_at: AwareDatetime | None = None
    admitted_regimes: tuple[RegimeTag, ...] = ()
    baselines: tuple[BaselineKind, ...]
    materiality: float = Field(gt=0)
    origin_class: OriginClass

    @model_validator(mode="after")
    def _valid_target(self) -> _PredictionTargetPayload:
        if self.population is PredictionPopulation.discovery:
            if self.objective is not PredictionObjective.useful_top_k_yield:
                raise ValueError("discovery targets require useful_top_k_yield")
            if self.primary_metric is not PrimaryMetric.useful_top_k_yield:
                raise ValueError("discovery targets require useful_top_k_yield as primary metric")
        elif self.objective is not PredictionObjective.readiness_rank_separation:
            raise ValueError("known_inquiry targets require readiness_rank_separation")
        elif self.primary_metric is not PrimaryMetric.readiness_separation:
            raise ValueError("known_inquiry targets require readiness_separation as primary metric")
        if BaselineKind.current_source_rule not in self.baselines:
            raise ValueError("current_source_rule must be declared")
        if (
            BaselineKind.discrete_time_hazard in self.baselines
            and self.censoring is not CensoringPolicy.right_censored_at_horizon
        ):
            raise ValueError("discrete_time_hazard requires right_censored_at_horizon")
        if set(self.k_inputs) != {"ranked_capacity", "exploration_share"}:
            raise ValueError("k_inputs must contain exactly ranked_capacity and exploration_share")
        if not self.admitted_regimes:
            raise ValueError("at least one admitted regime is required")
        if len(set(self.baselines)) != len(self.baselines):
            raise ValueError("baselines must be unique")
        if len(set(self.admitted_regimes)) != len(self.admitted_regimes):
            raise ValueError("admitted_regimes must be unique")
        ranked_capacity = self.k_inputs["ranked_capacity"]
        exploration_share = self.k_inputs["exploration_share"]
        if (
            isinstance(ranked_capacity, bool)
            or not isinstance(ranked_capacity, int)
            or ranked_capacity < 1
            or isinstance(exploration_share, bool)
            or not isinstance(exploration_share, (int, float))
            or not isfinite(float(exploration_share))
            or not 0 <= float(exploration_share) < 1
        ):
            raise ValueError("k_inputs must have a positive integer capacity and share in [0, 1)")
        if self.top_k > ranked_capacity:
            raise ValueError("top_k cannot exceed ranked_capacity")
        if (
            self.population is PredictionPopulation.discovery
            and self.k_basis is KBasis.configured_not_observed
            and self.top_k != ranked_capacity - int(ranked_capacity * float(exploration_share))
        ):
            raise ValueError("top_k must match configured ranked capacity and exploration share")
        if not isfinite(self.materiality):
            raise ValueError("materiality must be finite")
        object.__setattr__(self, "k_inputs", _ImmutableDict(self.k_inputs))
        return self


class PredictionTargetSpec(_PredictionTargetPayload):
    target_spec_id: NonBlank
    content_checksum: Checksum

    @model_validator(mode="after")
    def _checksum_matches(self) -> PredictionTargetSpec:
        expected = backtest_checksum(
            {
                key: value
                for key, value in self.model_dump(mode="json").items()
                if key not in {"target_spec_id", "content_checksum"}
            }
        )
        if self.content_checksum != expected:
            raise ValueError("prediction target checksum does not match its content")
        if self.target_spec_id != f"prediction-target-{self.content_checksum}":
            raise ValueError("target_spec_id must be content-addressed by content_checksum")
        return self


class PredictionPersonRecord(_PredictionRecord):
    person_ref: NonBlank
    household_ref: NonBlank
    identity_confirmed: bool
    independent_anchor_count: int = Field(ge=0)
    effective_at: AwareDatetime
    recorded_at: AwareDatetime
    source_id: NonBlank
    origin_class: OriginClass


class PredictionHouseholdRecord(_PredictionRecord):
    household_ref: NonBlank
    person_refs: tuple[NonBlank, ...]
    effective_at: AwareDatetime
    recorded_at: AwareDatetime
    source_id: NonBlank
    origin_class: OriginClass

    @model_validator(mode="after")
    def _people_sorted_unique(self) -> PredictionHouseholdRecord:
        if not self.person_refs:
            raise ValueError("a household must have at least one person")
        if tuple(sorted(self.person_refs)) != self.person_refs:
            raise ValueError("person_refs must be sorted")
        if len(set(self.person_refs)) != len(self.person_refs):
            raise ValueError("person_refs must be unique")
        return self


class PredictionEventRecord(_PredictionRecord):
    event_ref: NonBlank
    canonical_event_id: NonBlank
    kind: CanonicalEventKind
    household_ref: NonBlank
    person_ref: NonBlank | None = None
    effective_at: AwareDatetime
    recorded_at: AwareDatetime
    source_id: NonBlank
    pipeline_class: PipelineClass | None = None
    roster_class: RosterClass | None = None
    roster_status: RosterStatus | None = None
    member_since: AwareDatetime | None = None
    supersedes_event_ref: NonBlank | None = None
    origin_class: OriginClass

    @model_validator(mode="after")
    def _kind_payload(self) -> PredictionEventRecord:
        if self.kind is CanonicalEventKind.crm_pipeline and self.pipeline_class is None:
            raise ValueError("crm_pipeline events require pipeline_class")
        if self.kind is CanonicalEventKind.crm_roster and (
            self.roster_class is None or self.roster_status is None
        ):
            raise ValueError("crm_roster events require roster_class and roster_status")
        if self.kind is CanonicalEventKind.supersession and self.supersedes_event_ref is None:
            raise ValueError("supersession events require supersedes_event_ref")
        return self


class PredictionObservationRecord(_PredictionRecord):
    observation_ref: NonBlank
    feature_key: NonBlank
    value: float | int | bool | str | None
    household_ref: NonBlank
    person_ref: NonBlank | None = None
    source_id: NonBlank
    source_event_ref: NonBlank | None = None
    source_event_kind: CanonicalEventKind | None = None
    research_run_ref: NonBlank | None = None
    research_completed_at: AwareDatetime | None = None
    attribution: Attribution
    effective_at: AwareDatetime
    recorded_at: AwareDatetime | None = None
    availability_basis: AvailabilityBasis
    research_contributed: bool
    feature_status: FeatureStatus
    evaluation_ref: NonBlank | None = None
    origin_class: OriginClass

    @model_validator(mode="after")
    def _lineage_shape(self) -> PredictionObservationRecord:
        if (self.source_event_ref is None) != (self.source_event_kind is None):
            raise ValueError("source_event_ref and source_event_kind must be paired")
        if self.research_contributed and (
            self.person_ref is None
            or self.research_run_ref is None
            or self.research_completed_at is None
        ):
            raise ValueError("research contribution requires a confirmed owner and research run")
        if (self.research_run_ref is None) != (self.research_completed_at is None):
            raise ValueError("research_run_ref and research_completed_at must be paired")
        if self.feature_status == "fitted" and self.evaluation_ref is None:
            raise ValueError("fitted observations require evaluation_ref")
        if self.availability_basis is AvailabilityBasis.as_of_established and (
            self.research_run_ref is None or self.research_completed_at is None
        ):
            raise ValueError("as_of_established observations require a completed research run")
        return self


class PredictionSourceCompletenessRecord(_PredictionRecord):
    completeness_ref: NonBlank
    source_id: NonBlank
    household_ref: NonBlank
    event_kinds: tuple[CanonicalEventKind, ...]
    coverage_start_at: AwareDatetime
    coverage_end_at: AwareDatetime
    recorded_at: AwareDatetime
    is_complete: bool
    declaration_basis: DeclarationBasis
    origin_class: OriginClass

    @model_validator(mode="after")
    def _coverage_shape(self) -> PredictionSourceCompletenessRecord:
        if tuple(sorted(self.event_kinds, key=lambda kind: kind.value)) != self.event_kinds:
            raise ValueError("event_kinds must be sorted")
        if len(set(self.event_kinds)) != len(self.event_kinds):
            raise ValueError("event_kinds must be unique")
        if self.coverage_end_at < self.coverage_start_at:
            raise ValueError("completeness coverage interval is reversed")
        return self


class PredictionOutcomeRecord(_PredictionRecord):
    household_ref: NonBlank
    origin_ref: NonBlank
    origin_kind: OriginKind
    origin_at: AwareDatetime
    horizon_end_at: AwareDatetime
    shortlisted_at_origin: bool
    status: OutcomeStatus
    behavior_class: BehaviorClass | None
    approach_state: ApproachState
    regime: RegimeTag
    effective_at: AwareDatetime | None = None
    recorded_at: AwareDatetime | None = None
    completeness_ref: str = ""
    contributing_event_ids: tuple[NonBlank, ...] = ()
    exclusion_reason: str = ""

    @model_validator(mode="after")
    def _outcome_shape(self) -> PredictionOutcomeRecord:
        if self.horizon_end_at <= self.origin_at:
            raise ValueError("horizon_end_at must be after origin_at")
        if tuple(sorted(self.contributing_event_ids)) != self.contributing_event_ids:
            raise ValueError("contributing_event_ids must be sorted")
        if len(set(self.contributing_event_ids)) != len(self.contributing_event_ids):
            raise ValueError("contributing_event_ids must be unique")
        if self.status is OutcomeStatus.excluded:
            if not self.exclusion_reason.strip():
                raise ValueError("excluded outcomes require exclusion_reason")
        elif self.exclusion_reason:
            raise ValueError("admitted outcomes must use an empty exclusion_reason")
        if (self.effective_at is None) != (self.recorded_at is None):
            raise ValueError("effective_at and recorded_at must be paired")
        if self.effective_at is not None and not (
            self.origin_at < self.effective_at <= self.horizon_end_at
        ):
            raise ValueError("outcome effective_at must be inside the exclusive/inclusive horizon")
        return self


class PredictionExample(_PredictionRecord):
    person_records: tuple[PredictionPersonRecord, ...]
    household_record: PredictionHouseholdRecord
    events: tuple[PredictionEventRecord, ...]
    observations: tuple[PredictionObservationRecord, ...]
    completeness: tuple[PredictionSourceCompletenessRecord, ...]
    outcome: PredictionOutcomeRecord

    @model_validator(mode="after")
    def _example_shape(self) -> PredictionExample:
        household_ref = self.household_record.household_ref
        origin = self.outcome.origin_at
        origin_class = self.household_record.origin_class
        people = {row.person_ref: row for row in self.person_records}
        if not self.person_records:
            raise ValueError("prediction examples require person records")
        if len({row.person_ref for row in self.person_records}) != len(self.person_records):
            raise ValueError("person_ref values must be unique")
        if set(self.household_record.person_refs) != set(people):
            raise ValueError("household person_refs must match person records")
        if any(
            row.household_ref != household_ref or row.origin_class is not origin_class
            for row in self.person_records
        ):
            raise ValueError("person records must match the example household and origin class")
        if self.outcome.household_ref != household_ref:
            raise ValueError("outcome must match the example household")
        if any(
            row.household_ref != household_ref or row.origin_class is not origin_class
            for row in self.events
        ):
            raise ValueError("events must match the example household and origin class")
        event_by_ref = {row.event_ref: row for row in self.events}
        if len(event_by_ref) != len(self.events):
            raise ValueError("event_ref values must be unique")
        if any(
            row.household_ref != household_ref or row.origin_class is not origin_class
            for row in self.observations
        ):
            raise ValueError("observations must match the example household and origin class")
        completeness_by_ref = {row.completeness_ref: row for row in self.completeness}
        if len(completeness_by_ref) != len(self.completeness):
            raise ValueError("completeness_ref values must be unique")
        if any(
            row.household_ref != household_ref or row.origin_class is not origin_class
            for row in self.completeness
        ):
            raise ValueError(
                "completeness records must match the example household and origin class"
            )
        if any(
            row.effective_at > origin or row.recorded_at > origin
            for row in self.person_records + (self.household_record,)
        ):
            raise ValueError("identity records must be effective and recorded by origin")
        for event in self.events:
            if event.kind is CanonicalEventKind.supersession:
                target_ref = event.supersedes_event_ref
                target = event_by_ref.get(target_ref) if target_ref is not None else None
                if (
                    target is None
                    or target.event_ref == event.event_ref
                    or target.source_id != event.source_id
                    or target.household_ref != event.household_ref
                ):
                    raise ValueError(
                        "supersession target must resolve to the same source household"
                    )
        for start in event_by_ref:
            seen: set[str] = set()
            current = start
            while True:
                if current in seen:
                    raise ValueError("supersession references must not contain cycles")
                seen.add(current)
                row = event_by_ref[current]
                if (
                    row.kind is not CanonicalEventKind.supersession
                    or row.supersedes_event_ref is None
                ):
                    break
                current = row.supersedes_event_ref
        as_of_events = {
            event.event_ref: event
            for event in self.events
            if event.effective_at <= origin and event.recorded_at <= origin
        }
        superseded = {
            event.supersedes_event_ref
            for event in as_of_events.values()
            if event.kind is CanonicalEventKind.supersession
            and event.supersedes_event_ref is not None
        }
        shortlist_events = tuple(
            event
            for event_ref, event in as_of_events.items()
            if event_ref not in superseded and event.kind is not CanonicalEventKind.supersession
        )
        shortlisted = any(
            event.kind is CanonicalEventKind.crm_lead
            or (
                event.kind is CanonicalEventKind.crm_pipeline
                and event.pipeline_class in SHORTLIST_PIPELINE_CLASSES
            )
            or (
                event.kind is CanonicalEventKind.crm_roster
                and event.roster_class is RosterClass.member
                and event.roster_status is RosterStatus.active
            )
            for event in shortlist_events
        )
        if self.outcome.shortlisted_at_origin != shortlisted:
            raise ValueError("shortlisted_at_origin must match the as-of event derivation")
        for event in self.events:
            if event.person_ref is not None and event.person_ref not in people:
                raise ValueError("event person_ref must resolve inside the example")
        for observation in self.observations:
            if observation.person_ref is not None:
                person = people.get(observation.person_ref)
                if person is None:
                    raise ValueError("observation person_ref must resolve inside the example")
                if observation.research_contributed and (
                    not person.identity_confirmed or person.independent_anchor_count < 2
                ):
                    raise ValueError("public research requires a confirmed person with two anchors")
            if (
                observation.effective_at > origin
                or observation.recorded_at is None
                or observation.recorded_at > origin
            ):
                raise ValueError(
                    "features require effective and recorded times no later than origin"
                )
            if observation.source_event_ref is not None:
                source_event = event_by_ref.get(observation.source_event_ref)
                if source_event is None or source_event.kind is not observation.source_event_kind:
                    raise ValueError("observation source event lineage does not resolve")
                if (
                    source_event.source_id != observation.source_id
                    or source_event.household_ref != household_ref
                ):
                    raise ValueError("observation source event owner/source does not match")
                if (
                    source_event.person_ref is not None
                    and observation.person_ref is not None
                    and source_event.person_ref != observation.person_ref
                ):
                    raise ValueError("observation source event person does not match")
                if source_event.effective_at > origin or source_event.recorded_at > origin:
                    raise ValueError("feature source events must be as of origin")
            if (
                observation.research_completed_at is not None
                and observation.research_completed_at > origin
                and observation.availability_basis is AvailabilityBasis.as_of_established
            ):
                raise ValueError("as_of_established research must complete by origin")
        if self.outcome.completeness_ref:
            declaration = completeness_by_ref.get(self.outcome.completeness_ref)
            if declaration is None:
                raise ValueError("outcome completeness_ref does not resolve")
            if not (
                CanonicalEventKind.crm_pipeline in declaration.event_kinds
                and declaration.coverage_start_at <= origin
                and declaration.coverage_end_at >= self.outcome.horizon_end_at
            ):
                raise ValueError(
                    "outcome completeness does not cover the origin-to-horizon interval"
                )
        if self.outcome.status is OutcomeStatus.no_response:
            declaration = completeness_by_ref.get(self.outcome.completeness_ref)
            if declaration is None or not declaration.is_complete:
                raise ValueError("no_response requires a complete source declaration")
        return self


class _EligibleCohortPayload(_PredictionRecord):
    spec_ref: NonBlank
    assembled_at: AwareDatetime
    examples: tuple[PredictionExample, ...]
    excluded_counts: dict[str, int] = Field(default_factory=dict)
    household_count: int = Field(ge=0)
    origin_class: OriginClass

    @model_validator(mode="after")
    def _cohort_shape(self) -> _EligibleCohortPayload:
        refs = [example.household_record.household_ref for example in self.examples]
        if len(set(refs)) != len(refs):
            raise ValueError("eligible cohorts allow at most one example per household")
        if self.household_count != len(self.examples):
            raise ValueError("household_count must equal len(examples)")
        if any(
            example.household_record.origin_class is not self.origin_class
            for example in self.examples
        ):
            raise ValueError("cohort origin_class must match every example")
        for key, count in self.excluded_counts.items():
            if not key.strip() or count < 0:
                raise ValueError("excluded counts require nonblank keys and nonnegative values")
        owners: dict[str, str] = {}
        for example in self.examples:
            for event in example.events:
                owner = owners.setdefault(event.canonical_event_id, event.household_ref)
                if owner != event.household_ref:
                    raise ValueError("canonical event ownership conflict across cohort")
            for declaration in example.completeness:
                if declaration.recorded_at > self.assembled_at:
                    raise ValueError("completeness must be recorded by cohort assembly")
            if (
                example.outcome.recorded_at is not None
                and example.outcome.recorded_at > self.assembled_at
            ):
                raise ValueError("outcome labels must be recorded by cohort assembly")
            if (
                example.outcome.status is OutcomeStatus.no_response
                and example.outcome.horizon_end_at > self.assembled_at
            ):
                raise ValueError("no_response requires a completed horizon by cohort assembly")
        object.__setattr__(self, "excluded_counts", _ImmutableDict(self.excluded_counts))
        return self


class EligibleCohort(_EligibleCohortPayload):
    content_checksum: Checksum

    @model_validator(mode="after")
    def _checksum_matches(self) -> EligibleCohort:
        expected = backtest_checksum(
            {
                key: value
                for key, value in self.model_dump(mode="json").items()
                if key != "content_checksum"
            }
        )
        if self.content_checksum != expected:
            raise ValueError("eligible cohort checksum does not match its content")
        return self


class HouseholdTimeSplit(_PredictionRecord):
    split_at: AwareDatetime
    gap_days: int = Field(ge=0)
    train_household_refs: tuple[NonBlank, ...]
    holdout_household_refs: tuple[NonBlank, ...]
    seed: NonBlank

    @model_validator(mode="after")
    def _fold_shape(self) -> HouseholdTimeSplit:
        for name, refs in (
            ("train", self.train_household_refs),
            ("holdout", self.holdout_household_refs),
        ):
            if tuple(sorted(refs)) != refs:
                raise ValueError(f"{name}_household_refs must be sorted")
            if len(set(refs)) != len(refs):
                raise ValueError(f"{name}_household_refs must be unique")
        if set(self.train_household_refs) & set(self.holdout_household_refs):
            raise ValueError("train and holdout household refs must be disjoint")
        return self


class PreRegistrationInputs(_PredictionRecord):
    target_spec_ref: NonBlank
    cohort_ref: NonBlank
    primary_metric: PrimaryMetric
    secondary_metrics: tuple[PrimaryMetric, ...]
    top_k: int = Field(ge=1)
    materiality: float = Field(gt=0)
    baseline_kinds: tuple[BaselineKind, ...]
    resampling_unit: Literal["household"]


def build_prediction_target_spec(**values: object) -> PredictionTargetSpec:
    """Validate and normalize the payload before deriving its stable identity."""
    payload: dict[str, Any] = dict(values)
    payload.pop("target_spec_id", None)
    payload.pop("content_checksum", None)
    normalized = _PredictionTargetPayload.model_validate(payload).model_dump(mode="json")
    checksum = backtest_checksum(normalized)
    return PredictionTargetSpec.model_validate(
        {
            **normalized,
            "target_spec_id": f"prediction-target-{checksum}",
            "content_checksum": checksum,
        }
    )


def build_eligible_cohort(**values: object) -> EligibleCohort:
    """Hash the validated cohort, including normalized nested records and defaults."""
    payload: dict[str, Any] = dict(values)
    payload.pop("content_checksum", None)
    examples = tuple(payload.get("examples", ()))
    payload["examples"] = examples
    payload.setdefault("household_count", len(examples))
    normalized = _EligibleCohortPayload.model_validate(payload).model_dump(mode="json")
    return EligibleCohort.model_validate(
        {**normalized, "content_checksum": backtest_checksum(normalized)}
    )


__all__ = [
    "ApproachState",
    "AvailabilityBasis",
    "BaselineKind",
    "CensoringPolicy",
    "DISCOVERY_OUTCOME_PROXIES",
    "EligibleCohort",
    "HouseholdTimeSplit",
    "KBasis",
    "LABEL_CLASS_BRIDGE",
    "OutcomeStatus",
    "POST_DECISION_ARTIFACT_KINDS",
    "PRIMARY_POSITIVE",
    "PredictionEventRecord",
    "PredictionExample",
    "PredictionHouseholdRecord",
    "PredictionObservationRecord",
    "PredictionOutcomeRecord",
    "PredictionPersonRecord",
    "PredictionPopulation",
    "PredictionObjective",
    "PredictionSourceCompletenessRecord",
    "PredictionTargetSpec",
    "PreRegistrationInputs",
    "PrimaryMetric",
    "RegimeTag",
    "SHORTLIST_PIPELINE_CLASSES",
    "USEFUL_RESPONSE_CLASSES",
    "build_eligible_cohort",
    "build_prediction_target_spec",
]
