"""Pure executable evaluation helpers for vendor-neutral membership prediction."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from mip_contracts.backtest import MetricValue
from mip_contracts.domain import HouseholdSnapshot
from mip_contracts.enums import EntryKind
from mip_contracts.first_party import CanonicalEventKind, PipelineClass
from mip_contracts.outcomes import BehaviorClass
from mip_contracts.prediction import (
    BaselineKind,
    CensoringPolicy,
    EligibleCohort,
    HouseholdTimeSplit,
    OutcomeStatus,
    PredictionEventRecord,
    PredictionExample,
    PredictionObservationRecord,
    PredictionOutcomeRecord,
    PredictionPopulation,
    PredictionTargetSpec,
    PreRegistrationInputs,
    build_eligible_cohort,
)
from mip_contracts.scoring import ScoringEngine

from .leakage import (
    LeakageDetected,
    assert_features_precede_cutoff,
    assert_household_time_separation,
    assert_no_post_decision_artifacts,
    features_from_snapshot,
)
from .metrics import PredictionScoredHousehold

_BEHAVIORAL_EVENT_KINDS = frozenset(
    {
        CanonicalEventKind.pos_transaction,
        CanonicalEventKind.pos_line_item,
        CanonicalEventKind.pos_reversal,
        CanonicalEventKind.stay,
        CanonicalEventKind.booking_party,
        CanonicalEventKind.scan_observation,
    }
)
_OUTCOME_PIPELINE_CLASSES = frozenset(
    {
        PipelineClass.tour_scheduled,
        PipelineClass.tour_completed,
        PipelineClass.toured,
        PipelineClass.converted,
        PipelineClass.declined,
    }
)
_DISCOVERY_SOURCE_KINDS = frozenset(
    {
        CanonicalEventKind.crm_lead,
        CanonicalEventKind.crm_pipeline,
        CanonicalEventKind.crm_roster,
    }
)


@dataclass(frozen=True)
class BaselineRanking:
    """A ranking plus an explicit statement of whether its evidence exists."""

    rows: tuple[PredictionScoredHousehold, ...]
    availability: MetricValue


@dataclass(frozen=True)
class BaselineOfferReport:
    """Declared baseline families separated from named unsupported arms."""

    offered: tuple[BaselineKind, ...]
    unavailable: tuple[MetricValue, ...]


def _excluded_example(example: PredictionExample, reason: str) -> PredictionExample:
    outcome = example.outcome.model_copy(
        update={
            "status": OutcomeStatus.excluded,
            "behavior_class": None,
            "exclusion_reason": reason,
        }
    )
    return example.model_copy(update={"outcome": outcome})


def _censored_example(example: PredictionExample) -> PredictionExample:
    outcome = example.outcome.model_copy(
        update={
            "status": OutcomeStatus.censored_before_horizon,
            "behavior_class": None,
            "exclusion_reason": "",
        }
    )
    return example.model_copy(update={"outcome": outcome})


def _has_discovery_source_coverage(example: PredictionExample) -> bool:
    origin = example.outcome.origin_at
    covered: set[CanonicalEventKind] = set()
    for declaration in example.completeness:
        if (
            declaration.is_complete
            and declaration.coverage_start_at <= origin <= declaration.coverage_end_at
        ):
            covered.update(declaration.event_kinds)
    return covered >= _DISCOVERY_SOURCE_KINDS


def _has_complete_label_horizon(example: PredictionExample) -> bool:
    outcome = example.outcome
    return any(
        declaration.is_complete
        and CanonicalEventKind.crm_pipeline in declaration.event_kinds
        and declaration.coverage_start_at <= outcome.origin_at
        and declaration.coverage_end_at >= outcome.horizon_end_at
        for declaration in example.completeness
    )


def _outcome_shape_is_consistent(outcome: PredictionOutcomeRecord) -> bool:
    if outcome.status is OutcomeStatus.converted:
        return (
            outcome.behavior_class is BehaviorClass.converted
            and outcome.approach_state.value == "converted"
        )
    if outcome.status is OutcomeStatus.declined:
        return (
            outcome.behavior_class is BehaviorClass.declined
            and outcome.approach_state.value == "declined"
        )
    if outcome.status is OutcomeStatus.useful_response:
        return (
            outcome.behavior_class in {BehaviorClass.tour_scheduled, BehaviorClass.tour_completed}
            and outcome.approach_state.value == "approached_open"
        )
    if outcome.status is OutcomeStatus.no_response:
        return outcome.behavior_class is None and outcome.approach_state.value in {
            "never_approached",
            "approached_open",
        }
    if outcome.status in {OutcomeStatus.censored_before_horizon, OutcomeStatus.excluded}:
        return outcome.behavior_class is None
    return False


def _eligibility_reason(example: PredictionExample, spec: PredictionTargetSpec) -> str | None:
    outcome = example.outcome
    if outcome.horizon_end_at != outcome.origin_at + timedelta(days=spec.horizon_days):
        return "unknown_label"
    if not _outcome_shape_is_consistent(outcome):
        return "unknown_label"
    if outcome.status is OutcomeStatus.censored_before_horizon:
        return "censored_before_horizon"
    if outcome.status is OutcomeStatus.excluded:
        decision_events = tuple(
            event
            for event in example.events
            if event.kind is CanonicalEventKind.crm_pipeline
            and event.pipeline_class in _OUTCOME_PIPELINE_CLASSES
        )
        if decision_events and all(
            event.effective_at > outcome.horizon_end_at for event in decision_events
        ):
            return "post_decision_only"
        return "excluded"
    if spec.censoring is CensoringPolicy.complete_only:
        if outcome.status not in {OutcomeStatus.converted, OutcomeStatus.declined}:
            return "censored_before_horizon"
        if not _has_complete_label_horizon(example):
            return "censored_before_horizon"
    if spec.population is PredictionPopulation.discovery:
        if outcome.origin_kind not in {"outcome_appearance", "cohort_cutoff"}:
            return "unknown_label"
        if not _has_discovery_source_coverage(example):
            return "no_completeness_declaration"
        if outcome.shortlisted_at_origin:
            return "shortlisted"
    else:
        if outcome.origin_kind != "first_crm_lead" or not outcome.shortlisted_at_origin:
            return "unknown_label"
    if outcome.regime not in spec.admitted_regimes:
        return "mixed_regime"
    boundary = spec.regime_boundary_at
    if (
        boundary is not None
        and outcome.effective_at is not None
        and outcome.behavior_class
        in {
            BehaviorClass.tour_scheduled,
            BehaviorClass.tour_completed,
            BehaviorClass.converted,
        }
        and outcome.origin_at < boundary <= outcome.effective_at
    ):
        return "mixed_regime"
    return None


def _feature_records(
    example: PredictionExample,
) -> tuple[PredictionEventRecord | PredictionObservationRecord, ...]:
    event_by_ref = {event.event_ref: event for event in example.events}
    source_events = tuple(
        event_by_ref[observation.source_event_ref]
        for observation in example.observations
        if observation.source_event_ref in event_by_ref
    )
    return (*example.observations, *source_events)


def eligible_examples(
    records: Iterable[PredictionExample],
    spec: PredictionTargetSpec,
    *,
    origins: Mapping[str, datetime],
) -> EligibleCohort:
    """Select one declared origin per household and apply the frozen eligibility rules."""
    grouped: dict[str, list[PredictionExample]] = {}
    for example in records:
        grouped.setdefault(example.household_record.household_ref, []).append(example)

    selected: list[PredictionExample] = []
    counts: dict[str, int] = {}
    for household_ref in sorted(grouped):
        candidates: list[PredictionExample] = []
        for candidate in sorted(
            grouped[household_ref],
            key=lambda row: (row.outcome.origin_at, row.outcome.origin_ref),
        ):
            if candidate not in candidates:
                candidates.append(candidate)
        declared_origin = origins.get(household_ref)
        if declared_origin is None:
            counts["unknown_label"] = counts.get("unknown_label", 0) + 1
            continue
        matches = [row for row in candidates if row.outcome.origin_at == declared_origin]
        if not matches:
            counts["unknown_label"] = counts.get("unknown_label", 0) + 1
            continue
        if len(matches) > 1:
            raise ValueError(
                f"{household_ref}: conflicting examples share the declared household origin"
            )
        counts["repeated_household_origin"] = (
            counts.get("repeated_household_origin", 0) + len(candidates) - 1
        )
        example = matches[0]
        assert_no_post_decision_artifacts(
            _feature_records(example),
            (example.outcome,),
        )
        reason = _eligibility_reason(example, spec)
        if reason is not None:
            counts[reason] = counts.get(reason, 0) + 1
            if reason == "censored_before_horizon" and (
                example.outcome.status is not OutcomeStatus.censored_before_horizon
            ):
                example = _censored_example(example)
            elif reason not in {"censored_before_horizon", "excluded"}:
                example = _excluded_example(example, reason)
        selected.append(example)

    if selected:
        assembled_at = max(
            [example.outcome.horizon_end_at for example in selected]
            + [
                timestamp
                for example in selected
                for timestamp in (
                    *(row.recorded_at for row in example.completeness),
                    *(
                        (example.outcome.recorded_at,)
                        if example.outcome.recorded_at is not None
                        else ()
                    ),
                )
            ]
        )
    elif origins:
        assembled_at = max(origins.values())
    else:
        raise ValueError("an empty cohort requires at least one declared origin")
    return build_eligible_cohort(
        spec_ref=spec.target_spec_id,
        assembled_at=assembled_at,
        examples=tuple(selected),
        excluded_counts={key: count for key, count in sorted(counts.items()) if count},
        origin_class=spec.origin_class,
    )


def household_time_split(
    cohort: EligibleCohort,
    *,
    split_at: datetime,
    gap_days: int,
    seed: str,
) -> HouseholdTimeSplit:
    """Build the deterministic group/time split without admitting future-known labels."""
    if gap_days < 0:
        raise ValueError("gap_days must be nonnegative")
    train: list[str] = []
    holdout: list[str] = []
    holdout_floor = split_at + timedelta(days=gap_days)
    for example in cohort.examples:
        household_ref = example.household_record.household_ref
        outcome = example.outcome
        outcome_declaration = next(
            (
                row
                for row in example.completeness
                if row.completeness_ref == outcome.completeness_ref
            ),
            None,
        )
        eligibility_declarations = tuple(
            row
            for row in example.completeness
            if outcome.origin_kind != "first_crm_lead"
            and row.is_complete
            and row.coverage_start_at <= outcome.origin_at <= row.coverage_end_at
            and _DISCOVERY_SOURCE_KINDS.intersection(row.event_kinds)
        )
        used_declarations = tuple(
            dict.fromkeys(
                row.completeness_ref
                for row in (
                    *((outcome_declaration,) if outcome_declaration is not None else ()),
                    *eligibility_declarations,
                )
            )
        )
        declaration_by_ref = {row.completeness_ref: row for row in example.completeness}
        label_available = outcome.recorded_at is None or outcome.recorded_at <= split_at
        completeness_available = all(
            declaration_by_ref[ref].recorded_at <= split_at for ref in used_declarations
        )
        if outcome.horizon_end_at < split_at and label_available and completeness_available:
            train.append(household_ref)
        elif outcome.origin_at >= holdout_floor:
            holdout.append(household_ref)
    split = HouseholdTimeSplit(
        split_at=split_at,
        gap_days=gap_days,
        train_household_refs=tuple(sorted(train)),
        holdout_household_refs=tuple(sorted(holdout)),
        seed=seed,
    )
    assert_household_time_separation(split, cohort)
    return split


def _prediction_row(example: PredictionExample, fit: float) -> PredictionScoredHousehold:
    return PredictionScoredHousehold(
        household_ref=example.household_record.household_ref,
        fit=fit,
        outcome_status=example.outcome.status,
        behavior_class=example.outcome.behavior_class,
        shortlisted_at_origin=example.outcome.shortlisted_at_origin,
    )


def _qualifying_behavioral_events(
    cohort: EligibleCohort,
    events: Iterable[PredictionEventRecord],
    *,
    as_of: datetime,
) -> dict[str, tuple[PredictionEventRecord, ...]]:
    examples = {
        example.household_record.household_ref: example
        for example in cohort.examples
        if example.outcome.status
        not in {OutcomeStatus.censored_before_horizon, OutcomeStatus.excluded}
    }
    owners: dict[str, str] = {}
    unique: dict[tuple[str, str], PredictionEventRecord] = {}
    for event in events:
        if event.household_ref not in examples:
            continue
        owner = owners.setdefault(event.canonical_event_id, event.household_ref)
        if owner != event.household_ref:
            raise ValueError(
                f"{event.canonical_event_id}: canonical event has multiple household owners"
            )
        if event.kind not in _BEHAVIORAL_EVENT_KINDS:
            continue
        origin = examples[event.household_ref].outcome.origin_at
        if (
            event.effective_at <= origin
            and event.recorded_at <= origin
            and event.effective_at <= as_of
            and event.recorded_at <= as_of
            and event.effective_at
            >= origin - (examples[event.household_ref].outcome.horizon_end_at - origin)
        ):
            key = (event.household_ref, event.canonical_event_id)
            previous = unique.get(key)
            if previous is None or (event.recorded_at, event.event_ref) > (
                previous.recorded_at,
                previous.event_ref,
            ):
                unique[key] = event
    by_household: dict[str, list[PredictionEventRecord]] = {}
    for event in unique.values():
        by_household.setdefault(event.household_ref, []).append(event)
    return {
        ref: tuple(sorted(rows, key=lambda row: (row.effective_at, row.event_ref)))
        for ref, rows in by_household.items()
    }


def behavioral_recency_frequency_rank(
    cohort: EligibleCohort,
    events: Iterable[PredictionEventRecord],
    *,
    as_of: datetime,
) -> BaselineRanking:
    """Rank supported households by per-origin recency, frequency, and stable ID."""
    by_household = _qualifying_behavioral_events(cohort, events, as_of=as_of)
    if not by_household:
        return BaselineRanking(
            rows=(),
            availability=MetricValue(
                name=BaselineKind.behavioral_recency_frequency.value,
                supportable=False,
                note="the cohort has no qualifying first-party behavioral event history",
            ),
        )
    example_by_ref = {
        example.household_record.household_ref: example
        for example in cohort.examples
        if example.outcome.status
        not in {OutcomeStatus.censored_before_horizon, OutcomeStatus.excluded}
    }
    ordered_refs = sorted(
        by_household,
        key=lambda ref: (
            min(
                example_by_ref[ref].outcome.origin_at - event.effective_at
                for event in by_household[ref]
            ),
            -len({event.effective_at.date() for event in by_household[ref]}),
            ref,
        ),
    )
    size = len(ordered_refs)
    return BaselineRanking(
        rows=tuple(
            _prediction_row(example_by_ref[ref], float(size - index))
            for index, ref in enumerate(ordered_refs)
        ),
        availability=MetricValue(name=BaselineKind.behavioral_recency_frequency.value),
    )


def current_source_rule_rank(
    cohort: EligibleCohort,
    scorer: ScoringEngine,
    snapshots: Sequence[HouseholdSnapshot],
) -> BaselineRanking:
    """Score an explicitly supplied snapshot set through the injected incumbent."""
    example_by_ref = {
        example.household_record.household_ref: example
        for example in cohort.examples
        if example.outcome.status
        not in {OutcomeStatus.censored_before_horizon, OutcomeStatus.excluded}
    }
    snapshot_refs = [str(snapshot.household_id) for snapshot in snapshots]
    if len(snapshot_refs) != len(set(snapshot_refs)):
        raise ValueError("current-source snapshots require one row per household")
    if set(snapshot_refs) != set(example_by_ref):
        raise ValueError("current-source snapshots must exactly cover the admitted cohort")
    if not snapshots:
        return BaselineRanking(
            rows=(),
            availability=MetricValue(
                name=BaselineKind.current_source_rule.value,
                supportable=False,
                note="the cohort has no admitted fixed-horizon household",
            ),
        )
    for snapshot in snapshots:
        example = example_by_ref[str(snapshot.household_id)]
        origin = example.outcome.origin_at
        if any(slot.household_id != snapshot.household_id for slot in snapshot.slots) or any(
            fact.household_id is not None and fact.household_id != snapshot.household_id
            for fact in snapshot.facts
        ):
            raise LeakageDetected(
                f"{snapshot.household_id}: snapshot contains another household's slot or fact"
            )
        if snapshot.as_of is None or snapshot.as_of.tzinfo is None or snapshot.as_of > origin:
            raise LeakageDetected(
                f"{snapshot.household_id}: current-source snapshot is not reconstructed "
                "at or before the household origin"
            )
        if snapshot.entry is not None and (
            snapshot.entry.fired_at > origin
            or (
                snapshot.entry.kind is EntryKind.inbound_lead
                and example.outcome.origin_kind != "first_crm_lead"
            )
        ):
            raise LeakageDetected(
                f"{snapshot.household_id}: entry is future data or a discovery outcome proxy"
            )
        assert_features_precede_cutoff(features_from_snapshot(snapshot), origin)
        fact_offenders = [
            fact.fact_id
            for fact in snapshot.facts
            if fact.source_date is None
            or fact.source_date > origin.date()
            or fact.valid_from > origin
            or fact.retrieved_at > origin
        ]
        if fact_offenders:
            raise LeakageDetected(
                f"{snapshot.household_id}: facts are undated or cross the household origin: "
                + ", ".join(sorted(str(ref) for ref in fact_offenders))
            )
    scores = scorer.score_batch(list(snapshots))
    score_by_ref = {str(score.household_id): score for score in scores}
    if len(score_by_ref) != len(scores) or set(score_by_ref) != set(example_by_ref):
        raise ValueError("the injected scorer must return exactly one score per household")
    rows = tuple(
        sorted(
            (_prediction_row(example_by_ref[ref], score_by_ref[ref].fit) for ref in example_by_ref),
            key=lambda row: (-row.fit, row.household_ref),
        )
    )
    return BaselineRanking(
        rows=rows,
        availability=MetricValue(name=BaselineKind.current_source_rule.value),
    )


def offered_baselines(
    spec: PredictionTargetSpec,
    cohort: EligibleCohort,
    *,
    interval_width_at_n: float | None,
) -> BaselineOfferReport:
    """Apply availability and uncertainty gates to the target's declared baselines."""
    all_events = tuple(event for example in cohort.examples for event in example.events)
    qualifying = _qualifying_behavioral_events(cohort, all_events, as_of=cohort.assembled_at)
    offered: list[BaselineKind] = []
    unavailable: list[MetricValue] = []
    for kind in spec.baselines:
        note: str | None = None
        if kind is BaselineKind.current_source_rule:
            offered.append(kind)
            continue
        if kind is BaselineKind.behavioral_recency_frequency:
            if qualifying:
                offered.append(kind)
            else:
                note = "no qualifying first-party behavioral event history"
        elif (
            interval_width_at_n is None
            or not isfinite(interval_width_at_n)
            or interval_width_at_n < 0
        ):
            note = "insufficient_evidence: paired interval width is unavailable"
        elif interval_width_at_n > 2 * spec.materiality:
            note = "insufficient_evidence: paired interval is wider than materiality"
        elif (
            kind is BaselineKind.discrete_time_hazard
            and spec.censoring is not CensoringPolicy.right_censored_at_horizon
        ):
            note = "discrete_time_hazard requires right_censored_at_horizon"
        else:
            offered.append(kind)
        if note is not None:
            unavailable.append(MetricValue(name=kind.value, supportable=False, note=note))
    return BaselineOfferReport(offered=tuple(offered), unavailable=tuple(unavailable))


def preregistration_inputs(
    spec: PredictionTargetSpec, cohort: EligibleCohort
) -> PreRegistrationInputs:
    """Freeze #493-owned comparison inputs without evaluator overrides."""
    return PreRegistrationInputs(
        target_spec_ref=spec.target_spec_id,
        cohort_ref=cohort.content_checksum,
        primary_metric=spec.primary_metric,
        secondary_metrics=spec.secondary_metrics,
        top_k=spec.top_k,
        materiality=spec.materiality,
        baseline_kinds=spec.baselines,
        resampling_unit="household",
    )


__all__ = [
    "BaselineOfferReport",
    "BaselineRanking",
    "behavioral_recency_frequency_rank",
    "current_source_rule_rank",
    "eligible_examples",
    "household_time_split",
    "offered_baselines",
    "preregistration_inputs",
]
